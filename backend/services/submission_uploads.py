"""Resumable authenticated upload, recognition, then immutable publication."""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from backend.agents.ingest_agent import SubmissionSourceInput, parse_student_answer_sources
from backend.db import assignment_repository, file_repository, submission_repository, workflow_repository
from backend.db import submission_upload_repository
from backend.domain.errors import (
    DomainError, LeaseLost, PdfEvidenceError, RecognitionError, SourceStorageIntegrityFailed,
    SourceStorageQuotaExceeded, SourceStorageReservationConflict, SourceStorageWriteFailed, ValidationError,
)
from backend.domain.source_outcomes import submission_failure_code
from backend.llm.provider_errors import CONFIGURATION_FAILURES, CONTENT_FAILURES
from backend.services.background_errors import classify_background_error
from backend.services.recognition_artifacts import RecognitionArtifactBindingV1
from backend.services.question_sources import read_question_source
from backend.services.programming_submission_mapping import is_source_file, native_source
from backend.services.submission_archive_ownership import MULTIPLE_SOURCE_FILES, PROJECT_MESSAGE, archive_code_paths
from backend.services.upload_contract import INDIVIDUAL_ARCHIVE_MAX_BYTES, UploadContractError, upload_limit, validate_submission_upload
from backend.tools.submission_limits import demo_submission
from backend.services.stage_provider_routing import StageProviderRoute, stage_provider_configuration_fingerprint
from backend.storage import get_storage
from backend.tools.file_processing import ARCHIVE_EXTENSIONS, extract_raw_files_from_archive, inspect_upload_content
from backend.progress.tracker import ProgressReporter

MAX_UPLOAD_BYTES = INDIVIDUAL_ARCHIVE_MAX_BYTES
MAX_TRANSCRIPT_CHARS = 200_000
MAX_CANDIDATE_BYTES = 4 * 1024 * 1024

# The retained upload endpoint has no duplicate-charge acknowledgement. Only
# clear its dispatch checkpoint after a definite rejection or a returned answer.
_KNOWN_PARSER_FAILURES = CONFIGURATION_FAILURES | CONTENT_FAILURES | {
    "provider_daily_quota_exceeded", "provider_quota_exceeded", "provider_zero_quota", "provider_rate_limited",
    "provider_capacity_unavailable", "provider_request_rejected",
    "provider_credentials_unavailable", "shared_pool_disabled", "shared_pool_weekly_limit_reached",
    "shared_pool_daily_limit_reached", "shared_pool_sol_daily_limit_reached", "shared_pool_request_too_large",
    "shared_pool_budget_pending",
    "submission_model_field_too_long", "submission_parse_invalid",
}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _read_candidate(storage, stored):
    if stored is None or stored.availability_status != "available" or stored.size_bytes > MAX_CANDIDATE_BYTES:
        raise ValidationError("Recognition evidence is unavailable.", code="recognition_artifact_unavailable")
    with storage.open(stored.storage_key) as stream:
        content = stream.read(MAX_CANDIDATE_BYTES + 1)
    if len(content) != stored.size_bytes or hashlib.sha256(content).hexdigest() != stored.sha256:
        raise ValidationError("Recognition evidence changed.", code="recognition_artifact_invalid")
    return json.loads(content)


async def _individual_project(members, problems):
    if len(members) < 2 or any(item.pre_error_code for item in members):
        return False
    if len(members) > 24:
        return sum(is_source_file(item.filename) for item in members) > 1
    codes = await archive_code_paths(members, problems)
    return sum(item.filename in codes for item in members) > 1


def individual_upload_limit(filename, actor_id):
    if filename.lower().endswith(ARCHIVE_EXTENSIONS) or demo_submission(actor_id):
        return upload_limit("individual_archive_max_bytes", MAX_UPLOAD_BYTES)
    return upload_limit("individual_submission_max_bytes", MAX_UPLOAD_BYTES)


async def recognize_submission_upload(*, assignment_id, student_id, actor_id, source,
                                      filename, content, content_type, provider, registry=None,
                                      lease=None, original=None, recognition_route=None):
    from backend.services.submissions import _build_answers, _problem_store

    if not content or len(content) > individual_upload_limit(filename, actor_id):
        raise ValidationError("Upload exceeds the supported byte limit.", code="submission_upload_limit_exceeded")
    await run_in_threadpool(submission_repository.validate_submission_access,
                            assignment_id, student_id=student_id)
    assignment = await run_in_threadpool(assignment_repository.get_assignment_unscoped, assignment_id)
    teacher_id = assignment.teacher_id
    if actor_id not in {teacher_id, student_id}:
        raise ValidationError("Upload actor is not authorized.")
    try:
        validate_submission_upload(filename, content, owner_id=actor_id)
    except UploadContractError as exc:
        raise ValidationError("The submission upload is not allowed.", code=exc.code, details=exc.details) from None
    questions = await run_in_threadpool(assignment_repository.get_questions_by_assignment, assignment_id=assignment_id)
    if not questions:
        raise ValidationError("Assignment has no questions")
    def problem_store(items):
        problems = _problem_store(items)
        if original:
            for problem in problems.values():
                problem.pop("test_cases", None)
                problem.pop("criterion", None)
        return problems

    problems = problem_store(questions)
    route = recognition_route or StageProviderRoute(route_id=provider.provider_id, kind="llm", provider=provider)
    await run_in_threadpool(submission_repository.create_submission, assignment_id, student_id=student_id)
    if lease:
        operation = await run_in_threadpool(workflow_repository.get_operation,
            lease.operation_id, owner_id=teacher_id)
        if operation.lease_token != lease.lease_token or operation.attempt != lease.attempt:
            raise ValidationError(code="lease_lost")
        worker_id = lease.worker_id
    else:
        fingerprint = stage_provider_configuration_fingerprint(owner_id=actor_id, route=route, registry=registry)
        input_hash = _digest(dict(sha256=hashlib.sha256(content).hexdigest(), filename=filename,
                                 student_id=student_id, actor_id=actor_id, source=source,
                                 route=fingerprint, questions=problems, version=1))
        await run_in_threadpool(workflow_repository.ensure_workflow, assignment_id=assignment_id, owner_id=teacher_id)
        operation, _ = await run_in_threadpool(
            workflow_repository.create_operation, assignment_id=assignment_id, owner_id=teacher_id,
            operation_type="submission_upload_v2", input_hash=input_hash, retry_existing=False,
            payload=dict(student_id=student_id, actor_id=actor_id),
        )
        if operation.terminal_summary:
            if operation.status == "completed":
                return await run_in_threadpool(submission_repository.get_revision,
                                                operation.terminal_summary["revision_id"], actor_id=actor_id)
            raise ValidationError("Upload needs review before another attempt.",
                                  code=operation.terminal_summary.get("error_code", "submission_parse_failed"))
        worker_id = "submission-upload-" + uuid.uuid4().hex
        operation = await run_in_threadpool(workflow_repository.claim_operation, operation.id,
                                            owner_id=teacher_id, worker_id=worker_id, lease_seconds=960)
    storage = get_storage()
    reporter = ProgressReporter(operation.id)

    async def checkpoint(stage, **updates):
        nonlocal operation
        data = dict(operation.checkpoint or {})
        data.update(updates)
        operation = await run_in_threadpool(workflow_repository.save_operation_checkpoint,
            operation.id, owner_id=teacher_id, expected_attempt=operation.attempt,
            expected_checkpoint_revision=operation.checkpoint_revision,
            expected_lease_token=operation.lease_token, stage=stage, checkpoint=data)

    try:
        async with asyncio.timeout(900):
            revision_id = await run_in_threadpool(submission_upload_repository.stage_revision,
                operation=operation, student_id=student_id, source=source, filename=filename)
            staged = await run_in_threadpool(workflow_repository.get_operation, operation.id, owner_id=teacher_id)
            # Refresh the checkpoint without adopting another worker's claim.
            if staged.lease_token != operation.lease_token or staged.attempt != operation.attempt:
                raise LeaseLost("lease_lost")
            operation = staged
            binding = RecognitionArtifactBindingV1(link="submission_revision", business_id=revision_id)
            fence = dict(fence_operation_id=operation.id, fence_operation_attempt=operation.attempt,
                         fence_lease_token=operation.lease_token)
            candidate_name = "submission-candidate-" + operation.id + ".json"
            candidate = await run_in_threadpool(file_repository.find_latest_linked_file,
                owner_id=teacher_id, kind="submission_parse_candidate_v1",
                original_name_prefix=candidate_name, submission_revision_id=revision_id)
            if candidate is not None:
                # Pre-policy staged candidates may have merged several source files
                # into one transcript. Check the immutable ZIP before publication.
                if filename.lower().endswith(ARCHIVE_EXTENSIONS) and not (operation.checkpoint or {}).get("single_source_checked"):
                    members = await run_in_threadpool(extract_raw_files_from_archive, content, filename,
                                                      content_type=content_type, owner_id=actor_id)
                    if await _individual_project(members, problems):
                        raise ValidationError(PROJECT_MESSAGE, code=MULTIPLE_SOURCE_FILES)
                answers = await run_in_threadpool(_read_candidate, storage, candidate)
            else:
                if (operation.checkpoint or {}).get("parser_pending"):
                    raise ValidationError("The previous parser submission cannot safely be replayed.",
                                          code="provider_submit_uncertain")
                raw_sources = await run_in_threadpool(extract_raw_files_from_archive,
                    content, filename, content_type=content_type, owner_id=actor_id)
                project = await _individual_project(raw_sources, problems)
                if not raw_sources or (len(raw_sources) > 24 and not project):
                    raise ValidationError("A single student upload supports up to 24 source files.",
                                          code="submission_upload_limit_exceeded")
                originals = [original] if original else await run_in_threadpool(file_repository.list_files,
                    owner_id=actor_id, submission_revision_id=revision_id)

                async def persist_original(name, data, media_type):
                    if original:
                        return original
                    digest = hashlib.sha256(data).hexdigest()
                    existing = next((item for item in originals if item.kind == "submission"
                                     and item.original_name == name and item.sha256 == digest
                                     and item.availability_status == "available"), None)
                    if existing is not None:
                        return existing
                    stored = await run_in_threadpool(file_repository.save_file, storage=storage,
                        owner_id=actor_id, kind="submission", original_name=name, content=data,
                        content_type=media_type, submission_revision_id=revision_id, **fence)
                    originals.append(stored)
                    return stored

                await persist_original(filename, content, inspect_upload_content(content, filename, content_type).content_type)
                if project:
                    # For larger projects the ZIP itself preserves every original
                    # path/byte without exceeding the individual member cap.
                    if len(raw_sources) <= 24:
                        for item in raw_sources:
                            await persist_original(item.filename, item.content, item.content_type)
                    raise ValidationError(PROJECT_MESSAGE, code=MULTIPLE_SOURCE_FILES)
                native = False
                texts = []
                failures = []
                read_keys = (operation.checkpoint or {}).get("read_keys", {})
                next_keys = dict(read_keys)
                for index, item in enumerate(raw_sources, 1):
                    if item.pre_error_code or item.content is None:
                        failures.append(dict(index=index, code=item.pre_error_code or "submission_source_empty"))
                        continue
                    try:
                        stored = await persist_original(item.filename, item.content, item.content_type)
                    except (SourceStorageWriteFailed, SourceStorageIntegrityFailed,
                            SourceStorageQuotaExceeded, SourceStorageReservationConflict) as exc:
                        if len(raw_sources) == 1:
                            raise
                        failures.append(dict(index=index, code=exc.code))
                        continue
                    await reporter.set_current_step("recognizing_submission_source", message="Reading submitted work")
                    try:
                        result = await read_question_source(owner_id=teacher_id, task_id=assignment_id,
                            content=item.content, filename=item.filename, content_type=item.content_type,
                            **({"model_owner_id": actor_id} if original else {}),
                            route=route, registry=registry, stored_file_id=stored.id, purpose="submissions",
                            reporter=reporter, binding=binding, retry_key=read_keys.get(stored.id))
                    except (RecognitionError, PdfEvidenceError, HTTPException) as exc:
                        code = ("provider_submit_uncertain" if getattr(exc, "submission_may_exist", False)
                                else classify_background_error(exc, "submission_parse_failed"))
                        # Only a later upload can retry this file. Keep the same
                        # child for successful reads and unresolved dispatches.
                        if isinstance(exc, RecognitionError) and code not in {
                                "provider_submit_uncertain", "recognition_already_running"}:
                            next_keys[stored.id] = worker_id
                        if len(raw_sources) == 1:
                            if next_keys != read_keys:
                                await checkpoint("submission_read_failed", read_keys=next_keys)
                            raise
                        failures.append(dict(index=index, code=code))
                        continue
                    if len(raw_sources) == 1:
                        native = await run_in_threadpool(native_source, item.filename, result.text, problems) is not None
                    texts.append(result.text if native else f"[Source file: {item.filename}]\n{result.text}")
                    if sum(map(len, texts)) > MAX_TRANSCRIPT_CHARS:
                        raise ValidationError("Submission text exceeds the parse budget; it was not truncated.",
                                              code="submission_upload_limit_exceeded")
                if failures:
                    # The archive describes a single revision. Never pass a
                    # partial transcript to the parser or publish it as complete.
                    if next_keys != read_keys:
                        await checkpoint("submission_read_failed", read_keys=next_keys)
                    raise ValidationError("One or more upload sources could not be read.",
                        code=submission_failure_code(f["code"] for f in failures), details={"sources": failures})
                if not native:
                    await checkpoint("submission_parser_pending", parser_pending=True)
                parsed = (await parse_student_answer_sources(
                    [SubmissionSourceInput(revision_id, stored.id if native else originals[0].id,
                        raw_sources[0].filename if native else filename, "text/plain", "\n\n".join(texts))],
                    problems, provider, reporter=reporter, single_attempt=True,
                ))[0]
                try:
                    if parsed.student is None or parsed.unknown_question_ids:
                        raise ValidationError("Answers could not be mapped reliably.",
                                              code=parsed.stable_error_code or "no_matching_answer")
                    raw_answers = parsed.student.get("stu_ans") or []
                    answers = _build_answers({q.q_id: q for q in questions}, raw_answers, native_mapping=native)
                    if len({a["q_id"] for a in answers}) != len(answers):
                        raise ValidationError("Duplicate question mapping.", code="no_matching_answer")
                    if original:
                        found = {a["q_id"] for a in answers}
                        answers.extend(_build_answers({q.q_id: q for q in questions}, [
                            {"q_id": q.q_id, "flag": ["recognition_manual_pending"]}
                            for q in questions if q.q_id not in found]))
                    data = json.dumps(answers, ensure_ascii=False).encode()
                    if len(data) > MAX_CANDIDATE_BYTES:
                        raise ValidationError("Parsed answers exceed the evidence budget.", code="submission_upload_limit_exceeded")
                except ValidationError:
                    # Local validation of a returned answer cannot leave a dispatch pending.
                    if not native and (parsed.status != "parse_failed" or parsed.stable_error_code in _KNOWN_PARSER_FAILURES):
                        await checkpoint("submission_parser_failed", parser_pending=False)
                    raise
                if not original:
                    candidate = await run_in_threadpool(file_repository.save_file, storage=storage,
                        owner_id=teacher_id, kind="submission_parse_candidate_v1", original_name=candidate_name,
                        content=data, content_type="application/json", submission_revision_id=revision_id, **fence)
                    await checkpoint("submission_candidate_ready", candidate_id=candidate.id, single_source_checked=True)
            current_questions = await run_in_threadpool(assignment_repository.get_questions_by_assignment,
                                                         assignment_id=assignment_id)
            if _digest(problem_store(current_questions)) != _digest(problems):
                raise ValidationError("Questions changed during recognition.", code="recognition_plan_changed")
            await reporter.set_current_step("publishing_submission", message="Saving recognized answers")
            return await run_in_threadpool(submission_upload_repository.publish_revision,
                operation=operation, student_id=student_id, answers=answers,
                expected_questions=[(question.id, question.version) for question in questions])
    finally:
        # The worker owns external leases until it records success or terminal failure.
        if lease is None:
            try:
                await asyncio.shield(run_in_threadpool(workflow_repository.release_operation,
                    operation.id, owner_id=teacher_id, worker_id=worker_id, lease_token=operation.lease_token))
            except DomainError:
                pass
