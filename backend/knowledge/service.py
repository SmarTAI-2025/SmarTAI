from __future__ import annotations

from pathlib import Path
from starlette.concurrency import run_in_threadpool
from fastapi import HTTPException

from backend.db.file_repository import StoredFile, get_file
from backend.db.knowledge_repository import KnowledgeDocument, get_document, request_document_deletion
from backend.rag.chunker import MAX_FILE_BYTES
from backend.services.knowledge_storage import persist_knowledge_upload
from backend.storage import get_storage
from backend.tools.file_processing import IMAGE_MEDIA_TYPES, validate_upload_content
from backend.services.upload_contract import ROLE_EXTENSIONS, upload_limit
from backend.tools.pdf_evidence import MAX_IMAGE_INPUT_BYTES

KNOWLEDGE_UPLOAD_EXTENSIONS = frozenset("." + ext for ext in ROLE_EXTENSIONS["course_knowledge"])


async def ingest_document(*, owner_id: str, original_name: str, content: bytes,
                          content_type: str | None = None, title: str | None = None,
                          retention_policy: str = "retained", origin_assignment_id: str | None = None,
                          registry=None, recognition_route_id=None, native_only: bool = False,
                          retry_incomplete: bool = False,
                          media_slot_timeout_seconds: float | None = 10) -> KnowledgeDocument:
    """Persist before queueing. Upload completion is not whole-book completion.

    Queued callers may wait for a slot under their owning task's lifetime;
    this does not change the isolated decoder's execution timeout.
    """
    from backend.db.knowledge_ingestion_repository import queue_document
    from backend.knowledge.ingestion import frozen_configuration, KnowledgeIngestionWorker

    if not content:
        raise HTTPException(400, detail={"code": "source_empty"})
    maximum = upload_limit("knowledge_max_bytes", MAX_FILE_BYTES)
    if len(content) > maximum:
        raise HTTPException(413, detail={"code": "source_too_large", "max_bytes": maximum})
    safe_name = Path(original_name).name or "knowledge.txt"
    if Path(safe_name).suffix.lower() not in KNOWLEDGE_UPLOAD_EXTENSIONS:
        raise HTTPException(415, detail={"code": "source_type_not_allowed",
                                         "accepted_extensions": sorted(KNOWLEDGE_UPLOAD_EXTENSIONS)})
    extension = Path(safe_name).suffix.lower()
    image = extension in IMAGE_MEDIA_TYPES
    if image and len(content) > MAX_IMAGE_INPUT_BYTES:
        raise HTTPException(413, detail={"code": "source_too_large", "max_bytes": MAX_IMAGE_INPUT_BYTES})
    media_type = (await validate_upload_content(
        content, safe_name, content_type=content_type,
        media_slot_timeout_seconds=media_slot_timeout_seconds,
    )).content_type
    visual = media_type == "application/pdf" or image
    if image and native_only:
        raise HTTPException(422, detail={"code": "knowledge_image_requires_ocr"})
    if registry is None and not native_only:
        from backend.services.task_facade import _registry_for_owner
        registry = await run_in_threadpool(_registry_for_owner, owner_id)
    configuration = frozen_configuration(owner_id, registry, recognition_route_id, native_only=native_only, require_visual=image)
    upload = await run_in_threadpool(persist_knowledge_upload,
        storage=get_storage(), owner_id=owner_id, original_name=safe_name, content=content,
        content_type=media_type, title=(title or Path(safe_name).stem or safe_name)[:512],
        retention_policy=retention_policy, origin_assignment_id=origin_assignment_id,
        ingestion_configuration=configuration)
    document = get_document(upload.document_id, owner_id)
    if document is None:
        raise RuntimeError("Published knowledge upload has no document record")
    # An explicit upload of the same bytes may repair a failed document.
    # Attaching an existing item or saving a question source to the library
    # must never start that work implicitly.
    summary = document.ingestion_summary or {}
    retry = bool(retry_incomplete and not upload.created and summary.get("id")
                 and summary.get("status") in {"partial", "failed", "paused", "cancelled"})
    if not retry and not upload.created and document.status == "ready":
        return document
    # Repair a crash between original publication and queue creation as well.
    job_id = await run_in_threadpool(queue_document, document.id, owner_id, configuration,
        new_version=retry, retry_failed_only=retry, expected_ingestion_id=summary["id"] if retry else None)
    if not visual and len(content) <= 256 * 1024:
        await KnowledgeIngestionWorker(registry_factory=lambda _: registry).run_once(job_id)
    return get_document(document.id, owner_id) or document


def document_file(document: KnowledgeDocument, owner_id: str) -> StoredFile | None:
    return get_file(file_id=document.stored_file_id, owner_id=owner_id) if document.stored_file_id else None


def remove_document(*, document: KnowledgeDocument, owner_id: str):
    return request_document_deletion(document.id, owner_id)
