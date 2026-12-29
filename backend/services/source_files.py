"""Resolve and safely read the original files selected by a task workflow.

This is intentionally not a generic stored-file download service.  Every read
starts from an owner-scoped task and recomputes the current workflow operation,
attempt, source, and stored-file relationship before opening storage.
"""
from __future__ import annotations

import hashlib
import logging
from contextlib import closing
from dataclasses import dataclass
from pathlib import PurePosixPath

from backend.db import (
    assignment_repository,
    course_library_repository,
    file_repository,
    source_outcome_repository,
    source_storage_repository,
    workflow_repository,
)
from backend.domain.errors import DomainError
from backend.domain.source_storage import (
    SOURCE_FILE_AVAILABLE,
    SOURCE_FILE_CLEANUP_PENDING,
    SOURCE_FILE_UNAVAILABLE,
    SOURCE_REASON_MISSING,
    SOURCE_REASON_STORAGE_DELETE_FAILED,
    SOURCE_REASON_TASK_FINALIZED,
)
from backend.storage.base import (
    StorageBackend,
    StorageObjectNotFound,
    StorageUnavailable,
)
from backend.services.python_source_encoding import PythonSourceEncodingError, decode_python_submission
from backend.tools.file_processing import DOCUMENT_TEXT_EXTENSIONS, SUBMISSION_TEXT_EXTENSIONS, decode_plain_text, inspect_upload_content


logger = logging.getLogger(__name__)

_ALLOWED_PREVIEW_MIME = {
    "application/pdf": "pdf",
    "image/jpeg": "image",
    "image/png": "image",
    "image/webp": "image",
}
_SNIFF_BYTES = 4096
_MAX_DISPLAY_NAME = 255


class SourcePreviewNotFound(DomainError):
    code = "source_preview_not_found"
    status_code = 404


class SourcePreviewProcessing(DomainError):
    code = "source_preview_processing"
    status_code = 409


class SourcePreviewUnavailable(DomainError):
    code = "source_preview_unavailable"
    status_code = 410


class SourceCleanupPending(DomainError):
    code = "source_cleanup_pending"
    status_code = 409


class SourceUnavailableTaskFinalized(DomainError):
    code = "source_unavailable_task_finalized"
    status_code = 410


class SourceUnavailableMissing(DomainError):
    code = "source_unavailable_missing"
    status_code = 404


class SourcePreviewUnsupportedType(DomainError):
    code = "source_preview_unsupported_type"
    status_code = 415


class SourcePreviewStorageUnavailable(DomainError):
    code = "source_preview_storage_unavailable"
    status_code = 503


@dataclass(frozen=True)
class SourceFileContent:
    content: bytes
    mime_type: str
    display_name: str


@dataclass(frozen=True)
class _ResolvedSource:
    descriptor: dict
    stored: file_repository.StoredFile | None
    inline: bytes | None = None


def _raise_if_source_not_available(stored: file_repository.StoredFile) -> None:
    if stored.availability_status == SOURCE_FILE_CLEANUP_PENDING:
        raise SourceCleanupPending(
            "The task original is being cleaned automatically."
        )
    if stored.availability_status == SOURCE_FILE_UNAVAILABLE:
        if stored.availability_reason == SOURCE_REASON_TASK_FINALIZED:
            raise SourceUnavailableTaskFinalized(
                "The task original was cleaned after completion."
            )
        raise SourceUnavailableMissing("The task original is missing.")


def safe_display_name(value: str | None, *, fallback: str = "source") -> str:
    """Return a bounded basename with control characters removed."""

    normalized = str(value or fallback).replace("\\", "/")
    name = PurePosixPath(normalized).name or fallback
    name = "".join(character for character in name if ord(character) >= 32 and ord(character) != 127)
    if not name:
        name = fallback
    if len(name) <= _MAX_DISPLAY_NAME:
        return name
    suffix = PurePosixPath(name).suffix[:20]
    digest = hashlib.sha256(name.encode("utf-8", errors="replace")).hexdigest()[:12]
    prefix_length = _MAX_DISPLAY_NAME - len(suffix) - len(digest) - 1
    return f"{name[:prefix_length]}~{digest}{suffix}"


def _active_content_type(prefix: bytes) -> str | None:
    """Detect browser-active markup before applying the binary allowlist."""

    sample = prefix[:_SNIFF_BYTES]
    stripped = sample.lstrip(b"\xef\xbb\xbf\x00\t\r\n ").lower()
    if not stripped:
        return None
    if stripped.startswith((b"<!doctype html", b"<html", b"<script", b"<iframe")):
        return "text/html"
    if stripped.startswith(b"<svg") or (
        stripped.startswith(b"<?xml") and b"<svg" in stripped
    ):
        return "image/svg+xml"
    if b"<html" in stripped[:1024] or b"<script" in stripped[:1024]:
        return "text/html"
    return None


def detected_preview_mime(content_prefix: bytes, display_name: str) -> str:
    """Return a content-derived MIME, explicitly preferring active markup."""

    active_type = _active_content_type(content_prefix)
    if active_type is not None:
        return active_type
    return inspect_upload_content(content_prefix, display_name).content_type


def _supports_text_preview(stored: file_repository.StoredFile) -> bool:
    extension = PurePosixPath(stored.original_name).suffix.lower()
    if stored.kind == "problem_source" or stored.knowledge_document_id is not None:
        return extension in DOCUMENT_TEXT_EXTENSIONS or extension in {".json", ".csv"}
    return (stored.kind in {"student_original", "submission", "submission_source", "submission_archive_member"}
            and PurePosixPath(stored.original_name).suffix.lower() in SUBMISSION_TEXT_EXTENSIONS)


def _read_preview_text(data: bytes, name: str) -> str:
    try:
        if PurePosixPath(name).suffix.lower() == ".py":
            return decode_python_submission(data)
        text = decode_plain_text(data)
        if all(ch in "\t\r\n\f" or ord(ch) >= 32 for ch in text):
            return text
    except (PythonSourceEncodingError, UnicodeDecodeError):
        pass
    raise SourcePreviewUnsupportedType("The source could not be read as text.")


def persist_problem_source(
    *,
    storage: StorageBackend,
    owner_id: str,
    task_id: str,
    original_name: str,
    content: bytes,
    content_type: str,
    replacement_file_ids: tuple[str, ...] = (),
    replacement_group_id: str | None = None,
) -> tuple[file_repository.StoredFile, bool]:
    """Save one assignment-linked original, reusing only verified live bytes."""

    digest = hashlib.sha256(content).hexdigest()
    extension = PurePosixPath(safe_display_name(original_name)).suffix.lower()
    for candidate in file_repository.list_files(
        owner_id=owner_id, assignment_id=task_id
    ):
        if (
            candidate.kind != "problem_source"
            or candidate.sha256 != digest
            or candidate.availability_status != SOURCE_FILE_AVAILABLE
            # Older library preflights could save an editable title as the
            # original name. Such a clone must not poison future decoding.
            or PurePosixPath(candidate.original_name).suffix.lower() != extension
            or candidate.content_type != content_type
        ):
            continue
        try:
            with closing(storage.open(candidate.storage_key)) as stream:
                existing = stream.read()
        except StorageObjectNotFound:
            continue
        except StorageUnavailable:
            raise
        except Exception:
            raise StorageUnavailable("storage_unavailable") from None
        if existing == content:
            source_storage_repository.renew_replacement_claim_for_staged_file(
                owner_id=owner_id,
                assignment_id=task_id,
                staged_file_id=candidate.id,
                replacement_file_ids=replacement_file_ids,
                replacement_group_id=replacement_group_id,
            )
            return candidate, False

    saved = file_repository.save_file(
        storage=storage,
        owner_id=owner_id,
        kind="problem_source",
        original_name=safe_display_name(original_name),
        content=content,
        content_type=content_type,
        assignment_id=task_id,
        replacement_file_ids=replacement_file_ids,
        replacement_group_id=replacement_group_id,
    )
    return saved, True


def _unavailable_descriptor(
    *,
    display_name: str,
    source_id: str | None = None,
    file_id: str | None = None,
    mime_type: str | None = None,
    size_bytes: int | None = None,
    reason: str,
    processing: bool = False,
) -> dict:
    return {
        "source_id": source_id,
        "file_id": file_id,
        "display_name": safe_display_name(display_name),
        "mime_type": mime_type,
        "size_bytes": size_bytes,
        "status": "processing" if processing else "unavailable",
        "preview_kind": "unsupported",
        "unavailable_reason": None if processing else reason,
    }


def _open_for_inspection(
    *, storage: StorageBackend, stored: file_repository.StoredFile, task_id: str
) -> tuple[bytes, int]:
    from backend.storage.object import S3Storage
    try:
        if isinstance(storage, S3Storage):
            return storage.inspect_prefix(stored.storage_key, _SNIFF_BYTES, expect_empty=stored.size_bytes == 0)
        with closing(storage.open(stored.storage_key)) as stream:
            prefix = stream.read(_SNIFF_BYTES)
            if not isinstance(prefix, bytes):
                raise StorageUnavailable("storage_unavailable")
            try:
                stream.seek(0, 2)
                size = int(stream.tell())
            except (AttributeError, OSError):
                size = len(prefix)
                while True:
                    chunk = stream.read(64 * 1024)
                    if not isinstance(chunk, bytes):
                        raise StorageUnavailable("storage_unavailable")
                    if not chunk:
                        break
                    size += len(chunk)
            return prefix, size
    except StorageObjectNotFound:
        raise
    except StorageUnavailable:
        raise
    except Exception as exc:
        logger.warning(
            "Source preview storage inspection failed; task_id=%s file_id=%s exception_type=%s",
            task_id,
            stored.id,
            type(exc).__name__,
        )
        raise StorageUnavailable("storage_unavailable") from None


def _descriptor_for_stored(
    *,
    storage: StorageBackend,
    task_id: str,
    source_id: str | None,
    stored: file_repository.StoredFile,
) -> _ResolvedSource:
    display_name = safe_display_name(stored.original_name)
    if stored.availability_status == SOURCE_FILE_CLEANUP_PENDING:
        reason = (
            SOURCE_REASON_STORAGE_DELETE_FAILED
            if stored.availability_reason == SOURCE_REASON_STORAGE_DELETE_FAILED
            else "cleanup_pending"
        )
        return _ResolvedSource(
            descriptor={
                **_unavailable_descriptor(
                    source_id=source_id,
                    file_id=stored.id,
                    display_name=display_name,
                    mime_type=stored.content_type,
                    size_bytes=stored.size_bytes,
                    reason=reason,
                ),
                "status": SOURCE_FILE_CLEANUP_PENDING,
            },
            stored=stored,
        )
    if stored.availability_status == SOURCE_FILE_UNAVAILABLE:
        reason = (
            SOURCE_REASON_TASK_FINALIZED
            if stored.availability_reason == SOURCE_REASON_TASK_FINALIZED
            else SOURCE_REASON_MISSING
        )
        return _ResolvedSource(
            descriptor=_unavailable_descriptor(
                source_id=source_id,
                file_id=stored.id,
                display_name=display_name,
                mime_type=stored.content_type,
                size_bytes=stored.size_bytes,
                reason=reason,
            ),
            stored=stored,
        )
    try:
        prefix, actual_size = _open_for_inspection(
            storage=storage, stored=stored, task_id=task_id
        )
    except StorageObjectNotFound:
        logger.warning(
            "Current source object is missing; task_id=%s file_id=%s",
            task_id,
            stored.id,
        )
        current = file_repository.get_file(
            file_id=stored.id, owner_id=stored.owner_id
        )
        if (
            current is not None
            and current.availability_status == SOURCE_FILE_AVAILABLE
            and current.source_quota_owner_id is not None
        ):
            source_storage_repository.mark_available_source_missing(
                file_id=current.id,
                owner_id=current.owner_id,
                assignment_id=task_id,
            )
            current = file_repository.get_file(
                file_id=stored.id, owner_id=stored.owner_id
            )
        # Finalization may have changed lifecycle state after the initial DTO
        # was loaded but before storage.open. Project that durable state instead
        # of misclassifying a normal cleanup race as an independently missing
        # object. The recursive call cannot reopen a non-available row.
        if (
            current is not None
            and current.availability_status != SOURCE_FILE_AVAILABLE
        ):
            return _descriptor_for_stored(
                storage=storage,
                task_id=task_id,
                source_id=source_id,
                stored=current,
            )
        return _ResolvedSource(
            descriptor=_unavailable_descriptor(
                source_id=source_id,
                file_id=stored.id,
                display_name=display_name,
                mime_type=None,
                size_bytes=stored.size_bytes,
                reason=SOURCE_REASON_MISSING,
            ),
            stored=current or stored,
        )
    except StorageUnavailable:
        # A failed object read says nothing about the other originals.
        return _ResolvedSource(
            descriptor=_unavailable_descriptor(
                source_id=source_id, file_id=stored.id, display_name=display_name,
                mime_type=stored.content_type, size_bytes=stored.size_bytes, reason="storage_unavailable",
            ),
            stored=stored,
        )

    mime_type = detected_preview_mime(prefix, display_name)
    preview_kind = _ALLOWED_PREVIEW_MIME.get(mime_type)
    if _supports_text_preview(stored):
        # The intake MIME covers the full file. The bounded prefix can end
        # inside a multibyte character. Always validate all bytes on open.
        if stored.content_type == "text/plain" or not prefix or mime_type == "text/plain":
            mime_type, preview_kind = "text/plain", "text"
    if preview_kind is None and (stored.kind == "problem_source" or stored.knowledge_document_id is not None):
        attachment_types = {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                            ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff"}
        if mime_type == attachment_types.get(PurePosixPath(display_name).suffix.lower()):
            preview_kind = "attachment"
    if preview_kind is None:
        return _ResolvedSource(
            descriptor=_unavailable_descriptor(
                source_id=source_id,
                file_id=stored.id,
                display_name=display_name,
                mime_type=mime_type,
                size_bytes=actual_size,
                reason="unsupported_type",
            ),
            stored=stored,
        )
    return _ResolvedSource(
        descriptor={
            "source_id": source_id,
            "file_id": stored.id,
            "display_name": display_name,
            "mime_type": mime_type,
            "size_bytes": actual_size,
            "status": "available",
            "preview_kind": preview_kind,
            "unavailable_reason": None,
        },
        stored=stored,
    )


def _owned_assignment_file(
    *, file_id: str, owner_id: str, task_id: str
) -> file_repository.StoredFile:
    stored = file_repository.get_file(file_id=file_id, owner_id=owner_id)
    if stored is None or stored.assignment_id != task_id:
        raise SourcePreviewNotFound("Source preview not found.")
    return stored


def _problem_from_workflow_source(
    *,
    storage: StorageBackend,
    task_id: str,
    owner_id: str,
    source_id: str,
    expected_operation_id: str,
    expected_attempt: int,
    expected_operation_type: str,
) -> _ResolvedSource:
    try:
        source_operation = workflow_repository.get_operation(
            expected_operation_id, owner_id=owner_id
        )
        source = source_outcome_repository.get_source(source_id, owner_id=owner_id)
    except DomainError:
        raise SourcePreviewNotFound("Source preview not found.") from None
    if (
        source_operation.assignment_id != task_id
        or source_operation.operation_type != expected_operation_type
        or source_operation.attempt != expected_attempt
        or source.assignment_id != task_id
        or source.operation_id != expected_operation_id
        or source.attempt != expected_attempt
    ):
        raise SourcePreviewNotFound("Source preview not found.")
    stored = _owned_assignment_file(
        file_id=source.stored_file_id, owner_id=owner_id, task_id=task_id
    )
    if stored.kind != "problem_source":
        raise SourcePreviewNotFound("Source preview not found.")
    return _descriptor_for_stored(
        storage=storage, task_id=task_id, source_id=source.id, stored=stored
    )


def _inline_original(operation, role: str) -> _ResolvedSource | None:
    """Expose only the teacher's input, never generated material or a second stored file."""
    if not operation or operation.operation_type != "problem_source" or role not in {"problem", "rubric"}:
        return None
    payload = operation.payload or {}
    text = payload.get("text")
    if (payload.get("role") != role or payload.get("source_kind") != "inline_text"
            or not isinstance(text, str) or not text):
        return None
    data = text.encode("utf-8")
    return _ResolvedSource(dict(file_id="inline-" + operation.id, source_id=operation.id,
        display_name=role + ".txt", size_bytes=len(data), mime_type="text/plain",
        status="available", preview_kind="text"), None, data)


def _preparation_original(*, storage, task_id, owner_id, selected) -> _ResolvedSource:
    display_name = safe_display_name(selected.get("display_name") or "source")
    source_kind = selected.get("source_kind")
    if source_kind == "inline_text":
        source_id = selected.get("source_operation_id")
        if source_id and selected.get("role") in {"problem", "rubric"}:
            try:
                operation = workflow_repository.get_operation(source_id, owner_id=owner_id)
            except DomainError:
                return _ResolvedSource(_unavailable_descriptor(display_name=display_name, reason="not_persisted"), None)
            if operation.assignment_id == task_id and selected.get("source_attempt", operation.attempt) == operation.attempt:
                inline = _inline_original(operation, selected["role"])
                if inline:
                    return inline
        return _ResolvedSource(_unavailable_descriptor(display_name=display_name, reason="not_persisted"), None)
    if source_kind == "library" and selected.get("source_id"):
        material = course_library_repository.get_material(selected.get("library_material_id"), owner_id)
        clone = file_repository.get_file(file_id=selected.get("stored_file_id"), owner_id=owner_id)
        if material is None or clone is None or clone.sha256 != material.sha256:
            raise SourcePreviewNotFound("Source preview not found.")
        # Assignment-bound copies use the same operation/source fences as uploads.
    elif source_kind == "library":
        material_id = selected.get("library_material_id")
        file_id = selected.get("stored_file_id")
        if not isinstance(material_id, str) or not isinstance(file_id, str):
            return _ResolvedSource(
                descriptor=_unavailable_descriptor(
                    display_name=display_name, reason="not_persisted"
                ),
                stored=None,
            )
        material = course_library_repository.get_material(material_id, owner_id)
        if material is None or material.stored_file_id != file_id:
            raise SourcePreviewNotFound("Source preview not found.")
        stored = file_repository.get_file(file_id=file_id, owner_id=owner_id)
        if (
            stored is None
            or stored.knowledge_document_id != material.document_id
            or stored.assignment_id is not None
        ):
            raise SourcePreviewNotFound("Source preview not found.")
        return _descriptor_for_stored(
            storage=storage, task_id=task_id, source_id=None, stored=stored
        )

    source_id = selected.get("source_id")
    file_id = selected.get("stored_file_id")
    source_operation_id = selected.get("source_operation_id")
    source_attempt = selected.get("source_attempt")
    if not all(isinstance(value, str) for value in (source_id, file_id, source_operation_id)):
        return _ResolvedSource(
            descriptor=_unavailable_descriptor(
                display_name=display_name, reason="not_persisted"
            ),
            stored=None,
        )
    if not isinstance(source_attempt, int) or source_attempt <= 0:
        raise SourcePreviewNotFound("Source preview not found.")
    resolved = _problem_from_workflow_source(
        storage=storage,
        task_id=task_id,
        owner_id=owner_id,
        source_id=source_id,
        expected_operation_id=source_operation_id,
        expected_attempt=source_attempt,
        expected_operation_type="problem_source",
    )
    if resolved.stored is None or resolved.stored.id != file_id:
        raise SourcePreviewNotFound("Source preview not found.")
    return resolved


def _resolve_material_sources(
    *, storage: StorageBackend, task_id: str, owner_id: str, workflow, file_id: str | None = None,
    allowed_roles: set[str] | None = None,
) -> list[tuple[str, _ResolvedSource]]:
    if workflow.question_group_id:
        from backend.services.linked_question_originals import preview_materials
        linked = preview_materials(storage, workflow, owner_id, file_id, allowed_roles)
        if linked is not None:
            return linked
    operation_id = workflow.extract_job_id
    if not operation_id:
        if workflow.problem_file_name:
            return [("problem", _ResolvedSource(
                descriptor=_unavailable_descriptor(
                    display_name=workflow.problem_file_name,
                    reason="not_persisted",
                ),
                stored=None,
            ))]
        return []
    try:
        operation = workflow_repository.get_operation(
            operation_id, owner_id=owner_id
        )
    except DomainError:
        raise SourcePreviewNotFound("Source preview not found.") from None
    if operation.assignment_id != task_id:
        raise SourcePreviewNotFound("Source preview not found.")
    if operation.operation_type == "question_preparation":
        refs = operation.payload.get("source_refs")
        if not isinstance(refs, list):
            refs = (operation.checkpoint or {}).get("source_refs")
        materials = []
        for ref in refs or []:
            if not isinstance(ref, dict) or ref.get("role") not in {"problem", "reference_answer", "rubric", "programming_tests"}:
                continue
            if allowed_roles is not None and ref["role"] not in allowed_roles:
                continue
            if file_id and ref.get("stored_file_id") != file_id and "inline-" + str(ref.get("source_operation_id")) != file_id:
                continue
            try:
                original = _preparation_original(storage=storage, task_id=task_id, owner_id=owner_id, selected=ref)
            except SourcePreviewNotFound:
                # Even the first reference can expire independently. No stored
                # file is attached, so this entry cannot authorize a download.
                original = _ResolvedSource(_unavailable_descriptor(display_name=ref.get("display_name") or "source",
                    source_id=ref.get("source_id") or ref.get("source_operation_id"), reason="missing"), stored=None)
            materials.append((ref["role"], original))
        if materials:
            return materials
    elif operation.operation_type == "problem_extraction":
        source_id = operation.payload.get("source_id")
        if isinstance(source_id, str):
            return [("problem", _problem_from_workflow_source(
                storage=storage,
                task_id=task_id,
                owner_id=owner_id,
                source_id=source_id,
                expected_operation_id=operation.id,
                expected_attempt=operation.attempt,
                expected_operation_type="problem_extraction",
            ))]
    return [("problem", _ResolvedSource(
        descriptor=_unavailable_descriptor(
            display_name=workflow.problem_file_name or "source",
            reason="not_persisted",
            processing=operation.status in {"preparing", "pending"},
        ),
        stored=None,
    ))]


def _resolve_submission_sources(
    *, storage: StorageBackend, task_id: str, owner_id: str, workflow, requested_id: str | None = None
) -> list[_ResolvedSource]:
    if not workflow.parse_job_id:
        return []
    try:
        operation = workflow_repository.get_operation(
            workflow.parse_job_id, owner_id=owner_id
        )
        if (
            operation.assignment_id != task_id
            or operation.operation_type not in {"submission_recognition", "submission_manual_review"}
        ):
            raise SourcePreviewNotFound("Source preview not found.")
        sources = source_outcome_repository.list_sources(
            operation_id=operation.id,
            owner_id=owner_id,
            attempt=operation.attempt,
        )
    except SourcePreviewNotFound:
        raise
    except DomainError:
        raise SourcePreviewNotFound("Source preview not found.") from None

    resolved: list[_ResolvedSource] = []
    for source in sources:
        if (
            source.assignment_id != task_id
            or source.operation_id != operation.id
            or source.attempt != operation.attempt
        ):
            raise SourcePreviewNotFound("Source preview not found.")
        file_id = source.stored_file_id
        if (operation.operation_type == "submission_manual_review"
                and (operation.checkpoint or {}).get("manual_student_container_source_id") == source.id):
            file_id = (operation.payload or {}).get("input_file_id") or file_id
        if requested_id and requested_id != file_id:
            continue
        stored = _owned_assignment_file(
            file_id=file_id, owner_id=owner_id, task_id=task_id
        )
        if stored.kind in {
            "submission_source_reference",
            "submission_archive_member_reference",
        }:
            resolved.append(_ResolvedSource(
                descriptor=_unavailable_descriptor(
                    source_id=source.id,
                    display_name=source.original_name,
                    reason="not_persisted",
                ),
                stored=None,
            ))
            continue
        if stored.kind not in {
            "submission_container",
            "submission_source",
            "submission_archive_member",
        }:
            raise SourcePreviewNotFound("Source preview not found.")
        resolved.append(_descriptor_for_stored(
            storage=storage, task_id=task_id, source_id=source.id, stored=stored
        ))
    return resolved


def _resolve_current_sources(
    *, task_id: str, owner_id: str, storage: StorageBackend, file_id: str | None = None,
    student_id: str | None = None
) -> tuple[object, list[tuple[str, _ResolvedSource]], list[_ResolvedSource]]:
    try:
        assignment_repository.get_assignment(task_id, actor_id=owner_id)
        workflow = workflow_repository.get_live_workflow(
            task_id, owner_id=owner_id
        )
    except DomainError:
        raise SourcePreviewNotFound("Source preview not found.") from None
    roles = None
    from backend.db.models import CollectionMember, StoredFileRecord
    from backend.db.session import session_scope
    from sqlalchemy import select
    query = select(StoredFileRecord).join(CollectionMember, CollectionMember.original_id == StoredFileRecord.id).where(
        CollectionMember.assignment_id == task_id, CollectionMember.student_id == StoredFileRecord.owner_id,
        StoredFileRecord.kind == "student_original")
    if file_id:
        query = query.where(StoredFileRecord.id == file_id)
    if student_id:
        query = query.where(CollectionMember.student_id == student_id)
        from backend.db.models import TaskCollection
        with session_scope() as session:
            collection = session.get(TaskCollection, task_id)
            if not collection or not session.scalar(select(CollectionMember.joined_at).where(
                    CollectionMember.assignment_id == task_id, CollectionMember.student_id == student_id)):
                raise SourcePreviewNotFound("Source preview not found.")
            roles = {"problem", "rubric"} if collection.show_rubric else {"problem"}
    materials = _resolve_material_sources(
        storage=storage, task_id=task_id, owner_id=owner_id, workflow=workflow, file_id=file_id, allowed_roles=roles
    )
    if roles is not None:
        materials = [(role, item) for role, item in materials if role in roles]
    with session_scope() as session:
        originals = [file_repository._record_to_dto(row) for row in session.scalars(query)]
    personal = [_descriptor_for_stored(storage=storage, task_id=task_id,
        source_id="student-" + stored.owner_id, stored=stored) for stored in originals]
    if student_id:
        submissions = personal
    else:
        submissions = _resolve_submission_sources(
            storage=storage, task_id=task_id, owner_id=owner_id, workflow=workflow, requested_id=file_id
        )
        for stored in file_repository.list_current_submission_originals(assignment_id=task_id, teacher_id=owner_id):
            if file_id and stored.id != file_id:
                continue
            submissions.append(_descriptor_for_stored(storage=storage, task_id=task_id,
                source_id=f"revision-{stored.submission_revision_id}-{stored.id}", stored=stored))
        submissions.extend(personal)
    # Preserve the retryable 503 for a failed direct read or a full outage.
    candidates = [item for _, item in materials] + submissions
    originals = [item for item in candidates if item.stored and (not file_id or item.stored.id == file_id)]
    if originals and all(item.descriptor.get("unavailable_reason") == "storage_unavailable" for item in originals):
        raise SourcePreviewStorageUnavailable("Source storage is temporarily unavailable.")
    return workflow, materials, submissions


def describe_source_files(
    *, task_id: str, owner_id: str, storage: StorageBackend
) -> dict:
    workflow, materials, submissions = _resolve_current_sources(
        task_id=task_id, owner_id=owner_id, storage=storage
    )
    usage = source_storage_repository.source_quota_usage(owner_id)
    return {
        "task_id": task_id,
        "workflow_revision": workflow.workflow_revision,
        "source_storage": usage.as_dict(),
        "source_cleanup": source_storage_repository.cleanup_summary(
            assignment_id=task_id, owner_id=owner_id
        ),
        "problem_source": next((item.descriptor for role, item in materials if role == "problem"), None),
        "material_sources": [dict(item.descriptor, role=role) for role, item in materials if item.stored is not None or item.descriptor.get("source_id")],
        "submission_sources": {
            item.descriptor["source_id"]: item.descriptor
            for item in submissions
            if item.descriptor["source_id"] is not None
        },
    }


def _read_current_content(
    *, storage: StorageBackend, stored: file_repository.StoredFile, task_id: str
) -> bytes:
    current = file_repository.get_file(
        file_id=stored.id, owner_id=stored.owner_id
    )
    if current is None:
        raise SourcePreviewNotFound("Source preview not found.")
    if current.size_bytes > 64 * 1024 * 1024:
        raise SourcePreviewUnsupportedType("Source exceeds the supported preview byte limit.")
    _raise_if_source_not_available(current)
    from backend.storage.object import S3Storage
    try:
        # Bound the read in the adapter and verify the representation size.
        # A replaced object may begin with the entire old file.
        if isinstance(storage, S3Storage):
            content, actual_size = storage.inspect_prefix(
                stored.storage_key, max(1, current.size_bytes), expect_empty=current.size_bytes == 0
            )
            if actual_size != current.size_bytes:
                raise StorageUnavailable("storage_unavailable")
        else:
            with closing(storage.open(stored.storage_key)) as stream:
                content = stream.read(64 * 1024 * 1024 + 1)
    except StorageObjectNotFound:
        refreshed = file_repository.get_file(
            file_id=current.id, owner_id=current.owner_id
        )
        if refreshed is None:
            raise SourcePreviewNotFound("Source preview not found.") from None
        _raise_if_source_not_available(refreshed)
        if refreshed.source_quota_owner_id is not None:
            source_storage_repository.mark_available_source_missing(
                file_id=refreshed.id,
                owner_id=refreshed.owner_id,
                assignment_id=task_id,
            )
            refreshed = file_repository.get_file(
                file_id=current.id, owner_id=current.owner_id
            )
            if refreshed is None:
                raise SourcePreviewNotFound("Source preview not found.") from None
            _raise_if_source_not_available(refreshed)
        raise SourceUnavailableMissing("The task original is missing.") from None
    except StorageUnavailable:
        raise SourcePreviewStorageUnavailable(
            "Source storage is temporarily unavailable."
        ) from None
    except Exception as exc:
        logger.warning(
            "Source preview storage read failed; task_id=%s file_id=%s exception_type=%s",
            task_id,
            stored.id,
            type(exc).__name__,
        )
        raise SourcePreviewStorageUnavailable(
            "Source storage is temporarily unavailable."
        ) from None
    if not isinstance(content, bytes):
        raise SourcePreviewStorageUnavailable(
            "Source storage is temporarily unavailable."
        )
    if (
        len(content) != stored.size_bytes
        or hashlib.sha256(content).hexdigest() != stored.sha256
    ):
        logger.warning(
            "Current source object integrity check failed; task_id=%s file_id=%s",
            task_id,
            stored.id,
        )
        raise SourcePreviewStorageUnavailable(
            "Source storage is temporarily unavailable."
        )
    return content


def read_source_file_content(
    *, task_id: str, file_id: str, owner_id: str, storage: StorageBackend, as_text: bool = False,
    student_id: str | None = None
) -> SourceFileContent:
    _workflow, materials, submissions = _resolve_current_sources(
        task_id=task_id, owner_id=owner_id, storage=storage, file_id=file_id, student_id=student_id
    )
    for _, item in materials:
        if item.inline is not None and item.descriptor.get("file_id") == file_id:
            return SourceFileContent(content=item.inline, mime_type="text/plain; charset=utf-8" if as_text else "text/plain",
                                     display_name=item.descriptor["display_name"])
    candidates = [item for _, item in materials] + submissions
    selected = next(
        (
            item
            for item in candidates
            if item.stored is not None and item.descriptor.get("file_id") == file_id
        ),
        None,
    )
    if selected is None:
        raise SourcePreviewNotFound("Source preview not found.")
    descriptor = selected.descriptor
    if descriptor["status"] == "processing":
        raise SourcePreviewProcessing("Source preview is still processing.")
    if descriptor["status"] == SOURCE_FILE_CLEANUP_PENDING:
        raise SourceCleanupPending(
            "The task original is being cleaned automatically."
        )
    if descriptor.get("unavailable_reason") == SOURCE_REASON_TASK_FINALIZED:
        raise SourceUnavailableTaskFinalized(
            "The task original was cleaned after completion."
        )
    if descriptor.get("unavailable_reason") == "missing":
        raise SourceUnavailableMissing("The task original is missing.")
    if descriptor.get("unavailable_reason") == "unsupported_type":
        raise SourcePreviewUnsupportedType(
            "The current source type cannot be previewed."
        )
    if descriptor["status"] != "available" or selected.stored is None:
        raise SourcePreviewUnavailable("Source preview is unavailable.")

    content = _read_current_content(
        storage=storage, stored=selected.stored, task_id=selected.stored.assignment_id or task_id
    )
    # A deletion or revision replacement during object I/O revokes this preview.
    _, current_materials, current_submissions = _resolve_current_sources(
        task_id=task_id, owner_id=owner_id, storage=storage, file_id=file_id, student_id=student_id)
    current_candidates = [item for _, item in current_materials] + current_submissions
    if not any(item.stored is not None and item.stored.id == file_id
               and item.descriptor.get("status") == "available" for item in current_candidates):
        raise SourcePreviewNotFound("Source preview not found.")
    if descriptor["preview_kind"] == "attachment" and not as_text:
        return SourceFileContent(content=content, mime_type="application/octet-stream",
                                 display_name=descriptor["display_name"])
    if descriptor["preview_kind"] == "text":
        text = _read_preview_text(content, descriptor["display_name"])
        return SourceFileContent(content=text.encode("utf-8") if as_text else content,
                                 mime_type="text/plain; charset=utf-8" if as_text else "text/plain",
                                 display_name=descriptor["display_name"])
    if as_text:
        raise SourcePreviewUnsupportedType("This original is not a text file.")
    mime_type = detected_preview_mime(
        content[:_SNIFF_BYTES], descriptor["display_name"]
    )
    if mime_type not in _ALLOWED_PREVIEW_MIME:
        raise SourcePreviewUnsupportedType(
            "The current source type cannot be previewed."
        )
    return SourceFileContent(
        content=content,
        mime_type=mime_type,
        display_name=descriptor["display_name"],
    )
