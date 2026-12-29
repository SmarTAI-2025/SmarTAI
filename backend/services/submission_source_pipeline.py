"""Persist and prepare every submission source independently."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import Awaitable, Callable

from fastapi.concurrency import run_in_threadpool

from backend.services.submission_work_budget import local_slot, create_work_task, gather_work
from backend.db import source_outcome_repository, workflow_repository
from backend.db.file_repository import (
    StoredFile,
    archive_member_reference_content,
    create_archive_member_reference,
    delete_unlinked_file,
    find_unlinked_source_file,
    get_file,
    save_file,
)
from backend.domain.errors import DomainError, InvalidTransition, LeaseLost, RecognitionError
from backend.services.background_errors import (
    classify_background_error,
    is_retryable_background_error,
)
from backend.storage import get_storage
from backend.services.class_zip_capacity import ClassZipReaders
from backend.tools.class_zip_memory import LARGE_CLASS_ZIP
from backend.services.question_sources import recognition_has_failure
from backend.services.upload_contract import PROGRAMMING_SOURCE_SUFFIXES, validate_submission_upload
from backend.tools.file_processing import (
    ARCHIVE_EXTENSIONS,
    RawUploadSource,
    archive_member_read_error,
    extract_raw_files_from_archive,
    extract_text_from_upload,
    infer_upload_content_type,
    inspect_baidu_ocr_upload,
)


logger = logging.getLogger(__name__)
BOUNDARY_REVIEW_FLAG = "recognition_boundary_uncertain"
_BOUNDARY_FLAGS = frozenset({BOUNDARY_REVIEW_FLAG, "recognition_boundary_previous_page_failed",
                             "recognition_boundary_next_page_failed"})


@dataclass(frozen=True)
class PreparedSubmissionSource:
    source_id: str
    stored_file_id: str
    filename: str
    content_type: str
    text: str | None
    pre_error_code: str | None = None
    failure_phase: str | None = None
    retryable: bool = False
    recognition: dict | None = None
    whole_source: bool = True
    closed_question_ids: frozenset[str] = frozenset()
    opening_candidates: dict[str, tuple[str, str | None]] | None = None
    read_pages: dict[int, str] | None = None
    leading_answer_headings: dict[int, str] | None = None
    boundary_number_aliases: dict[str, list[str]] | None = None


class ClassZipPaused(RecognitionError):
    """Only the already admitted members have outcomes. Leave the others in the ZIP."""

    def __init__(self, prepared: list[PreparedSubmissionSource], total: int):
        super().__init__("submission_memory_busy")
        self.prepared = prepared
        self.total = total


def has_partial_page_failure(summary):
    summary = summary or {}
    coverage = summary.get("coverage") or {}
    return bool(summary.get("error_code") != "provider_submit_uncertain"
                and coverage.get("processed_pages") and coverage.get("failed_pages")
                and not coverage.get("unprocessed_pages") and not coverage.get("missing_targets"))


def failed_pdf_without_identity(result: source_outcome_repository.WorkflowSourceResult) -> bool:
    outcome = result.outcome
    return (
        result.source.content_type == "application/pdf"
        and result.source.original_name.lower().endswith(".pdf")
        and outcome is not None
        and outcome.status == "parse_failed"
        and outcome.failure_phase in {"ocr", "recognition", "structured_parse"}
        and outcome.stable_error_code != "operation_cancelled"
        and outcome.student_candidate is None
        and outcome.matched_answer_count == 0
    )


def attach_submission_recognition(results, sources, *, verified_question_ids=()):
    """Keep reading uncertainty separate from student identity and correctness."""
    by_source = {source.source_id: source for source in sources if source.recognition}
    output = []
    for result in results:
        source = by_source.get(result.source_id)
        if result.student is None or source is None:
            output.append(result)
            continue
        summary = source.recognition
        closed = getattr(source, "closed_question_ids", ())
        candidates = getattr(source, "opening_candidates", None) or {}
        uncertain = "provider_submit_uncertain" in {result.stable_error_code, summary.get("error_code")}
        openings = (result.student.get("recognition") or {}).get("source_opening_hashes", {})
        verified = set(verified_question_ids)
        for answer in result.student.get("stu_ans", []):
            q_id, content = answer["q_id"], answer.get("content", "")
            if not isinstance(content, str) or not content.strip():
                continue
            if q_id in closed or (
                q_id in candidates and q_id in openings
                and openings[q_id] == hashlib.sha256(content.encode()).hexdigest()
            ):
                verified.add(q_id)
        student = {**result.student, "recognition": {**result.student.get("recognition", {}), **summary,
            **({"complete_question_ids": sorted(verified)} if verified else {})}}
        # File assessments stay in source diagnostics. Each parsed answer owns
        # its numeric confidence; only concrete source failures propagate here.
        if recognition_has_failure(summary):
            coverage = summary.get("coverage") or {}
            partial_page_failure = not uncertain and has_partial_page_failure(summary)
            boundary_reviews = {}
            if partial_page_failure and (read_pages := getattr(source, "read_pages", None)):
                from backend.services.submission_incremental import page_gap_review_flags
                boundary_reviews = page_gap_review_flags(read_pages, coverage["failed_pages"],
                    source.leading_answer_headings or {}, student.get("stu_ans", []), source.boundary_number_aliases)
            flags = ["recognition_needs_review"]
            if summary.get("error_code") or partial_page_failure or coverage.get("missing_targets"):
                flags.append("recognition_failed")
            for key in ("failed_pages", "unprocessed_pages"):
                pages = coverage.get(key) or []
                if pages:
                    flags.append(f"recognition_{key}:" + ",".join(str(page) for page in pages))
            answers = []
            for answer in student.get("stu_ans", []):
                q_id = answer["q_id"]
                existing = [flag for flag in (answer.get("flag") or []) if flag not in _BOUNDARY_FLAGS]
                has_content = bool((answer.get("content") or "").strip())
                if partial_page_failure and has_content:
                    # The file's failed page is not evidence that this answer is missing.
                    # Keep independent structured failures, for example invalid content fields.
                    if "recognition_manual_pending" not in existing:
                        existing = [flag for flag in existing if flag not in {
                            "recognition_failed", "recognition_incomplete", "recognition_needs_review",
                        } and not flag.startswith("recognition_failed_pages:")]
                    directions = boundary_reviews.get(q_id, ())
                    added = [BOUNDARY_REVIEW_FLAG, *directions] if directions else []
                elif q_id in verified:
                    added = []
                else:
                    added = flags
                answers.append(dict(answer, flag=list(dict.fromkeys([*existing, *added]))))
            student["stu_ans"] = answers
            result = replace(result, status="parse_failed",
                stable_error_code="provider_submit_uncertain" if uncertain else summary.get("error_code") or "submission_parse_failed",
                failure_phase="recognition", retryable=False if uncertain else bool(summary.get("retryable", True)))
        output.append(replace(result, student=student))
    return output


async def _persist_archive_container(
    *,
    content: bytes,
    filename: str,
    content_type: str | None,
    owner_id: str,
    task_id: str,
    job_id: str,
    job_attempt: int,
    operation_lease_token: str | None = None,
) -> StoredFile:
    digest = hashlib.sha256(content).hexdigest()
    operation = await run_in_threadpool(
        workflow_repository.get_operation,
        job_id,
        owner_id=owner_id,
    )
    if operation.attempt != job_attempt:
        raise RuntimeError("submission_source_persistence_failed")
    await run_in_threadpool(
        source_outcome_repository.assert_source_write_fence,
        owner_id=owner_id,
        assignment_id=task_id,
        operation_id=job_id,
        expected_attempt=job_attempt,
        expected_lease_token=operation_lease_token,
    )
    for file_id in operation.artifact_refs:
        candidate = await run_in_threadpool(get_file, file_id=file_id, owner_id=owner_id)
        if (
            candidate is not None
            and candidate.assignment_id == task_id
            and candidate.kind == "submission_container"
            and candidate.sha256 == digest
            and candidate.availability_status == "available"
        ):
            return candidate

    storage = get_storage()
    storage_prefix = (
        f"assignments/{task_id}/submission-containers/{job_id}/{job_attempt}"
    )
    stored = await run_in_threadpool(
        find_unlinked_source_file,
        owner_id=owner_id,
        assignment_id=task_id,
        kind="submission_container",
        sha256=digest,
        storage_prefix=storage_prefix,
    )
    if stored is None:
        stored = await run_in_threadpool(
            save_file,
            storage=storage,
            owner_id=owner_id,
            kind="submission_container",
            original_name=filename,
            content=content,
            content_type=infer_upload_content_type(filename, content_type, content),
            storage_prefix=storage_prefix,
            assignment_id=task_id,
            fence_operation_id=(
                job_id if operation_lease_token is not None else None
            ),
            fence_operation_attempt=(
                job_attempt if operation_lease_token is not None else None
            ),
            fence_lease_token=operation_lease_token,
        )
    try:
        await run_in_threadpool(
            workflow_repository.save_operation_checkpoint,
            job_id,
            owner_id=owner_id,
            expected_attempt=job_attempt,
            expected_checkpoint_revision=operation.checkpoint_revision,
            stage="submission_container_saved",
            checkpoint={"container_file_id": stored.id},
            artifact_refs=[stored.id],
            expected_lease_token=operation_lease_token,
        )
    except Exception:
        winner: StoredFile | None = None
        try:
            latest = await run_in_threadpool(
                workflow_repository.get_operation,
                job_id,
                owner_id=owner_id,
            )
            for file_id in latest.artifact_refs:
                candidate = await run_in_threadpool(
                    get_file,
                    file_id=file_id,
                    owner_id=owner_id,
                )
                if (
                    candidate is not None
                    and candidate.assignment_id == task_id
                    and candidate.kind == "submission_container"
                    and candidate.sha256 == digest
                    and candidate.availability_status == "available"
                ):
                    winner = candidate
                    break
        except Exception as recovery_exc:
            logger.warning(
                "Archive checkpoint winner could not be read; exception_type=%s",
                type(recovery_exc).__name__,
            )
        await run_in_threadpool(
            delete_unlinked_file,
            storage=storage,
            file_id=stored.id,
            owner_id=owner_id,
            assignment_id=task_id,
            fence_operation_id=job_id,
            fence_operation_attempt=job_attempt,
            fence_lease_token=operation_lease_token,
        )
        if winner is not None:
            await run_in_threadpool(
                source_outcome_repository.assert_source_write_fence,
                owner_id=owner_id,
                assignment_id=task_id,
                operation_id=job_id,
                expected_attempt=job_attempt,
                expected_lease_token=operation_lease_token,
            )
            return winner
        raise
    return stored


def failure_phase_for_code(code: str) -> str:
    if code.startswith("submission_archive_"):
        return "archive"
    if code == "submission_source_persistence_failed":
        return "source_persistence"
    if code == "submission_outcome_persistence_failed":
        return "outcome_persistence"
    if code == "submission_persistence_failed":
        return "result_persistence"
    if code in {
        "vision_provider_required",
        "provider_vision_not_supported",
        "ocr_empty_result",
        "ocr_credential_not_found",
        "provider_permission_denied",
        "provider_quota_exceeded",
        "provider_unavailable",
        "provider_submit_uncertain",
        "provider_task_failed",
        "provider_request_failed",
        "provider_download_url_rejected",
        "provider_result_unavailable",
        "provider_result_too_large",
        "ocr_input_invalid",
        "ocr_unsupported_file",
        "ocr_file_too_large",
        "ocr_image_dimension_limit_exceeded",
        "media_inspection_unavailable",
        "media_inspection_busy",
        "media_inspection_timeout",
        "media_inspection_failed",
        "pdf_page_limit_exceeded",
        "pdf_ocr_render_failed",
    }:
        return "ocr"
    if code.startswith("pdf_") or code.startswith("source_") or code.startswith("submission_source_"):
        return "source_read"
    if code in {
        "provider_timeout",
        "provider_unreachable",
        "provider_rate_limited",
        "provider_auth_failed",
        "provider_model_not_found",
        "provider_request_rejected",
        "provider_credentials_unavailable",
        "provider_model_or_endpoint_not_found",
        "provider_upstream_unavailable",
        "provider_response_invalid",
        "provider_image_payload_invalid",
        "provider_message_payload_not_supported",
        "provider_endpoint_dns_failed",
        "provider_endpoint_non_public_address",
        "provider_endpoint_tls_failed",
        "provider_endpoint_redirect_blocked",
        "provider_endpoint_protocol_mismatch",
        "provider_endpoint_response_too_large",
    }:
        return "recognition"
    return "recognition"


def _source_read_failure_phase(code: str, content_type: str) -> str:
    if (
        code in {
            "provider_capacity_unavailable",
            "provider_overloaded",
            "provider_timeout",
            "provider_unreachable",
            "provider_rate_limited",
            "provider_auth_failed",
            "provider_model_not_found",
            "provider_request_rejected",
            "provider_credentials_unavailable",
            "provider_model_or_endpoint_not_found",
            "provider_upstream_unavailable",
            "provider_response_invalid",
            "provider_image_payload_invalid",
            "provider_message_payload_not_supported",
            "provider_endpoint_dns_failed",
            "provider_endpoint_non_public_address",
            "provider_endpoint_tls_failed",
            "provider_endpoint_redirect_blocked",
            "provider_endpoint_protocol_mismatch",
            "provider_endpoint_response_too_large",
            "ocr_credential_not_found",
            "provider_permission_denied",
            "provider_quota_exceeded",
            "provider_unavailable",
            "provider_submit_uncertain",
            "provider_task_failed",
            "provider_request_failed",
            "provider_download_url_rejected",
            "provider_result_unavailable",
            "provider_result_too_large",
            "ocr_input_invalid",
            "ocr_unsupported_file",
            "ocr_file_too_large",
            "ocr_image_dimension_limit_exceeded",
            "media_inspection_unavailable",
            "media_inspection_busy",
            "media_inspection_timeout",
            "media_inspection_failed",
            "pdf_page_limit_exceeded",
        }
        and (content_type.startswith("image/") or content_type == "application/pdf")
    ):
        return "ocr"
    return failure_phase_for_code(code)


async def _persist_and_register(
    *,
    raw: RawUploadSource,
    owner_id: str,
    task_id: str,
    job_id: str,
    job_attempt: int,
    order_index: int,
    container_file: StoredFile | None = None,
    class_zip: bool = False,
    prior_archive_members=None,
    operation_lease_token: str | None = None,
) -> tuple[str, str]:
    storage = get_storage()
    expected_sha256 = (
        hashlib.sha256(raw.content).hexdigest()
        if raw.content is not None
        else hashlib.sha256(archive_member_reference_content(
            container_sha256=container_file.sha256,
            member_name=raw.filename,
        )).hexdigest()
        if container_file is not None
        else ""
    )
    existing = await run_in_threadpool(
        source_outcome_repository.get_source_at_position,
        operation_id=job_id,
        owner_id=owner_id,
        attempt=job_attempt,
        order_index=order_index,
    )
    if existing is not None:
        if not expected_sha256 or existing.sha256 != expected_sha256:
            raise RuntimeError("submission_source_persistence_failed")
        await run_in_threadpool(
            source_outcome_repository.assert_source_write_fence,
            owner_id=owner_id,
            assignment_id=task_id,
            operation_id=job_id,
            expected_attempt=job_attempt,
            expected_lease_token=operation_lease_token,
        )
        return existing.id, existing.stored_file_id

    # Recovery is scoped to one logical source, not merely equal content in
    # the batch: another concurrent member may be saved but not registered yet.
    recovered_kind: str | None = None
    recovered_prefix: str | None = None
    if container_file is not None and raw.content is not None:
        recovered_kind = "submission_archive_member"
        recovered_prefix = (
            f"assignments/{task_id}/submission-sources/{job_id}/{job_attempt}/{order_index}"
        )
    elif container_file is not None:
        recovered_kind = "submission_archive_member_reference"
        recovered_prefix = (
            f"assignments/{task_id}/submission-source-references/"
            f"{job_id}/{job_attempt}/{order_index}"
        )
    elif raw.content is not None:
        recovered_kind = "submission_source"
        recovered_prefix = (
            f"assignments/{task_id}/submission-sources/{job_id}/{job_attempt}/{order_index}"
        )
    stored: StoredFile | None = None
    retry_source_id = await run_in_threadpool(
        source_outcome_repository.find_retry_source_id, operation_id=job_id, owner_id=owner_id,
        expected_attempt=job_attempt, order_index=order_index, sha256=expected_sha256,
    )
    prior_file_id = None
    if retry_source_id is not None:
        previous = await run_in_threadpool(source_outcome_repository.get_source, retry_source_id, owner_id=owner_id)
        prior_file_id = previous.stored_file_id
    elif container_file is not None and prior_archive_members and not class_zip:
        prior_file_id = prior_archive_members.get((order_index, raw.filename, expected_sha256))
    if prior_file_id and not class_zip:
        candidate = await run_in_threadpool(get_file, file_id=prior_file_id, owner_id=owner_id)
        if (candidate is not None and candidate.assignment_id == task_id
                and candidate.sha256 == expected_sha256 and candidate.availability_status == "available"
                and candidate.kind == recovered_kind):
            stored = candidate
    if stored is None and recovered_kind is not None and recovered_prefix is not None and not class_zip:
        stored = await run_in_threadpool(
            find_unlinked_source_file,
            owner_id=owner_id,
            assignment_id=task_id,
            kind=recovered_kind,
            sha256=expected_sha256,
            storage_prefix=recovered_prefix,
        )
    try:
        if stored is not None:
            pass
        elif container_file is not None and raw.content is None:
            stored = await run_in_threadpool(
                create_archive_member_reference,
                storage=storage,
                source_file_id=container_file.id,
                owner_id=owner_id,
                assignment_id=task_id,
                member_name=raw.filename,
                source_order_index=order_index,
                **({"class_zip_error": raw.pre_error_code} if class_zip else {}),
                fence_operation_id=(
                    job_id if operation_lease_token is not None else None
                ),
                fence_operation_attempt=(
                    job_attempt if operation_lease_token is not None else None
                ),
                fence_lease_token=operation_lease_token,
            )
        elif raw.content is None:
            raise RuntimeError("submission_source_persistence_failed")
        else:
            stored = await run_in_threadpool(
                save_file,
                storage=storage,
                owner_id=owner_id,
                kind=(recovered_kind or "submission_source"),
                original_name=raw.filename,
                content=raw.content,
                content_type=raw.content_type,
                storage_prefix=(f"assignments/{task_id}/class-zips/{container_file.id}/{order_index}" if class_zip
                                else f"assignments/{task_id}/submission-sources/{job_id}/{job_attempt}/{order_index}"),
                **({"class_zip_entry": (order_index, raw.filename, raw.pre_error_code, raw.failure_phase)} if class_zip else {}),
                assignment_id=task_id,
                fence_operation_id=(
                    job_id if class_zip or operation_lease_token is not None else None
                ),
                fence_operation_attempt=(
                    job_attempt if class_zip or operation_lease_token is not None else None
                ),
                fence_lease_token=operation_lease_token,
            )
        retry_of_source_id = await run_in_threadpool(
            source_outcome_repository.find_retry_source_id,
            operation_id=job_id,
            owner_id=owner_id,
            expected_attempt=job_attempt,
            order_index=order_index,
            sha256=stored.sha256,
        )
        source, _created = await run_in_threadpool(
            source_outcome_repository.register_source,
            owner_id=owner_id,
            assignment_id=task_id,
            operation_id=job_id,
            expected_attempt=job_attempt,
            order_index=order_index,
            stored_file_id=stored.id,
            retry_of_source_id=retry_of_source_id,
            expected_lease_token=operation_lease_token,
        )
    except Exception as exc:
        if class_zip and isinstance(exc, LeaseLost):
            raise
        if stored is not None and not class_zip:
            await run_in_threadpool(
                delete_unlinked_file,
                storage=storage,
                file_id=stored.id,
                owner_id=owner_id,
                assignment_id=task_id,
                fence_operation_id=job_id,
                fence_operation_attempt=job_attempt,
                fence_lease_token=operation_lease_token,
            )
        try:
            committed = await run_in_threadpool(
                source_outcome_repository.get_source_at_position,
                operation_id=job_id,
                owner_id=owner_id,
                attempt=job_attempt,
                order_index=order_index,
            )
        except Exception:
            committed = None
        if (
            committed is not None
            and expected_sha256
            and committed.sha256 == expected_sha256
        ):
            await run_in_threadpool(
                source_outcome_repository.assert_source_write_fence,
                owner_id=owner_id,
                assignment_id=task_id,
                operation_id=job_id,
                expected_attempt=job_attempt,
                expected_lease_token=operation_lease_token,
            )
            return committed.id, committed.stored_file_id
        logger.warning(
            "Submission source persistence failed; exception_type=%s",
            type(exc).__name__,
        )
        raise RuntimeError("submission_source_persistence_failed") from exc
    return source.id, stored.id


async def prepare_submission_sources(
    *,
    content: bytes | None,
    filename: str,
    content_type: str | None,
    owner_id: str,
    task_id: str,
    job_id: str,
    job_attempt: int,
    ocr_skill,
    operation_lease_token: str | None = None,
    document_ocr_skill=None,
    recovered_ocr_text_by_source: dict[str, str] | None = None,
    blocked_ocr_source_ids: set[str] | None = None,
    before_document_ocr: Callable[[str], Awaitable[None]] | None = None,
    save_document_ocr: Callable[[str, str], Awaitable[None]] | None = None,
    document_ocr_failed: Callable[[str, Exception], Awaitable[None]] | None = None,
    vision_unavailable_code: str | None = None,
    reporter=None,
    recognition_reader=None,
    on_archive_members=None,
    reuse_source=None,
    on_source_ready: Callable[[PreparedSubmissionSource], Awaitable[None]] | None = None,
    retain_payloads: bool = True,
    prior_archive_members=None,
    source_concurrency: int = 1,
    large_zip_pdfs: bool = False,
    zip_manifest=None, document_scopes=None,
) -> list[PreparedSubmissionSource]:
    """Persist originals, then OCR/read each source without batch-wide collapse."""
    container_file: StoredFile | None = None
    is_archive = (filename or "").lower().endswith(ARCHIVE_EXTENSIONS)
    if is_archive and not zip_manifest:
        try:
            container_file = await _persist_archive_container(
                content=content,
                filename=filename or "submissions",
                content_type=content_type,
                owner_id=owner_id,
                task_id=task_id,
                job_id=job_id,
                job_attempt=job_attempt,
                operation_lease_token=operation_lease_token,
            )
        except Exception as exc:
            logger.warning(
                "Submission archive container persistence failed; exception_type=%s",
                type(exc).__name__,
            )
            raise RuntimeError("submission_source_persistence_failed") from exc

    archive_error: str | None = None
    from backend.services import class_zip_sources
    originals = {}
    readers = ClassZipReaders() if LARGE_CLASS_ZIP.get() else None
    fence = dict(owner_id=owner_id, assignment_id=task_id, operation_id=job_id,
                 expected_attempt=job_attempt, expected_lease_token=operation_lease_token)
    try:
        if zip_manifest:
            # Wait before touching storage. Poll memory, not the database or ZIP.
            async with readers.slot() if readers else nullcontext():
                container_file, raw_sources, originals = await run_in_threadpool(
                    class_zip_sources.prepare_members, owner_id, task_id, zip_manifest, on_archive_members is not None)
        else:
            validate_submission_upload(filename, content, class_zip=large_zip_pdfs, owner_id=owner_id)
            raw_sources = await run_in_threadpool(
                extract_raw_files_from_archive,
                content,
                filename,
                content_type=content_type,
                large_zip_pdfs=large_zip_pdfs,
                defer_class_pdfs=large_zip_pdfs,
                owner_id=owner_id,
            )
    except RecognitionError as exc:
        if readers and zip_manifest and exc.code == "submission_memory_busy":
            raise ClassZipPaused([], len(zip_manifest["sizes"])) from exc
        raise
    except (InvalidTransition, LeaseLost):
        raise
    except Exception as exc:
        if zip_manifest:
            container_file = await run_in_threadpool(get_file, file_id=zip_manifest["id"], owner_id=owner_id)
            if not container_file or container_file.availability_status != "available":
                raise
        logger.warning(
            "Submission archive preparation failed; exception_type=%s",
            type(exc).__name__,
        )
        archive_error = classify_background_error(exc, "submission_archive_invalid")
        raw_sources = []

    if not raw_sources:
        code = archive_error or "submission_archive_empty"
        raw_sources = [RawUploadSource(
            filename=filename or "submissions",
            content=None if container_file is not None else content,
            content_type=infer_upload_content_type(
                filename or "submissions", content_type, content or b""
            ),
            pre_error_code=code,
            failure_phase=failure_phase_for_code(code),
            retryable=is_retryable_background_error(code),
        )]
        source_id, stored_file_id = await _persist_and_register(
            raw=raw_sources[0],
            owner_id=owner_id,
            task_id=task_id,
            job_id=job_id,
            job_attempt=job_attempt,
            order_index=0,
            container_file=container_file,
            operation_lease_token=operation_lease_token,
        )
        source = PreparedSubmissionSource(
            source_id=source_id,
            stored_file_id=stored_file_id,
            filename=raw_sources[0].filename,
            content_type=raw_sources[0].content_type,
            text=None,
            pre_error_code=code,
            failure_phase="archive" if container_file is not None else failure_phase_for_code(code),
            retryable=is_retryable_background_error(code),
        )
        if on_source_ready is not None:
            await on_source_ready(source)
        return [source]

    # Eager members own their bytes. A deferred loader retains the container
    # for exactly as long as it needs it.
    del content
    prepared: list[PreparedSubmissionSource] = []
    if is_archive and on_archive_members is not None:
        await on_archive_members(raw_sources)
    positions = {}
    lease_error: LeaseLost | None = None

    def check_lease():
        if lease_error is not None:
            raise lease_error

    if reporter:
        await reporter.set_totals(students=len(raw_sources), questions=(await reporter.snapshot()).total_questions)
        await reporter.set_stage_metrics(files_total=len(raw_sources), files_processed=0)
    async def source_ready(source):
        check_lease()
        # Streaming consumers take ownership of the full source below. They
        # only need the ordered source IDs once the rest of the batch finishes.
        prepared.append(source if retain_payloads or on_source_ready is None else
                        replace(source, text=None, recognition=None))
        if reporter:
            await reporter.increment_stage_metrics(files_processed=1)
        if on_source_ready is not None:
            check_lease()
            await on_source_ready(source)

    if readers is None and (any(raw.load_pdf is not None for raw in raw_sources)
                            or (originals and sum(zip_manifest["sizes"]) > 100 * 1024**2)):
        readers = ClassZipReaders()
    verified = set()

    async def member_ready(index):
        if not zip_manifest or zip_manifest.get("complete") or document_scopes is None:
            return
        verified.add(index)
        if len(verified) == len(raw_sources):
            from backend.db.class_zip_repository import handoff
            await run_in_threadpool(handoff, **fence,
                scopes={name: sorted(ids) for name, ids in document_scopes.items()})

    async def prepare_one(order_index, raw):
        raw_sources[order_index] = None  # The reader now owns this member.
        if raw.load_pdf is not None:
            try:
                raw = await run_in_threadpool(raw.load_pdf)
            except Exception as exc:
                code = archive_member_read_error(exc)
                raw = replace(raw, load_pdf=None, pre_error_code=code, failure_phase="archive",
                              retryable=is_retryable_background_error(code))
        original = originals.get(order_index)
        if original:
            registered, _ = await run_in_threadpool(source_outcome_repository.register_source,
                **fence, order_index=order_index, stored_file_id=original.id)
            source_id, stored_file_id = registered.id, original.id
        else:
            try:
                source_id, stored_file_id = await _persist_and_register(
                    raw=raw,
                    class_zip=bool(zip_manifest),
                    owner_id=owner_id,
                    task_id=task_id,
                    job_id=job_id,
                    job_attempt=job_attempt,
                    order_index=order_index,
                    prior_archive_members=prior_archive_members,
                    container_file=container_file,
                    operation_lease_token=operation_lease_token,
                )
            except LeaseLost:
                raise
            except Exception:
                if container_file is None or raw.content is None:
                    raise
                failed_raw = RawUploadSource(
                    filename=raw.filename,
                    content=None,
                    content_type=raw.content_type,
                    pre_error_code="submission_source_persistence_failed",
                    failure_phase="source_persistence",
                    retryable=True,
                )
                source_id, stored_file_id = await _persist_and_register(
                    raw=failed_raw,
                    owner_id=owner_id,
                    task_id=task_id,
                    job_id=job_id,
                    job_attempt=job_attempt,
                    order_index=order_index,
                    container_file=container_file,
                    operation_lease_token=operation_lease_token,
                )
                raw = failed_raw
        check_lease()
        positions[source_id] = order_index
        if not original and raw.content is not None:
            await member_ready(order_index)
        if raw.pre_error_code:
            if (original and original.kind == "submission_archive_member" and not zip_manifest.get("complete")
                    and await run_in_threadpool(get_storage().exists, original.storage_key)):
                await member_ready(order_index)
            await source_ready(PreparedSubmissionSource(
                source_id=source_id,
                stored_file_id=stored_file_id,
                filename=raw.filename,
                content_type=raw.content_type,
                text=None,
                pre_error_code=raw.pre_error_code,
                failure_phase=raw.failure_phase or failure_phase_for_code(
                    raw.pre_error_code
                ),
                retryable=raw.retryable,
            ))
            return
        if raw.content is None and not original:
            raise RuntimeError("submission_source_persistence_failed")
        reuse = reuse_source is not None and reuse_source(raw, source_id, stored_file_id)
        if original and (not reuse or container_file.availability_status != "unavailable"):
            try:
                if not reuse or not await run_in_threadpool(get_storage().exists, original.storage_key):
                    data = await run_in_threadpool(class_zip_sources.read_member, original, container_file,
                                                   zip_manifest, order_index, fence)
                    if not reuse:
                        raw = replace(raw, content=data)
                    del data
            except LeaseLost:
                raise
            except (DomainError, OSError) as exc:
                # The manifest and ownership were checked before dispatch.
                # Failure to read this member must not cancel sibling readers.
                # No provider request is made here, even for a storage timeout.
                code = exc.code if isinstance(exc, DomainError) else "submission_archive_processing_unavailable"
                if code not in {
                    "submission_retry_source_unavailable", "submission_archive_processing_unavailable",
                    "submission_memory_busy",
                }:
                    raise
                await source_ready(PreparedSubmissionSource(
                    source_id=source_id, stored_file_id=stored_file_id, filename=raw.filename,
                    content_type=raw.content_type, text=None, pre_error_code=code,
                    failure_phase="source_read", retryable=is_retryable_background_error(code)))
                return
            await member_ready(order_index)
        if reuse:
            await source_ready(PreparedSubmissionSource(
                source_id=source_id, stored_file_id=stored_file_id,
                filename=raw.filename, content_type=raw.content_type, text=None,
            ))
            return
        document_ocr_checkpointed = False
        recognition = None
        try:
            if recognition_reader is not None:
                recovered = (recovered_ocr_text_by_source or {}).get(source_id)
                if recovered is not None:
                    text = recovered
                elif source_id in (blocked_ocr_source_ids or set()):
                    raise RuntimeError("provider_submit_uncertain")
                else:
                    read = await recognition_reader(raw, stored_file_id)
                    text, recognition = read.text, read.recognition
            elif document_ocr_skill is not None and not raw.filename.lower().endswith((".docx", *PROGRAMMING_SOURCE_SUFFIXES)):
                recovered = (recovered_ocr_text_by_source or {}).get(source_id)
                if recovered is not None:
                    text = recovered
                elif source_id in (blocked_ocr_source_ids or set()):
                    raise RuntimeError("provider_submit_uncertain")
                else:
                    await inspect_baidu_ocr_upload(
                        raw.content,
                        raw.filename,
                        content_type=raw.content_type,
                    )
                    check_lease()
                    if before_document_ocr is not None:
                        await before_document_ocr(source_id)
                        document_ocr_checkpointed = True
                        check_lease()
                    result = await document_ocr_skill.recognize_document(
                        raw.content,
                        raw.filename,
                        "submissions",
                    )
                    text = result.text
                    if not text.strip():
                        raise RuntimeError("ocr_empty_result")
                    if save_document_ocr is not None:
                        await save_document_ocr(source_id, text)
            else:
                text = await extract_text_from_upload(
                    raw.content,
                    raw.filename,
                    ocr_skill=ocr_skill,
                    purpose="submissions",
                    reporter=reporter,
                    content_type=raw.content_type,
                )
            if not text.strip():
                await source_ready(PreparedSubmissionSource(
                    source_id=source_id,
                    stored_file_id=stored_file_id,
                    filename=raw.filename,
                    content_type=raw.content_type,
                    text=None,
                    pre_error_code="submission_source_empty",
                    failure_phase="source_read",
                    retryable=False,
                ))
            else:
                await source_ready(PreparedSubmissionSource(
                    source_id=source_id,
                    stored_file_id=stored_file_id,
                    filename=raw.filename,
                    content_type=raw.content_type,
                    text=text,
                    recognition=recognition,
                ))
        except LeaseLost:
            # Ownership loss must stop this worker, not become a failed source.
            raise
        except Exception as exc:
            if document_ocr_checkpointed and document_ocr_failed is not None:
                try:
                    await document_ocr_failed(source_id, exc)
                except Exception as checkpoint_exc:
                    logger.warning(
                        "Submission OCR checkpoint cleanup failed; exception_type=%s",
                        type(checkpoint_exc).__name__,
                    )
            code = classify_background_error(exc, "submission_parse_failed")
            if code == "vision_provider_required" and vision_unavailable_code:
                code = vision_unavailable_code
            # A native worker failure belongs to its media, not the archive.
            retryable = is_retryable_background_error(code) or (
                readers is not None and code in {"media_inspection_resource_limit", "pdf_processing_unavailable"}
            )
            if (
                document_ocr_checkpointed
                and bool(getattr(exc, "submission_may_exist", True))
            ):
                if retryable:
                    code = "provider_submit_uncertain"
                retryable = False
            logger.warning(
                "One submission source could not be read; code=%s exception_type=%s",
                code,
                type(exc).__name__,
            )
            await source_ready(PreparedSubmissionSource(
                source_id=source_id,
                stored_file_id=stored_file_id,
                filename=raw.filename,
                content_type=raw.content_type,
                text=None,
                pre_error_code=code,
                failure_phase=_source_read_failure_phase(code, raw.content_type),
                retryable=retryable,
            ))
    gate = asyncio.Semaphore(max(1, min(50, source_concurrency)))
    async def read_source(index):
        nonlocal lease_error
        try:
            pdf = LARGE_CLASS_ZIP.get() and raw_sources[index].content_type == "application/pdf"
            async with local_slot(gate), (readers.slot(pdf=pdf) if readers else nullcontext()):
                check_lease()
                await prepare_one(index, raw_sources[index])
        except LeaseLost as exc:
            # Publish loss before gather wakes: a persisted sibling or queued
            # source can resume before the parent cancels the remaining tasks.
            if lease_error is None:
                lease_error = exc
            raise
    tasks = [create_work_task(read_source(index)) for index in range(len(raw_sources))]
    try:
        await gather_work(*tasks)
    except RecognitionError as exc:
        if exc.code != "submission_memory_busy" or not readers or not readers.paused:
            raise
        # An idle reader exhausted the shared wait. No running file is
        # cancelled, and no failure pointers are manufactured for the rest.
        ready = sorted(prepared, key=lambda source: positions[source.source_id])
        raise ClassZipPaused(ready, len(raw_sources)) from exc
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await gather_work(*tasks, return_exceptions=True)
    return sorted(prepared, key=lambda source: positions[source.source_id])
