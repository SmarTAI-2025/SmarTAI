from __future__ import annotations

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from backend.domain.errors import RecognitionError, ValidationError
from backend.llm.endpoint_policy import ProviderEndpointError
from backend.llm.providers import ProviderRequestError
from backend.llm.registry import SharedPoolLimitError
from backend.services.background_errors import classify_background_error
from backend.tools.structured_llm import RateLimitError, TransientLLMError


def test_classifier_reads_stable_domain_message_when_domain_code_is_generic():
    error = ValidationError("no_provider_configured")

    assert classify_background_error(error, "grading_failed") == "no_provider_configured"


def test_locator_truncation_survives_background_error_projection():
    error = RecognitionError("scan_response_truncated")
    assert classify_background_error(error, "question_preparation_failed") == "scan_response_truncated"


def test_classifier_walks_wrapped_provider_cause():
    try:
        raise TimeoutError("provider request timed out")
    except TimeoutError as cause:
        error = TransientLLMError("provider request failed")
        error.__cause__ = cause

    assert classify_background_error(error, "grading_failed") == "provider_timeout"


def test_explicit_pdf_429_code_is_not_misreported_as_provider_rate_limit():
    error = HTTPException(429, detail={"code": "pdf_extraction_busy"})

    assert classify_background_error(error, "problem_extraction_failed") == "pdf_extraction_busy"


def test_provider_rejection_of_image_input_reports_selected_model_capability():
    error = ProviderRequestError("provider_vision_not_supported", status_code=400)

    assert (
        classify_background_error(error, "submission_parse_failed")
        == "provider_vision_not_supported"
    )


def test_rate_limit_and_persistence_failures_use_distinct_codes():
    assert (
        classify_background_error(RateLimitError("429"), "grading_failed")
        == "provider_rate_limited"
    )
    assert classify_background_error(
        SQLAlchemyError("database unavailable"),
        "grading_failed",
        persistence_code="grading_persistence_failed",
    ) == "grading_persistence_failed"


def test_unknown_exception_uses_safe_fallback_without_exposing_message():
    error = RuntimeError("secret provider response")

    assert classify_background_error(error, "grading_failed") == "grading_failed"


def test_dns_rebinding_block_keeps_its_safe_specific_code():
    error = ProviderEndpointError("provider_endpoint_non_public_address")

    assert classify_background_error(error, "grading_failed") == (
        "provider_endpoint_non_public_address"
    )


@pytest.mark.parametrize(
    "code",
    ["shared_pool_disabled", "shared_pool_daily_limit_reached", "shared_pool_sol_daily_limit_reached"],
)
def test_shared_pool_preflight_failures_keep_their_safe_codes(code):
    cause = SharedPoolLimitError(code)
    error = RuntimeError("provider request was rejected before submission")
    error.__cause__ = cause

    assert classify_background_error(error, "problem_extraction_failed") == code


def test_question_preparation_retry_source_unavailable_is_not_collapsed():
    error = ValidationError("question_preparation_retry_source_unavailable")

    assert classify_background_error(error, "problem_extraction_failed") == (
        "question_preparation_retry_source_unavailable"
    )


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_google_server_errors_explain_provider_outage_without_exposing_response(status):
    from langchain_google_genai.chat_models import GoogleAPIError

    error = GoogleAPIError(code=status, response_json={"error": {"code": status, "message": "private provider response"}})
    assert classify_background_error(error, "submission_parse_failed") == "provider_upstream_unavailable"


def test_wrapped_provider_server_error_retains_specific_outage_reason():
    error = RuntimeError("recognition failed")
    request = httpx.Request("POST", "https://provider.invalid")
    error.__cause__ = httpx.HTTPStatusError(
        "private provider response", request=request, response=httpx.Response(503, request=request)
    )
    assert classify_background_error(error, "submission_parse_failed") == "provider_upstream_unavailable"


def test_application_status_does_not_claim_or_hide_an_upstream_failure():
    error = HTTPException(503, detail="local storage unavailable")
    assert classify_background_error(error, "submission_parse_failed") == "submission_parse_failed"
    error.__cause__ = httpx.ConnectError("unreachable")
    assert classify_background_error(error, "submission_parse_failed") == "provider_unreachable"


def test_unstructured_image_claim_is_not_capability_evidence():
    assert classify_background_error(RuntimeError("This model does not support image input"), "submission_parse_failed") == "submission_parse_failed"


@pytest.mark.parametrize("status,code", [
    (415, "source_content_type_not_allowed"),
    (400, "source_json_invalid"),
    (413, "media_inspection_resource_limit"),
])
def test_actual_upload_validation_errors_keep_their_actionable_codes(status, code):
    assert classify_background_error(HTTPException(status, detail={"code": code}), "problem_extraction_failed") == code
