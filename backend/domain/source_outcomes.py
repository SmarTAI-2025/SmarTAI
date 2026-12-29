"""Public-safe diagnostics for immutable submission-source outcomes.

Persistence and service layers share this pure domain contract without importing
each other.
"""
from __future__ import annotations
from backend.domain.errors import RECOGNITION_ERROR_CODES


SOURCE_OUTCOME_STATUSES = frozenset({
    "parsed",
    "parse_failed",
    "identity_conflict",
    "no_matching_answer",
})

SOURCE_FAILURE_PHASES = frozenset({
    "archive",
    "source_persistence",
    "source_read",
    "ocr",
    "recognition",
    "structured_parse",
    "answer_detection",
    "question_matching",
    "identity",
    "outcome_persistence",
    "result_persistence",
})

SAFE_SOURCE_REASON_CODES = RECOGNITION_ERROR_CODES | frozenset({
    "operation_cancelled",
    "workflow_failed",
    "no_provider_configured",
    "provider_not_enabled",
    "provider_credentials_unavailable",
    "recognition_provider_not_enabled",
    "vision_provider_required",
    "provider_vision_not_supported",
    "provider_timeout",
    "provider_unreachable",
    "provider_rate_limited",
    "provider_auth_failed",
    "provider_model_or_endpoint_not_found",
    "provider_model_not_found",
    "provider_request_rejected",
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
    "media_inspection_resource_limit",
    "source_decode_failed",
    "pdf_character_limit_exceeded",
    "pdf_extraction_busy",
    "pdf_extraction_failed",
    "pdf_extraction_timeout",
    "pdf_ocr_render_failed",
    "pdf_page_limit_exceeded",
    "pdf_processing_unavailable",
    "ocr_empty_result",
    "submission_archive_processing_unavailable",
    "submission_archive_empty",
    "submission_archive_directories_only",
    "submission_archive_nested_unsupported",
    "submission_programming_multiple_files",
    "submission_archive_invalid",
    "submission_archive_limit_exceeded",
    "submission_archive_member_too_large",
    "submission_archive_member_unreadable",
    "submission_archive_member_unsafe_path",
    "submission_source_content_type_mismatch",
    "submission_source_empty",
    "submission_source_unsupported",
    "submission_source_too_large",
    "submission_source_persistence_failed",
    "submission_retry_source_unavailable",
    "submission_result_unavailable",
    "submission_parse_failed",
    "submission_parse_invalid",
    "submission_model_field_too_long",
    "submission_outcome_persistence_failed",
    "submission_persistence_failed",
    "no_answer_content_detected",
    "no_matching_answer",
    "identity_needs_review",
    "duplicate_student_identity",
    "student_identity_conflict",
})

IDENTITY_REASON_CODES = frozenset({
    "identity_needs_review",
    "duplicate_student_identity",
    "student_identity_conflict",
})

NO_MATCH_DIAGNOSTICS = frozenset({
    ("no_answer_content_detected", "answer_detection"),
    ("no_matching_answer", "question_matching"),
})
NO_MATCH_REASON_CODES = frozenset(reason for reason, _phase in NO_MATCH_DIAGNOSTICS)


# These diagnostics establish a problem in the immutable upload itself. Do
# not infer this from a failure phase or from automatic retryability: provider
# uncertainty, credentials, worker failures and unknown errors can recover.
SOURCE_REUPLOAD_REASON_CODES = frozenset({
    "submission_retry_source_unavailable",
    "source_docx_limit_exceeded", "source_docx_invalid", "source_docx_incomplete", "source_text_too_large",
    "submission_archive_empty",
    "submission_archive_directories_only",
    "submission_archive_nested_unsupported",
    "submission_programming_multiple_files",
    "submission_archive_invalid",
    "submission_archive_limit_exceeded",
    "submission_archive_member_too_large",
    "submission_archive_member_unreadable",
    "submission_archive_member_unsafe_path",
    "submission_source_empty",
    "submission_source_content_type_mismatch",
    "submission_source_unsupported",
    "submission_source_too_large",
    "source_decode_failed",
    "pdf_invalid",
    "pdf_encrypted",
    "image_invalid",
    "image_format_mismatch",
    "image_input_too_large",
    "image_multiframe_unsupported",
    "image_mode_unsupported",
    "image_orientation_invalid",
    "image_pixel_limit_exceeded",
})


def source_requires_reupload(reason_code: str | None, retryable: bool) -> bool:
    """Shared by the retry guard and its public per-source projection."""
    return not retryable and reason_code in SOURCE_REUPLOAD_REASON_CODES


def submission_failure_code(codes) -> str:
    """One cause only when the failed sources agree. Uncertain sends retain their billing guard."""
    distinct = set(codes)
    if "provider_submit_uncertain" in distinct:
        return "provider_submit_uncertain"
    if len(distinct) == 1:
        return distinct.pop() or "submission_parse_failed"
    return "submission_batch_incomplete" if distinct else "submission_parse_failed"


def unresolved_source_code(operation_code: str | None) -> str:
    """A missing receipt proves no individual cause, even if a sibling raised."""
    if operation_code in {
        "operation_cancelled", "submission_time_limit_reached", "submission_wall_time_limit_reached",
        "submission_outcome_persistence_failed", "submission_persistence_failed",
    }:
        return operation_code
    return "submission_result_unavailable"


def source_diagnostic_is_valid(
    status: str,
    reason_code: str | None,
    failure_phase: str | None,
) -> bool:
    if status not in SOURCE_OUTCOME_STATUSES:
        return False
    if status == "parsed":
        return reason_code is None and failure_phase is None
    if reason_code not in SAFE_SOURCE_REASON_CODES or failure_phase not in SOURCE_FAILURE_PHASES:
        return False
    if status == "identity_conflict":
        return reason_code in IDENTITY_REASON_CODES and failure_phase == "identity"
    if status == "no_matching_answer":
        return (reason_code, failure_phase) in NO_MATCH_DIAGNOSTICS
    return reason_code not in IDENTITY_REASON_CODES | NO_MATCH_REASON_CODES


def safe_source_diagnostic(
    status: str,
    reason_code: str | None,
    failure_phase: str | None,
) -> tuple[str | None, str | None]:
    """Return a safe public diagnostic even for legacy or corrupted rows."""
    if source_diagnostic_is_valid(status, reason_code, failure_phase):
        return reason_code, failure_phase
    if status == "parsed":
        return None, None
    if status == "identity_conflict":
        return "identity_needs_review", "identity"
    if status == "no_matching_answer":
        return "no_matching_answer", "question_matching"
    return "submission_parse_failed", "recognition"
