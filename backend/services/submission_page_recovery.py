"""Restore completed OCR pages from an original's failed-item retry lineage."""
from starlette.concurrency import run_in_threadpool

from backend.db import file_repository, workflow_repository
from backend.domain.errors import NotFound, RecognitionError, SUBMISSION_RESULT_SAVE_ERRORS
from backend.services.recognition_artifacts import ARTIFACT_KIND, load_prior_assignment_assembly
from backend.recognition.cache_identity import canonical_digest
from backend.recognition.executor import LOCAL_IMAGE_FAILURES, LOCAL_PDF_FAILURES
from backend.recognition.fusion import only_optional_formula_regions_pending, retained_formula_panel_failures
from backend.recognition.durable_records import RecognitionRunCheckpointV1, operation_usage
from backend.services.recognition_runs import OPERATION_TYPE, RecognitionRunResultV1, _zero


def _completed_pages(storage, request, prior_runs, wanted):
    source = request.source
    restored = {}
    for operation_id, original_file_id in prior_runs:
        try:
            row = workflow_repository.get_operation(operation_id, owner_id=source.owner_id)
            if row.assignment_id != source.business_id or row.operation_type != OPERATION_TYPE:
                continue
            summary = row.terminal_summary or {}
            artifact_id, error = summary.get("final_artifact_id"), summary.get("error_code")
            save_incomplete = row.status == "needs_review" and error in SUBMISSION_RESULT_SAVE_ERRORS | {"recognition_timeout"}
            optional_stop = (row.status == "needs_review" and not save_incomplete
                             and error in LOCAL_PDF_FAILURES | LOCAL_IMAGE_FAILURES | {"provider_vision_not_supported"})
            if not ((row.status == "completed" and not error) or optional_stop or save_incomplete):
                continue
            original = source.model_copy(update={"stored_file_id": original_file_id})
            checkpoint = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
            if checkpoint.operation_id != row.id or checkpoint.attempt != row.attempt or any(c.state != "stored" for c in checkpoint.calls):
                continue
            if artifact_id:
                if artifact_id != checkpoint.final_artifact_id or artifact_id not in (row.artifact_refs or ()):
                    continue
            elif save_incomplete and checkpoint.calls:
                # A slow local save can commit its object before the worker records its id.
                source_key = canonical_digest(original.model_dump(mode="json"))
                orphan = file_repository.find_latest_assignment_file(owner_id=source.owner_id, assignment_id=source.business_id,
                    kind=ARTIFACT_KIND, original_name_prefix=f"ocr-v2-final-{checkpoint.identity_key}-{source_key}-")
                if orphan is None:
                    continue
                artifact_id = orphan.id
            else:
                continue
            assembly = load_prior_assignment_assembly(storage, artifact_id, source=original, identity_key=checkpoint.identity_key)
            if assembly is None:
                continue
            if optional_stop and error not in assembly.raw.stop_codes:
                continue
            if save_incomplete:
                provenance = list(assembly.raw.locator_provenance)
                if assembly.raw.read_batch:
                    provenance.extend(assembly.raw.read_batch.provenance)
                if assembly.repair_execution:
                    provenance.extend(assembly.repair_execution.provenance)
                dispatched = [(r.kind, r.identity.key, r.artifact_id) for r in provenance if r.origin == "dispatch"]
                if any(not c.artifact_id or c.artifact_id not in (row.artifact_refs or ()) for c in checkpoint.calls):
                    continue
                if sorted(dispatched) != sorted((c.kind, c.identity_key, c.artifact_id) for c in checkpoint.calls):
                    continue
            if optional_stop or save_incomplete:
                if assembly.safe_error_code or not assembly.document or not assembly.document.final_markdown.strip():
                    continue
                if (optional_stop or assembly.raw.stop_codes or (assembly.raw.read_batch and assembly.raw.read_batch.stop_codes)) and not (
                    only_optional_formula_regions_pending(assembly) or retained_formula_panel_failures(assembly)
                ):
                    continue
                if assembly.repair_execution and assembly.repair_execution.stop_codes:
                    continue
            old = assembly.raw.request
            doc = assembly.document
            if (old.source != original or old.purpose != request.purpose
                    or old.policy.execution_scope != request.policy.execution_scope
                    or old.scope != "pages" or len(old.pages) != 1 or doc is None
                    or doc.coverage.failed_pages or doc.coverage.unprocessed_pages
                    or doc.coverage.processed_pages != old.pages):
                continue
            page = old.pages[0]
            if page not in wanted or page in restored:
                continue
            restored[page] = RecognitionRunResultV1("already_done", row.id, assembly, _zero(),
                operation_usage(checkpoint, now=row.completed_at), (artifact_id,))
            if restored.keys() == wanted:
                break
        except (NotFound, RecognitionError, ValueError):
            # An unusable receipt supplies no page. The selected retry reads it normally.
            continue
    return restored


async def completed_recognition_pages(storage, request, prior_runs, wanted):
    return await run_in_threadpool(_completed_pages, storage, request, prior_runs, set(wanted))
