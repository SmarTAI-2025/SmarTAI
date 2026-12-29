"""Stable, non-sensitive error classification for background work.

Only codes from this module may cross the durable task/API boundary. Provider
messages and tracebacks remain server-side, while the cause chain is still
inspected so teachers receive a useful, specific reason.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from backend.domain.errors import DomainError, RecognitionError, RECOGNITION_ERROR_CODES
from backend.domain.source_outcomes import SAFE_SOURCE_REASON_CODES
from backend.tools.structured_llm import PermanentLLMError, RateLimitError, StructuredOutputInvalidError


SAFE_BACKGROUND_ERROR_CODES = frozenset({
    "source_library_type_not_allowed",
    "saved_text_recovery_retired",
    "operation_cancelled",
    "workflow_failed",
    "no_provider_configured",
    "provider_not_enabled",
    "provider_credentials_unavailable",
    "recognition_provider_not_enabled",
    "vision_provider_required",
    "provider_vision_not_supported",
    "problem_extraction_failed",
    "question_targets_incomplete",
    "question_rubric_review_failed",
    "question_materials_not_generated",
    "question_preparation_contract_invalid",
    "question_structure_score_mismatch",
    "question_preparation_source_unavailable",
    "question_preparation_retry_source_unavailable",
    "question_preparation_artifact_invalid",
    "question_preparation_artifact_too_large",
    "question_preparation_artifact_sensitive_field",
    "question_preparation_artifact_conflict",
    "question_preparation_provider_configuration_changed",
    "provider_timeout",
    "provider_capacity_unavailable",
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
    "provider_endpoint_tls_failed",
    "provider_endpoint_redirect_blocked",
    "provider_endpoint_protocol_mismatch",
    "provider_endpoint_response_too_large",
    "ocr_credential_not_found",
    "provider_permission_denied",
    "provider_quota_exceeded",
    "provider_unavailable",
    "shared_pool_disabled",
    "shared_pool_daily_limit_reached", "shared_pool_sol_daily_limit_reached",
    "shared_pool_weekly_limit_reached", "shared_pool_budget_pending", "shared_pool_usage_unavailable", "shared_pool_billing_unavailable", "shared_pool_request_too_large",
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
    "ocr_provider_grading_not_supported",
    "material_import_failed",
    "ai_completion_failed",
    "replacement_confirmation_required",
    "stale_revision",
    "submission_parse_failed",
    "submission_batch_incomplete",
    "question_preparation_incomplete",
    "submission_parse_invalid",
    "submission_persistence_failed",
    "submission_source_persistence_failed",
    "submission_retry_source_unavailable",
    "duplicate_student_identity",
    "identity_needs_review",
    "no_answer_content_detected",
    "no_matching_answer",
    "grading_failed",
    "grading_provider_transient",
    "programming_execution_unavailable",
    "code_output_unavailable",
    "programming_reference_conflict",
    "invalid_programming_test_cases",
    "programming_cases_unavailable",
    "programming_case_configuration_invalid",
    "programming_return_value_unavailable",
    "programming_test_material_needs_review",
    "grading_inputs_changed",
    "grading_persistence_failed",
    "grading_provider_configuration_changed",
    "grading_provider_selection_invalid",
    "grading_question_snapshot_invalid",
    "grading_question_snapshot_missing",
    "grading_setup_invalid",
    "invalid_teacher_note_scope",
    "unknown_ai_completion_target",
    "workflow_busy",
    "workflow_revision_conflict",
    "source_decode_failed",
    "source_empty",
    "source_json_invalid",
    "source_content_type_not_allowed",
    "source_mime_type_not_allowed",
    "source_text_too_large",
    "source_too_large",
    "source_type_not_allowed",
    "source_storage_quota_exceeded",
    "source_storage_reservation_conflict",
    "source_storage_write_failed",
    "source_storage_integrity_failed",
    "problem_source_decode_failed",
    "pdf_character_limit_exceeded",
    "pdf_extraction_busy",
    "pdf_extraction_failed",
    "pdf_extraction_timeout",
    "pdf_ocr_render_failed",
    "pdf_page_limit_exceeded",
    "pdf_processing_unavailable",
    "ocr_empty_result",
    "submission_archive_empty",
    "submission_archive_invalid",
    "submission_archive_limit_exceeded",
    "submission_source_empty",
    "submission_source_unsupported",
    "submission_source_too_large",
}) | SAFE_SOURCE_REASON_CODES | RECOGNITION_ERROR_CODES

RETRYABLE_BACKGROUND_ERROR_CODES = frozenset({
    "submission_memory_busy",
    "question_preparation_time_limit_reached", "question_preparation_wall_time_limit_reached",
    "submission_wall_time_limit_reached", "grading_time_limit_reached", "grading_wall_time_limit_reached",
    "knowledge_wall_time_limit_reached",
    "submission_time_limit_reached",
    "source_docx_busy",
    "source_docx_unavailable",
    "source_docx_timeout",
    "provider_capacity_unavailable",
    "provider_overloaded",
    "provider_timeout",
    "provider_unreachable",
    "provider_rate_limited",
    "provider_upstream_unavailable",
    "provider_endpoint_dns_failed",
    "provider_vision_not_supported",
    "provider_unavailable",
    "media_inspection_busy",
    "media_inspection_timeout",
    "pdf_extraction_busy",
    "pdf_extraction_timeout",
    "submission_parse_failed",
    "submission_batch_incomplete",
    "submission_result_unavailable",
    "submission_parse_invalid",
    "submission_persistence_failed",
    "submission_outcome_persistence_failed",
    "submission_source_persistence_failed",
    "submission_archive_processing_unavailable",
    "source_storage_reservation_conflict",
    "source_storage_write_failed",
    "source_storage_integrity_failed",
    "workflow_failed",
})


def safe_background_error_code(value: Any, fallback: str) -> str:
    candidate = value.strip() if isinstance(value, str) else ""
    if candidate in SAFE_BACKGROUND_ERROR_CODES:
        return candidate
    return fallback if fallback in SAFE_BACKGROUND_ERROR_CODES else "workflow_failed"


def is_retryable_background_error(code: str) -> bool:
    return code in RETRYABLE_BACKGROUND_ERROR_CODES


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        # Implicit context can belong to an earlier request, even after
        # `raise ... from None`; only explicit causes explain this failure.
        current = current.__cause__
    return chain


def _provider_network_exception_types() -> tuple[
    tuple[type[BaseException], ...], tuple[type[BaseException], ...]
]:
    timeout_types: tuple[type[BaseException], ...] = (asyncio.TimeoutError, TimeoutError)
    connection_types: tuple[type[BaseException], ...] = (ConnectionError,)
    try:
        import httpx

        timeout_types += (httpx.TimeoutException,)
        connection_types += (httpx.TransportError,)
    except ImportError:  # pragma: no cover - runtime dependency in production
        pass
    try:
        from openai import APIConnectionError, APITimeoutError

        timeout_types += (APITimeoutError,)
        connection_types += (APIConnectionError,)
    except ImportError:  # pragma: no cover - optional provider adapter
        pass
    try:
        from anthropic import APIConnectionError as AnthropicAPIConnectionError
        from anthropic import APITimeoutError as AnthropicAPITimeoutError

        timeout_types += (AnthropicAPITimeoutError,)
        connection_types += (AnthropicAPIConnectionError,)
    except ImportError:  # pragma: no cover - optional provider adapter
        pass
    return timeout_types, connection_types


def _http_status(item: BaseException) -> int | None:
    status_code = getattr(item, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(item, "response", None), "status_code", None)
    if status_code is None:
        status_code = getattr(item, "code", None)
    return status_code if isinstance(status_code, int) else None


def _http_detail(item: HTTPException) -> tuple[str | None, str]:
    detail = item.detail
    if isinstance(detail, dict):
        code = detail.get("code")
        return (str(code) if isinstance(code, str) else None), ""
    return None, detail if isinstance(detail, str) else ""


def provider_failure_diagnostic(exc: Exception):
    """Keep the observed failure even when the public recovery code is uncertain.

    Application 422/503 wrappers are not the provider's HTTP response. Only a
    matching upstream status is exposed, and provider bodies/URLs never leave
    this boundary. This evidence does not authorize another paid call.
    """
    from backend.models import ProviderFailure
    from pydantic import ValidationError

    chain = _exception_chain(exc)
    for item in chain:
        if isinstance(item, DomainError):
            code = item.code
        elif isinstance(item, HTTPException):
            code, _ = _http_detail(item)
        else:
            code = classify_background_error(item, "provider_request_failed")
        try:
            diagnostic = ProviderFailure(code=code)
        except ValidationError:
            continue
        for cause in reversed(chain):
            if isinstance(cause, RecognitionError):
                # Recognition deliberately hides the raw SDK exception. Its
                # explicit upstream field is evidence; its HTTP 422 is not.
                status = cause.upstream_status_code
            elif isinstance(cause, (DomainError, HTTPException)):
                continue
            else:
                status = _http_status(cause)
            if type(status) is int and (
                (code == "provider_upstream_unavailable" and 500 <= status <= 599)
                or (code == "provider_rate_limited" and status == 429)
            ):
                diagnostic.http_status = status
                break
        return diagnostic
    return None


def classify_background_error(
    exc: Exception,
    fallback: str,
    *,
    persistence_code: str | None = None,
) -> str:
    """Classify an exception and its causes into a stable public code."""
    chain = _exception_chain(exc)
    rate_limited = False
    for item in chain:
        if isinstance(item, StructuredOutputInvalidError):
            return "provider_response_invalid"
        if isinstance(item, RateLimitError):
            # The retry boundary already classified this response. Its safe
            # code must survive wrappers/persistence without reparsing prose.
            return item.code
        literal_code = f"{item}".strip()
        if literal_code in SAFE_BACKGROUND_ERROR_CODES:
            if literal_code != "provider_rate_limited":
                return literal_code
            rate_limited = True
        if isinstance(item, DomainError):
            for candidate in (item.code, item.message):
                code = candidate.strip() if isinstance(candidate, str) else ""
                if code in SAFE_BACKGROUND_ERROR_CODES:
                    if code != "provider_rate_limited":
                        return code
                    rate_limited = True
        if isinstance(item, HTTPException):
            code, text = _http_detail(item)
            if code in SAFE_BACKGROUND_ERROR_CODES:
                if code != "provider_rate_limited":
                    return code
                rate_limited = True
            normalized = text.lower()
            if "requires ocr" in normalized:
                return "vision_provider_required"
            if "saved provider credentials cannot be loaded" in normalized:
                return "provider_credentials_unavailable"
            if "ocr returned empty text" in normalized:
                return "ocr_empty_result"
            if "pdf processing requires" in normalized:
                return "pdf_processing_unavailable"
            if "unable to decode file" in normalized:
                return "source_decode_failed"
            if "unsupported file type" in normalized:
                return "submission_source_unsupported"
            if "too large for ocr" in normalized:
                return "submission_source_too_large"


    # Explicit application codes (including local shared-pool caps) take
    # precedence over heuristic classification of provider messages.
    from backend.llm.provider_limits import exhausted_quota_code, structured_quota_code
    # Scan the complete chain for authoritative fields before reading any
    # lossy outer message (which may have retained only usage/remaining text).
    for item in chain:
        if code := structured_quota_code(item):
            return code
    if rate_limited:
        return "provider_rate_limited"
    for item in chain:
        if code := exhausted_quota_code(item):
            return code

    if persistence_code:
        from backend.services.grading_checkpoints import CheckpointWriteError
        if any(isinstance(item, (SQLAlchemyError, CheckpointWriteError)) for item in chain):
            return safe_background_error_code(persistence_code, fallback)

    timeout_types, connection_types = _provider_network_exception_types()
    if any(isinstance(item, timeout_types) for item in chain):
        return "provider_timeout"

    for item in chain:
        # The API's status describes this application. Only a provider
        # response or an explicit cause can establish an upstream status.
        if isinstance(item, (DomainError, HTTPException)):
            continue
        status_code = _http_status(item)
        details = getattr(item, "details", None)
        if status_code == 400:
            from backend.llm.provider_errors import google_configuration_error
            if code := google_configuration_error(details):
                return code
        if status_code in {401, 403}:
            return "provider_auth_failed"
        if status_code == 404:
            return "provider_model_not_found"
        if status_code == 400 or (status_code in {413, 415, 422} and isinstance(exc, PermanentLLMError)):
            return "provider_request_rejected"
        if status_code == 429:
            return "provider_rate_limited"
        if status_code is not None and 500 <= status_code <= 599:
            return "provider_upstream_unavailable"
        if isinstance(item, PermanentLLMError) and any(
            marker in f"{item}".lower()
            for marker in ("401", "403", "auth", "unauthorized", "invalid api key", "permission")
        ):
            return "provider_auth_failed"

    if any(isinstance(item, connection_types) for item in chain):
        return "provider_unreachable"

    for item in chain:
        normalized = f"{item}".lower()
        if any(marker in normalized for marker in (
            "unsafe path in submission archive",
            "bad zip file",
            "not a gzip file",
            "not a bzip2 file",
            "could not be opened successfully",
            "rar extraction failed",
        )):
            return "submission_archive_invalid"
        if any(marker in normalized for marker in (
            "submission archive contains too many files",
            "submission archive contains an oversized file",
            "submission archive expands beyond the safe limit",
        )):
            return "submission_archive_limit_exceeded"

    return safe_background_error_code(fallback, "workflow_failed")
