"""Submission OCR preserves completed reads through optional crop and persistence failures."""

import pytest

from backend.recognition import math_regions as regions
from backend.recognition.models import RecognitionPolicyV1
from backend.tests.test_math_region_recognition import (
    LOCAL, MATH, ORIGINAL, IndexedReader, synthetic_source,
)
from backend.tests.test_recognition_durable_runs import runner


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["provider_vision_not_supported", "pdf_evidence_timeout", "image_processing_failed"])
async def test_unsent_optional_formula_crop_preserves_page_and_recovers_old_receipt(tmp_path, monkeypatch, cause):
    from backend.domain.errors import RecognitionError
    from backend.services.question_source_batches import read_with_truncation_recovery
    from backend.services.submission_page_recovery import completed_recognition_pages

    is_pdf = cause != "image_processing_failed"
    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file", lambda **_: synthetic_source(is_pdf))
    service, req, pdf, _ = runner(tmp_path)
    req = req.model_copy(update={
        "source": req.source.model_copy(update={"scope": "submission_source"}),
        "purpose": "submissions", "scope": "pages", "pages": [1],
        "policy": RecognitionPolicyV1(version=regions.POLICY, force_visual=True, timeout_mode="response_only"),
    })
    reader = IndexedReader(True, LOCAL, LOCAL)
    if cause != "provider_vision_not_supported":
        from backend.domain.errors import PdfEvidenceError
        from backend.services import recognition_local_evidence
        from backend.tools.pdf_evidence import ImagePrepareRequest, PdfRenderRequest
        method = "read_pdf_evidence" if is_pdf else "read_image_evidence"
        render = getattr(recognition_local_evidence, method)
        async def fail_crop(content, command, **kwargs):
            if isinstance(command, (PdfRenderRequest, ImagePrepareRequest)) and command.region != (0, 0, 1, 1):
                raise PdfEvidenceError(cause)
            return await render(content, command, **kwargs)
        monkeypatch.setattr(recognition_local_evidence, method, fail_crop)
    normal_read = reader.recognize
    async def read(unit):
        if unit.math_read == "crop":
            raise RecognitionError("provider_vision_not_supported")  # before the send boundary
        return await normal_read(unit)
    reader.recognize = read
    opts = dict(engine=reader, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    result = await read_with_truncation_recovery(service, req, pdf, **opts)
    assert result.status == "completed" and result.safe_error_code is None
    assert result.assembly.document.final_markdown == ORIGINAL and len(reader.reads) == 1
    assert result.assembly.raw.read_batch.unprocessed_regions
    assert cause in result.assembly.raw.read_batch.stop_codes
    from backend.recognition.fusion import only_optional_formula_regions_pending
    repair = result.assembly.repair_execution
    different_failure = result.assembly.model_copy(update={
        "repair_execution": repair.model_copy(update={"stop_codes": ["repair_initial_persistence_failed"]}),
    })
    assert not only_optional_formula_regions_pending(different_failure)
    row = service.repository.get_operation(result.operation_id, owner_id=req.source.owner_id)
    old = row  # detached historical row
    old.status = "needs_review"
    old.terminal_summary = dict(row.terminal_summary, error_code=cause)
    monkeypatch.setattr(service.repository, "get_operation", lambda *a, **kw: old)
    prior = [(row.id, req.source.stored_file_id)]
    restored = await completed_recognition_pages(service.store.storage, req, prior, [1])
    assert restored[1].current_usage.total_calls == 0
    old.checkpoint = {**row.checkpoint, "final_artifact_id": None}
    old.terminal_summary = {"error_code": "recognition_timeout"}
    old.artifact_refs = [c["artifact_id"] for c in old.checkpoint["calls"]]
    restored = await completed_recognition_pages(service.store.storage, req, prior, [1])
    assert restored[1].assembly.document.final_markdown == ORIGINAL
    old.checkpoint = {**old.checkpoint, "calls": [{**old.checkpoint["calls"][0], "artifact_id": "other-call"}]}
    assert not await completed_recognition_pages(service.store.storage, req, prior, [1])


@pytest.mark.asyncio
async def test_final_save_timeout_reassembles_from_stored_calls_without_new_model_reads(tmp_path, monkeypatch):
    from backend.domain.errors import RecognitionError
    from backend.services.question_source_batches import read_with_truncation_recovery
    from backend.services.recognition_results import RecognitionResultService

    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file", lambda **_: synthetic_source(True))
    service, req, data, _ = runner(tmp_path)
    req = req.model_copy(update={
        "source": req.source.model_copy(update={"scope": "submission_source"}),
        "purpose": "submissions", "scope": "pages", "pages": [1],
        "policy": RecognitionPolicyV1(version=regions.POLICY, force_visual=True, timeout_mode="response_only"),
    })
    reader = IndexedReader(True, "$" + MATH + "$", "")
    options = dict(engine=reader, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    async def fail_before_final_write(self, assembly, *, timeout_seconds, retry_local):
        assert timeout_seconds is None and retry_local
        raise RecognitionError("recognition_result_save_timeout")

    with monkeypatch.context() as failure:
        failure.setattr(RecognitionResultService, "record", fail_before_final_write)
        first = await read_with_truncation_recovery(service, req, data, **options)
    assert first.safe_error_code == "recognition_result_save_timeout"
    assert len(reader.reads) == 2 and not reader.rechecks
    row = service.repository.get_operation(first.operation_id, owner_id=req.source.owner_id)
    assert not row.terminal_summary.get("final_artifact_id")
    assert all(c["state"] == "stored" for c in row.checkpoint["calls"])

    recovered = await read_with_truncation_recovery(service, req, data, retry_key="continuation:1", **options)
    assert recovered.status == "completed" and recovered.safe_error_code is None
    assert recovered.assembly.document.final_markdown == first.assembly.document.final_markdown
    assert recovered.current_usage.total_calls == 0
    assert len(reader.reads) == 2 and not reader.rechecks
