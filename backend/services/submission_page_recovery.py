"""Read completed pages only from the submitted file's explicit failed-item retry lineage."""
from starlette.concurrency import run_in_threadpool

from backend.db import workflow_repository
from backend.domain.errors import NotFound, RecognitionError
from backend.services.recognition_artifacts import load_prior_submission_assembly
from backend.recognition.durable_records import RecognitionRunCheckpointV1, operation_usage
from backend.services.recognition_runs import OPERATION_TYPE, RecognitionRunResultV1, _zero


def _completed_pages(storage, request, prior_runs, wanted):
    source = request.source
    restored = {}
    for operation_id, original_file_id in prior_runs:
        try:
            row = workflow_repository.get_operation(operation_id, owner_id=source.owner_id)
            artifact_id = (row.terminal_summary or {}).get("final_artifact_id")
            if (row.assignment_id != source.business_id or row.operation_type != OPERATION_TYPE
                    or (row.terminal_summary or {}).get("error_code")
                    or row.status != "completed" or not artifact_id or artifact_id not in (row.artifact_refs or ())):
                continue
            original = source.model_copy(update={"stored_file_id": original_file_id})
            assembly = load_prior_submission_assembly(storage, artifact_id, source=original,
                identity_key=(row.checkpoint or {}).get("identity_key"))
            if assembly is None:
                continue
            old = assembly.raw.request
            doc = assembly.document
            if (old.source != original or old.purpose != "submissions"
                    or old.policy.execution_scope != request.policy.execution_scope
                    or old.scope != "pages" or len(old.pages) != 1 or doc is None
                    or doc.coverage.failed_pages or doc.coverage.unprocessed_pages
                    or doc.coverage.processed_pages != old.pages):
                continue
            page = old.pages[0]
            if page not in wanted or page in restored:
                continue
            checkpoint = RecognitionRunCheckpointV1.model_validate(row.checkpoint)
            restored[page] = RecognitionRunResultV1("already_done", row.id, assembly, _zero(),
                operation_usage(checkpoint, now=row.completed_at), (artifact_id,))
            if restored.keys() == wanted:
                break
        except (NotFound, RecognitionError, ValueError):
            # An unusable receipt supplies no page. The selected retry reads it normally.
            continue
    return restored


async def completed_submission_pages(storage, request, prior_runs, wanted):
    return await run_in_threadpool(_completed_pages, storage, request, prior_runs, set(wanted))
