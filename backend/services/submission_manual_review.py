"""Open saved answer structures for manual review without dispatching a model."""
import uuid
import asyncio
import time
from copy import deepcopy
from collections import defaultdict
from backend.services.submission_identity import apply_filename_fallbacks, identity_filename

from fastapi.concurrency import run_in_threadpool

from backend.agents.ingest_agent import recover_native_submission_result, _ocr_identity_candidate
from backend.models import is_programming_question_type
from backend.services.programming_submission_mapping import filename_question_id, is_source_file, may_contain_source
from backend.db import assignment_repository, source_outcome_repository, workflow_repository
from backend.domain.errors import InvalidTransition, NotFound, ValidationError, VersionConflict
from backend.domain.source_outcomes import safe_source_diagnostic, unresolved_source_code
from backend.services import task_facade
from backend.services.submission_archive_ownership import (
    MULTIPLE_SOURCE_FILES, PROJECT_MESSAGE, archive_code_paths, archive_layout, apply_member_identity, join_question_attachments,
)
from backend.services.submission_source_pipeline import (
    PreparedSubmissionSource, failed_pdf_without_identity, prepare_submission_sources,
)
from backend.tools.file_processing import ARCHIVE_EXTENSIONS


async def continue_manually(*, task_id: str, owner_id: str, job_id: str, expected_revision: int, student_count: int | None = None):
    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    origin = workflow_repository.get_operation(job_id, owner_id=owner_id)
    if origin.assignment_id != task_id or origin.operation_type not in {"submission_recognition", "submission_manual_review"}:
        raise NotFound("submission_recognition")
    count_handoff = (origin.operation_type == "submission_manual_review"
        and origin.status == "done" and workflow.parse_job_id == origin.id
        and workflow.presentation_status == "submissions_ready"
        and (origin.checkpoint or {}).get("manual_student_count_required") is True)
    if workflow.active_job_id or (not count_handoff and (
        origin.operation_type != "submission_recognition" or origin.status != "error" or workflow.last_failed_job_id != origin.id
    )):
        raise InvalidTransition("Only the latest stopped or failed recognition can be reviewed manually.")
    if workflow.workflow_revision != expected_revision:
        raise VersionConflict("The task changed before manual review.", code="stale_revision")
    if student_count is not None and (isinstance(student_count, bool) or not isinstance(student_count, int) or not 1 <= student_count <= 500):
        raise ValidationError("student_count_invalid")
    if count_handoff:
        if student_count is None or task_facade._active_submissions(task_id, owner_id):
            raise InvalidTransition("Student rows can only be created for an empty manual review matrix.")
    elif student_count is not None:
        raise InvalidTransition("Open manual review before entering a student count.")
    source_origin_id = (origin.payload or {}).get("source_origin_id", job_id)
    questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
    if (origin.payload or {}).get("question_snapshot") != [[q.id, q.version] for q in questions]:
        raise VersionConflict("Recognition inputs changed.", code="recognition_plan_changed")
    if count_handoff:
        upload = {"filename": origin.payload["filename"], "retry_from": origin.payload["retry_from"]}
        reusable = {}
    else:
        upload = await run_in_threadpool(task_facade.load_submission_retry_upload,
            task_id=task_id, owner_id=owner_id, job_id=source_origin_id, for_manual_review=True)
        reusable = await run_in_threadpool(task_facade._reusable_submission_results,
            owner_id=owner_id, task_id=task_id, payload={**origin.payload, "retry_from": upload["retry_from"]}, questions=questions, include_incomplete=True)
    # A separate local operation keeps the stopped attempt and source outcomes
    # immutable. The model worker does not dispatch this operation type.
    row, _ = workflow_repository.create_operation(
        assignment_id=task_id, owner_id=owner_id, operation_type="submission_manual_review",
        input_hash=task_facade._hash_json([job_id, origin.attempt, expected_revision, student_count]), retry_existing=True,
        payload={**(origin.payload or {}), "retry_from": upload["retry_from"], "manual_origin_id": job_id, "source_origin_id": source_origin_id,
                 "manual_pause": origin.error_code == "operation_cancelled" or bool((origin.payload or {}).get("manual_pause")),
                 "source_state_refs": (origin.checkpoint or {}).get("source_state_refs", {})})
    worker = "manual-review-" + uuid.uuid4().hex
    row = workflow_repository.claim_operation(row.id, owner_id=owner_id, worker_id=worker, lease_seconds=300)
    try:
        # Reuse stored source identities; enumerate any untouched archive members
        # through the same bounded local extraction path used by recognition.
        failed_pdf_files = set()
        source_failures = {}
        for result in source_outcome_repository.list_source_results(
                operation_id=origin.id, owner_id=owner_id, attempt=origin.attempt):
            source = result.source
            if result.outcome and result.outcome.status in {"parse_failed", "no_matching_answer"}:
                source_failures[source.stored_file_id] = (result.outcome.stable_error_code, result.outcome.failure_phase)
            if failed_pdf_without_identity(result):
                failed_pdf_files.add(source.stored_file_id)
            if not count_handoff and origin.payload.get("class_zip"):
                # The saved item may be a placeholder for a failed write.
                # Register the recovered original at this position below.
                continue
            source_outcome_repository.register_source(owner_id=owner_id, assignment_id=task_id,
                operation_id=row.id, expected_attempt=row.attempt, order_index=source.order_index,
                stored_file_id=source.stored_file_id,
                expected_lease_token=row.lease_token)
        workflow_repository.save_operation_checkpoint(row.id, owner_id=owner_id,
            expected_attempt=row.attempt, expected_checkpoint_revision=row.checkpoint_revision,
            expected_lease_token=row.lease_token, stage="manual_sources",
            checkpoint={"source_state_refs": row.payload["source_state_refs"]}, artifact_refs=origin.artifact_refs)
        problems = {q.q_id: task_facade._serialize_problem(q) for q in questions}
        if count_handoff:
            saved_source = next((result for result in source_outcome_repository.list_source_results(
                operation_id=origin.id, owner_id=owner_id, attempt=origin.attempt)
                if result.source.id == origin.checkpoint.get("manual_student_container_source_id")), None)
            if saved_source is None or saved_source.outcome is None:
                raise NotFound("workflow_source")
            mapped = next(source for source in source_outcome_repository.list_sources(
                operation_id=row.id, owner_id=owner_id, attempt=row.attempt)
                if source.stored_file_id == saved_source.source.stored_file_id)
            sources = [PreparedSubmissionSource(mapped.id, mapped.stored_file_id, upload["filename"],
                mapped.content_type, None, saved_source.outcome.stable_error_code,
                saved_source.outcome.failure_phase)]
            unknown_count = True
        else:
            sources = await prepare_submission_sources(
                content=upload["content"], filename=upload["filename"], content_type=upload["content_type"],
                owner_id=owner_id, task_id=task_id, job_id=row.id, job_attempt=row.attempt,
                operation_lease_token=row.lease_token, ocr_skill=None,
                large_zip_pdfs=bool((origin.payload or {}).get("large_zip_pdfs")),
                zip_manifest=(origin.payload or {}).get("class_zip"),
                reuse_source=lambda raw, *_: not may_contain_source(raw.filename, problems))
            # The container fallback means enumeration failed; it is not one student.
            unknown_count = bool(len(sources) == 1 and sources[0].pre_error_code
                and sources[0].filename == upload["filename"]
                and upload["filename"].lower().endswith(ARCHIVE_EXTENSIONS))
        codes, owners, uncertain, blocked = set(), {}, set(), set()
        mode = upload.get("identity_mode", "filename")
        programming = any(is_programming_question_type(q.type) for q in questions)
        archive = not unknown_count and upload["filename"].lower().endswith(ARCHIVE_EXTENSIONS)
        empty_attachments = {}
        if archive and (programming or any(is_source_file(s.filename) for s in sources)):
            codes = await archive_code_paths(sources, problems)
            paths = [s.filename for s in sources if not s.pre_error_code]
            roster = upload.get("roster_entries") if mode == "roster" else []
            owners, uncertain, blocked = archive_layout(paths, codes, roster, programming=programming, problems=problems)
            empty = {s.filename: qid for s in sources if s.pre_error_code == "submission_source_empty"
                     and s.failure_phase == "source_read" and (qid := filename_question_id(s.filename, problems))}
            if empty:
                # Empty members still have validated paths. Test their attribution
                # separately so a duplicate empty file cannot block usable work.
                candidates, ambiguous, projects = archive_layout([*paths, *empty], codes.union(empty), roster,
                    programming=programming, problems=problems)
                empty_attachments = {path: (candidates[path], qid) for path, qid in empty.items()
                                     if path in candidates and path not in ambiguous and path not in projects}
            if all(s.filename in blocked for s in sources):
                raise InvalidTransition(PROJECT_MESSAGE, code=MULTIPLE_SOURCE_FILES)
        originals = {source.id: source for source in source_outcome_repository.list_sources(
            operation_id=row.id, owner_id=owner_id, attempt=row.attempt)}
        current = workflow_repository.get_operation(row.id, owner_id=owner_id)
        workflow_repository.save_operation_checkpoint(row.id, owner_id=owner_id,
            expected_attempt=row.attempt, expected_checkpoint_revision=current.checkpoint_revision,
            expected_lease_token=row.lease_token, stage="manual_sources",
            checkpoint={**(current.checkpoint or {}), "manual_student_count_required": bool(unknown_count and student_count is None),
                "manual_student_container_source_id": sources[0].source_id if unknown_count else None},
            artifact_refs=current.artifact_refs)
        if unknown_count:
            source = sources[0]
            reason, phase = safe_source_diagnostic("parse_failed", source.pre_error_code, source.failure_phase)
            source_outcome_repository.record_outcome(source_id=source.source_id, owner_id=owner_id,
                student_candidate=None, unknown_question_ids=[], retryable=False,
                expected_attempt=row.attempt, expected_lease_token=row.lease_token,
                status="parse_failed", stable_error_code=reason, failure_phase=phase, matched_answer_count=0)
            sources = sources * (student_count or 0)
        students, saved_identity_sources = [], set()
        # Unrecognized filename candidates must not displace saved identities.
        saved_ids = {result.student["stu_id"] for result in reusable.values()}
        pending_outcomes = {}
        for student_index, source in enumerate(sources):
            reason, phase = source_failures.get(source.stored_file_id, (
                unresolved_source_code(origin.error_code), "recognition"))
            if source.pre_error_code:
                reason, phase = source.pre_error_code, source.failure_phase
            key = (source.filename, originals[source.source_id].sha256)
            saved = reusable.get((*key, source.stored_file_id) if row.payload.get("class_zip") else key)
            if archive and is_source_file(source.filename) and source.pre_error_code and not (saved and saved.student):
                reason, phase = safe_source_diagnostic("parse_failed", source.pre_error_code, source.failure_phase)
                pending_outcomes[source.source_id] = (None, dict(status="parse_failed", stable_error_code=reason,
                    failure_phase=phase, matched_answer_count=0))
                continue
            if source.filename in blocked:
                source_outcome_repository.record_outcome(source_id=source.source_id, owner_id=owner_id,
                    student_candidate=None, unknown_question_ids=[], retryable=False,
                    expected_attempt=row.attempt, expected_lease_token=row.lease_token,
                    status="parse_failed", stable_error_code=source.pre_error_code or MULTIPLE_SOURCE_FILES,
                    failure_phase=source.failure_phase or "archive", matched_answer_count=0)
                continue
            had_saved_identity = saved is not None
            if source.text and may_contain_source(source.filename, problems):
                saved = await recover_native_submission_result(source, problems, saved)
            use_pdf_filename = False
            if saved is not None and saved.student is not None:
                saved = apply_member_identity(saved, owners.get(source.filename), source.filename in uncertain,
                    mode if had_saved_identity else "manual_review", native=source.filename in codes)
                student = deepcopy(saved.student)
                outcome = dict(status=saved.status, stable_error_code=saved.stable_error_code,
                    failure_phase=saved.failure_phase, matched_answer_count=saved.matched_answer_count)
                if task_facade._submission_result_incomplete(saved):
                    if not source.pre_error_code and source.stored_file_id not in source_failures:
                        reason = ((student.get("recognition") or {}).get("error_code")
                                  or (saved.stable_error_code if saved.failure_phase != "identity" else None)
                                  or reason)
                    reason, phase = safe_source_diagnostic("parse_failed", reason, phase)
                    outcome.update(status="parse_failed", stable_error_code=reason, failure_phase=phase)
            else:
                use_pdf_filename = source.stored_file_id in failed_pdf_files
                if use_pdf_filename:
                    candidate_id = candidate_name = identity_filename(source.filename)
                elif source.filename in owners:
                    hint = owners[source.filename]
                    candidate_id, candidate_name = hint.student_id, hint.name or "[Unknown Student]"
                else:
                    candidate_id, candidate_name, _ = _ocr_identity_candidate("", source.filename)
                if unknown_count:
                    candidate_id, candidate_name = f"manual-{student_index + 1}", "[Unknown Student]"
                student = dict(stu_id=candidate_id, stu_name=candidate_name, stu_ans=[],
                    identity_status="needs_review", identity_match_method="manual_review")
                reason, phase = safe_source_diagnostic("parse_failed", reason, phase)
                outcome = dict(status="parse_failed", stable_error_code=reason,
                    failure_phase=phase, matched_answer_count=0)
            if not unknown_count and student.get("identity_status") != "matched":
                apply_filename_fallbacks(student, source.filename)
            if had_saved_identity:
                saved_identity_sources.add(source.source_id)
            if saved and saved.student and filename_question_id(source.filename, problems):
                outcome["matched_answer_count"] = 1
            fill_manual_answers(student, questions,
                paused=origin.error_code == "operation_cancelled" or (origin.payload or {}).get("manual_pause"),
                uncertain=outcome.get("stable_error_code") == "provider_submit_uncertain")
            student.update(source_id=None if unknown_count else source.source_id, stored_file_id=source.stored_file_id,
                source_filename=source.filename)
            students.append(student)
            if not unknown_count:
                pending_outcomes[source.source_id] = (student, outcome)
        bindings = {}
        if codes and owners:
            published, bindings = join_question_attachments(students, owners, codes, problems)
            students = list(published.values())
        if empty_attachments:
            _attach_empty_questions(students, bindings, sources, empty_attachments, questions, mode)
        if bindings:
            current = workflow_repository.get_operation(row.id, owner_id=owner_id)
            workflow_repository.save_operation_checkpoint(row.id, owner_id=owner_id,
                expected_attempt=row.attempt, expected_checkpoint_revision=current.checkpoint_revision,
                expected_lease_token=row.lease_token, stage="manual_sources",
                checkpoint={**current.checkpoint, "question_attachment_sources": bindings},
                artifact_refs=current.artifact_refs)
            for student in students:
                anchor = student["source_id"]
                if anchor not in bindings:
                    continue
                members = set(bindings[anchor].values())
                if saved_identity_sources.intersection(members):
                    saved_identity_sources.add(anchor)
                for source_id in members | {anchor}:
                    pending_outcomes[source_id] = (student, pending_outcomes[source_id][1])
        used_ids = set()
        for student in students:
            sid = student["stu_id"]
            if sid in used_ids or (student["source_id"] not in saved_identity_sources and sid in saved_ids):
                suffix = "-" + student["source_id"][-8:]
                student["stu_id"] = sid[:160 - len(suffix)] + suffix
                student["identity_status"] = "needs_review"
            used_ids.add(student["stu_id"])
        for source_id, (student, outcome) in pending_outcomes.items():
            source_outcome_repository.record_outcome(source_id=source_id, owner_id=owner_id,
                student_candidate=student["stu_id"] if student else None, unknown_question_ids=[], retryable=False,
                expected_attempt=row.attempt, expected_lease_token=row.lease_token, **outcome)
        assignment = assignment_repository.get_assignment(task_id, actor_id=owner_id)
        task_facade._commit_imported_submissions(
            task_id=task_id, owner_id=owner_id, course_id=assignment.course_id, students=students,
            replace_existing=bool(origin.payload.get("replace_confirmed")), expected_workflow_revision=expected_revision,
            operation_id=row.id, expected_operation_attempt=row.attempt, expected_lease_token=row.lease_token,
            submission_file_name=upload["filename"], manual_recovery=True)
        updated = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
        return {"status": "ready_for_review", "task_id": task_id, "workflow_revision": updated.workflow_revision}
    except (Exception, asyncio.CancelledError):
        current = workflow_repository.get_operation(row.id, owner_id=owner_id)
        if current.lease_token == row.lease_token:
            workflow_repository.update_operation(row.id, owner_id=owner_id, expected_attempt=row.attempt,
                expected_lease_token=row.lease_token, status="error", error_code="submission_manual_review_failed", completed_at=time.time())
        raise
    finally:
        current = workflow_repository.get_operation(row.id, owner_id=owner_id)
        if current.lease_token == row.lease_token:
            workflow_repository.release_operation(row.id, owner_id=owner_id, worker_id=worker, lease_token=row.lease_token)


def _attach_empty_questions(students, bindings, sources, attachments, questions, mode):
    """Bind a failed member to one question without displacing a transcribed answer."""
    by_id = defaultdict(list)
    for student in students:
        by_id[student["stu_id"].casefold()].append(student)
    names = defaultdict(dict)
    for owner, _ in attachments.values():
        if owner.name:
            names[owner.student_id.casefold()][owner.name.casefold()] = owner.name
    for source in sources:
        if source.filename not in attachments or source.pre_error_code != "submission_source_empty":
            continue
        owner, qid = attachments[source.filename]
        rows = by_id[owner.student_id.casefold()]
        if rows:
            if len(rows) != 1:
                continue
            student = rows[0]
            if owner.name and student["stu_name"].casefold() != owner.name.casefold():
                continue
        else:
            known_names = names[owner.student_id.casefold()]
            if len(known_names) > 1:
                continue
            student = dict(stu_id=owner.student_id, stu_name=next(iter(known_names.values()), "[Unknown Student]"), stu_ans=[],
                identity_status="matched" if known_names and mode != "manual_review" else "needs_review",
                identity_match_method=mode, source_filename=source.filename, source_id=source.source_id,
                stored_file_id=source.stored_file_id)
            fill_manual_answers(student, questions)
            rows.append(student)
            students.append(student)
        answer = next(a for a in student["stu_ans"] if a["q_id"] == qid)
        if not answer.get("content"):
            answer["flag"] = list(dict.fromkeys([*answer.get("flag", []), "recognition_manual_pending", "submission_source_empty"]))
            bindings.setdefault(student["source_id"], {})[qid] = source.source_id


def fill_manual_answers(student, questions, *, paused=False, incomplete_source=False, uncertain=False):
    """Shared matrix completion: never turn unread text into a student's blank answer."""
    answers = {answer["q_id"]: answer for answer in student.get("stu_ans", [])}
    for question in questions:
        if question.q_id not in answers:
            answers[question.q_id] = dict(q_id=question.q_id, number=question.number,
                type=question.type, content="", flag=["recognition_manual_pending"])
        answer = answers[question.q_id]
        if (not uncertain and not incomplete_source
                and question.q_id in (student.get("recognition") or {}).get("model_review_question_ids", [])
                and task_facade._answer_matching_confirmation_allowed(answer.get("flag"), answer.get("content"))):
            continue
        if uncertain and task_facade._answer_recognition_failures(answer.get("flag")):
            answer["flag"] = list(dict.fromkeys([*answer.get("flag", []), "recognition_failed"]))
        if task_facade._metadata_only_recognition_fields(answer.get("flag"), answer.get("content")):
            continue
        if task_facade._answer_recognition_failures(answer.get("flag")) or (incomplete_source and not answer.get("content", "").strip()):
            answer["flag"] = list(dict.fromkeys([*answer.get("flag", []), "recognition_manual_pending",
                "recognition_paused" if paused else "recognition_incomplete"]))
    student["stu_ans"] = list(answers.values())
