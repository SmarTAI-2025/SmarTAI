"""Owner-scoped evidence persistence, independent of successful cache reuse.

Callers authorize the business operation before calling this internal service.
A cache key alone grants no access. Saving also requires an available, matching
owner-scoped source row. Reading historical evidence does not reopen an original
that may have been cleaned up. No provider dispatch or retry happens here.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal, TYPE_CHECKING

from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from backend.db import assignment_repository, file_repository
from backend.db.file_repository import StoredFile
from backend.db.models import AssignmentRecord, SubmissionRecord, SubmissionRevisionRecord
from backend.db.session import session_scope
from backend.domain.errors import DomainError, NotFound, RecognitionError
from backend.recognition.artifact_codec import MAX_COMPRESSED_BYTES, PayloadKind, RecognitionArtifactV1, decode_artifact, encode_artifact
from backend.recognition.cache_identity import RecognitionCacheIdentityV1, canonical_digest
from backend.recognition.models import EvidenceModel, RecognitionSourceRefV1
from backend.storage.base import StorageBackend, StorageObjectNotFound

if TYPE_CHECKING:
    from backend.progress.tracker import ProgressReporter

ARTIFACT_KIND = "recognition_artifact_v1"
ARTIFACT_CONTENT_TYPE = "application/vnd.smartai.recognition-artifact+json+gzip"


@dataclass(frozen=True)
class RecognitionCacheLookup:
    status: Literal["hit", "miss", "not_success", "corrupt", "unavailable", "source_unavailable"]
    artifact_id: str | None = None
    envelope: RecognitionArtifactV1 | None = None


class RecognitionArtifactBindingV1(EvidenceModel):
    link: Literal["assignment", "submission_revision", "knowledge_document"]
    business_id: str = Field(strict=True, min_length=1, max_length=240)

    @property
    def repository_links(self):
        return {field: self.business_id if field == f"{self.link}_id" else None for field in (
            "assignment_id", "submission_revision_id", "knowledge_document_id")}


class RecognitionArtifactFenceV1(EvidenceModel):
    operation_id: str = Field(strict=True, min_length=1, max_length=240)
    attempt: int = Field(strict=True, ge=1)
    lease_token: str | None = Field(default=None, min_length=1, max_length=240, repr=False)


def _context(source, identity, binding, authorized_owner_id):
    try:
        source = RecognitionSourceRefV1.model_validate(source.model_dump(warnings=False))
        identity = RecognitionCacheIdentityV1.model_validate(identity.model_dump(warnings=False))
        binding = RecognitionArtifactBindingV1.model_validate(binding.model_dump(warnings=False))
        if binding.link == "knowledge_document":
            raise RecognitionError("recognition_artifact_scope_unsupported")
        if (source.owner_id != authorized_owner_id or identity.owner_id != authorized_owner_id
                or not source.stored_file_id or source.input_sha256 != identity.source_sha256
                or source.content_type != identity.source_content_type or source.business_id != binding.business_id
                or source.scope not in {"assignment_source", "submission_source"}):
            raise ValueError
        if binding.link == "submission_revision" and source.scope != "submission_source":
            raise ValueError
        return source, identity, binding
    except (ValidationError, ValueError, AttributeError, TypeError):
        raise RecognitionError("recognition_artifact_invalid") from None


def _matches_binding(row, binding):
    return all(getattr(row, key) == value for key, value in binding.repository_links.items())


def _legacy_artifact_name(envelope: RecognitionArtifactV1) -> str:
    return f"ocr-{envelope.identity.layer}-{envelope.identity.key}-{envelope.payload_sha256}.json.gz"


def _source_prefix(source, identity):
    return f"ocr-v2-{identity.layer}-{identity.key}-{canonical_digest(source.model_dump(mode='json'))}-"


def artifact_name(envelope: RecognitionArtifactV1) -> str:
    # Namespace the storage lookup, not the persisted V1 identity or payload.
    return f"{_source_prefix(envelope.source, envelope.identity)}{envelope.payload_sha256}.json.gz"


class _LegacyOtherOriginal(Exception):
    """A valid old row for another original is not a corrupted cache object."""


def _get_file(file_id, owner_id):
    try:
        return file_repository.get_file(file_id=file_id, owner_id=owner_id)
    except DomainError:
        raise
    except Exception:
        raise RecognitionError("recognition_artifact_unavailable") from None


def revision_context(revision_id, teacher_id):
    """Authorize the immutable student original separately from teacher artifacts."""
    with session_scope() as session:
        row = session.execute(select(SubmissionRecord.assignment_id, SubmissionRecord.student_id)
            .join(SubmissionRevisionRecord, SubmissionRevisionRecord.submission_id == SubmissionRecord.id)
            .join(AssignmentRecord, AssignmentRecord.id == SubmissionRecord.assignment_id)
            .where(SubmissionRevisionRecord.id == revision_id, AssignmentRecord.teacher_id == teacher_id,
                   AssignmentRecord.deletion_requested_at.is_(None))).one_or_none()
        if row is None:
            raise NotFound("submission_revision")
        return str(row[0]), str(row[1])


def artifact_assignment_id(binding, owner_id):
    if binding.link == "assignment":
        return binding.business_id
    if binding.link == "submission_revision":
        return revision_context(binding.business_id, owner_id)[0]
    raise RecognitionError("recognition_artifact_scope_unsupported")


def _original_file(source, binding, owner_id):
    original = _get_file(source.stored_file_id, owner_id)
    allowed_owners = {owner_id}
    if binding.link == "submission_revision":
        _assignment, student_id = revision_context(binding.business_id, owner_id)
        allowed_owners.add(student_id)
        if original is None:
            original = _get_file(source.stored_file_id, student_id)
    if original is not None and (original.owner_id not in allowed_owners or original.id != source.stored_file_id):
        raise RecognitionError("recognition_source_mismatch")
    return original


def _active_source(source, identity, binding, owner_id):
    source, identity, binding = _context(source, identity, binding, owner_id)
    try:
        assignment_repository.get_assignment(artifact_assignment_id(binding, owner_id), actor_id=owner_id)
    except NotFound:
        return False
    except Exception:
        raise RecognitionError("recognition_artifact_unavailable") from None
    return _verified_original(source, binding, owner_id)


def _verified_original(source, binding, owner_id):
    """Use the same original, including an upload container, for cache reads and writes."""
    original = _original_file(source, binding, owner_id)
    if original is None:
        return False
    if original.kind == "student_original" and binding.link == "submission_revision":
        from backend.db.models import CollectionMember
        task_id, student_id = revision_context(binding.business_id, owner_id)
        if original.owner_id != student_id or original.assignment_id != task_id:
            raise RecognitionError("recognition_source_mismatch")
        with session_scope() as session:
            if session.scalar(select(CollectionMember.original_id).where(
                    CollectionMember.assignment_id == task_id, CollectionMember.student_id == student_id,
                    CollectionMember.original_id == original.id)) is None:
                raise RecognitionError("recognition_source_mismatch")
        if original.availability_status != "available":
            return False
        if original.sha256 == source.input_sha256:
            if original.content_type != source.content_type:
                raise RecognitionError("recognition_source_mismatch")
        else:
            # For an archive, verify the member against the single saved container.
            from backend.tools.file_processing import ARCHIVE_EXTENSIONS, extract_raw_files_from_archive
            from backend.storage import get_storage
            if not original.original_name.lower().endswith(ARCHIVE_EXTENSIONS):
                raise RecognitionError("recognition_source_mismatch")
            with get_storage().open(original.storage_key) as stream:
                data = stream.read(original.size_bytes + 1)
            if hashlib.sha256(data).hexdigest() != original.sha256 or not any(
                    not part.pre_error_code and part.filename == source.original_name
                    and part.content_type == source.content_type and part.content and
                    hashlib.sha256(part.content).hexdigest() == source.input_sha256
                    for part in extract_raw_files_from_archive(data, original.original_name,
                        content_type=original.content_type, owner_id=student_id)):
                raise RecognitionError("recognition_source_mismatch")
        return original.availability_status == "available"
    if (not _matches_binding(original, binding)
            or original.sha256 != source.input_sha256 or original.content_type != source.content_type):
        raise RecognitionError("recognition_source_mismatch") from None
    return original.availability_status == "available"


def _find_success(storage, source, identity, binding, owner_id, payload_kind):
    source, identity, binding = _context(source, identity, binding, owner_id)
    layers = {"native_index": "native", "native_detail": "native", "visual_read": "visual",
              "locator": "visual", "repair": "patch", "assembly": "final", "assembly_v2": "final"}
    if type(payload_kind) is not str or payload_kind not in layers or identity.layer != layers[payload_kind]:
        raise RecognitionError("recognition_artifact_invalid") from None
    try:
        if not _active_source(source, identity, binding, owner_id):
            return RecognitionCacheLookup("source_unavailable")
        finder = (file_repository.find_latest_assignment_file if binding.link == "assignment"
                  else file_repository.find_latest_linked_file)
        links = {f"{binding.link}_id": binding.business_id}
        row = finder(
            owner_id=owner_id, **links, kind=ARTIFACT_KIND,
            original_name_prefix=_source_prefix(source, identity),
        )
        legacy = row is None
        if legacy:
            row = finder(
                owner_id=owner_id, **links, kind=ARTIFACT_KIND,
                original_name_prefix=f"ocr-{identity.layer}-{identity.key}-",
            )
    except RecognitionError as exc:
        if exc.code != "recognition_artifact_unavailable":
            raise
        return RecognitionCacheLookup("unavailable")
    except Exception:
        return RecognitionCacheLookup("unavailable")
    if row is None:
        return RecognitionCacheLookup("miss")
    try:
        envelope = _load(storage, row.id, source, identity, binding, owner_id, legacy_source_miss=legacy)
        if envelope.payload_kind != payload_kind:
            return RecognitionCacheLookup("corrupt", row.id)
        if not envelope.cacheable_success:
            return RecognitionCacheLookup("not_success", row.id)
        # Recheck after object I/O; no cache hit authorizes later provider work.
        if not _active_source(source, identity, binding, owner_id):
            return RecognitionCacheLookup("source_unavailable")
        return RecognitionCacheLookup("hit", row.id, envelope)
    except _LegacyOtherOriginal:
        return RecognitionCacheLookup("miss")
    except RecognitionError as exc:
        if exc.code == "recognition_artifact_unavailable":
            return RecognitionCacheLookup("unavailable", row.id)
        if exc.code in {"recognition_artifact_invalid", "recognition_artifact_limit"}:
            return RecognitionCacheLookup("corrupt", row.id)
        raise


def _save(storage, envelope, binding, owner_id, fence):
    try:
        envelope = RecognitionArtifactV1.model_validate(envelope.model_dump(warnings=False))
    except (ValidationError, ValueError, AttributeError, TypeError):
        raise RecognitionError("recognition_artifact_invalid") from None
    source, _, binding = _context(envelope.source, envelope.identity, binding, owner_id)
    try:
        if fence is not None:
            fence = RecognitionArtifactFenceV1.model_validate(fence.model_dump(warnings=False))
    except (ValidationError, ValueError, AttributeError, TypeError):
        raise RecognitionError("recognition_artifact_invalid") from None
    # Verify the persisted original before writing any derived object.
    try:
        available = _verified_original(source, binding, owner_id)
    except RecognitionError as exc:
        if exc.code != "recognition_source_mismatch":
            raise
        raise RecognitionError("recognition_artifact_invalid") from None
    if not available:
        raise RecognitionError("recognition_artifact_invalid") from None
    content = encode_artifact(envelope)
    try:
        return file_repository.save_file(
            storage=storage, owner_id=owner_id, kind=ARTIFACT_KIND, original_name=artifact_name(envelope),
            content=content, content_type=ARTIFACT_CONTENT_TYPE, **binding.repository_links,
            fence_operation_id=fence.operation_id if fence else None,
            fence_operation_attempt=fence.attempt if fence else None,
            fence_lease_token=fence.lease_token if fence else None,
        )
    except DomainError:
        # Preserve transaction fences; an uncertain persistence result is not permission to resubmit.
        raise
    except Exception:
        raise RecognitionError("recognition_artifact_unavailable") from None


def _read_bound_artifact(storage, file_id, binding, owner_id):
    if not isinstance(file_id, str) or not file_id or len(file_id) > 240:
        raise RecognitionError("recognition_artifact_invalid") from None
    artifact = _get_file(file_id, owner_id)
    if (artifact is None or artifact.owner_id != owner_id or not _matches_binding(artifact, binding)
            or artifact.kind != ARTIFACT_KIND or artifact.content_type != ARTIFACT_CONTENT_TYPE
            or artifact.availability_status != "available" or artifact.storage_backend != getattr(storage, "name", "unknown")
            or not 0 < artifact.size_bytes <= MAX_COMPRESSED_BYTES):
        raise RecognitionError("recognition_artifact_invalid") from None
    try:
        with storage.open(artifact.storage_key) as stream:
            content = stream.read(MAX_COMPRESSED_BYTES + 1)
    except (StorageObjectNotFound, FileNotFoundError):
        raise RecognitionError("recognition_artifact_invalid") from None
    except Exception:
        raise RecognitionError("recognition_artifact_unavailable") from None
    if (len(content) != artifact.size_bytes or len(content) > MAX_COMPRESSED_BYTES
            or hashlib.sha256(content).hexdigest() != artifact.sha256):
        raise RecognitionError("recognition_artifact_invalid") from None
    envelope = decode_artifact(content)
    if artifact.original_name not in {artifact_name(envelope), _legacy_artifact_name(envelope)}:
        raise RecognitionError("recognition_artifact_invalid") from None
    return artifact, envelope


def load_prior_assignment_assembly(storage, file_id, *, source, identity_key):
    """Return the verified receipt for this exact original within its live assignment."""
    binding = RecognitionArtifactBindingV1(link="assignment", business_id=source.business_id)
    _, envelope = _read_bound_artifact(storage, file_id, binding, source.owner_id)
    if (source.scope in {"assignment_source", "submission_source"} and envelope.payload_kind == "assembly_v2"
            and envelope.source == source and envelope.identity.key == identity_key
            and _active_source(source, envelope.identity, binding, source.owner_id)):
        return envelope.payload
    return None


def _load(storage, file_id, source, identity, binding, owner_id, *, legacy_source_miss=False):
    source, identity, binding = _context(source, identity, binding, owner_id)
    artifact, envelope = _read_bound_artifact(storage, file_id, binding, owner_id)
    if envelope.identity != identity:
        raise RecognitionError("recognition_artifact_invalid") from None
    if envelope.source != source:
        if (legacy_source_miss and artifact.original_name == _legacy_artifact_name(envelope)
                and envelope.source.stored_file_id != source.stored_file_id
                and envelope.source.model_dump(exclude={"stored_file_id", "original_name"})
                == source.model_dump(exclude={"stored_file_id", "original_name"})):
            raise _LegacyOtherOriginal from None
        raise RecognitionError("recognition_artifact_invalid") from None
    return envelope


class RecognitionArtifactStore:
    """Assignment/revision evidence with parent-task write and deletion fences."""

    def __init__(self, storage: StorageBackend, *, progress: ProgressReporter | None = None):
        self.storage, self.progress = storage, progress

    async def active_source(self, *, source: RecognitionSourceRefV1, identity: RecognitionCacheIdentityV1,
                            binding: RecognitionArtifactBindingV1, authorized_owner_id: str) -> bool:
        """A fresh availability check, not a reusable authorization token or job lease."""
        source, identity, binding = _context(source, identity, binding, authorized_owner_id)
        return await run_in_threadpool(_active_source, source, identity, binding, authorized_owner_id)

    async def find_success(self, *, source: RecognitionSourceRefV1, identity: RecognitionCacheIdentityV1,
                           binding: RecognitionArtifactBindingV1, authorized_owner_id: str,
                           payload_kind: PayloadKind) -> RecognitionCacheLookup:
        source, identity, binding = _context(source, identity, binding, authorized_owner_id)
        if self.progress:
            await self.progress.set_current_step("recognition_cache_lookup", message="Checking reusable recognition evidence")
        result = await run_in_threadpool(_find_success, self.storage, source, identity, binding, authorized_owner_id, payload_kind)
        if self.progress:
            await self.progress.increment_stage_metrics(**{f"recognition_cache_{result.status}": 1})
        return result

    async def save(self, envelope: RecognitionArtifactV1, *, binding: RecognitionArtifactBindingV1,
                   authorized_owner_id: str, fence: RecognitionArtifactFenceV1 | None = None) -> StoredFile:
        try:
            envelope = envelope.model_copy(deep=True)
            _, _, binding = _context(envelope.source, envelope.identity, binding, authorized_owner_id)
            fence = None if fence is None else RecognitionArtifactFenceV1.model_validate(fence.model_dump(warnings=False))
        except (ValidationError, ValueError, AttributeError, TypeError):
            raise RecognitionError("recognition_artifact_invalid") from None
        if self.progress:
            await self.progress.set_current_step("recognition_persist", message="Saving recognition evidence")
        result = await run_in_threadpool(_save, self.storage, envelope, binding, authorized_owner_id, fence)
        if self.progress:
            await self.progress.increment_stage_metrics(recognition_artifacts_saved=1, recognition_artifact_bytes=result.size_bytes)
        return result

    async def recover_exact(self, envelope, *, binding, authorized_owner_id):
        def find():
            source, identity, scope = _context(envelope.source, envelope.identity, binding, authorized_owner_id)
            if not _active_source(source, identity, scope, authorized_owner_id):
                raise RecognitionError("recognition_artifact_unavailable")
            name = artifact_name(envelope)
            try:
                row = file_repository.find_latest_linked_file(owner_id=authorized_owner_id, kind=ARTIFACT_KIND,
                    original_name_prefix=name, **{f"{scope.link}_id": scope.business_id})
            except SQLAlchemyError:
                raise RecognitionError("recognition_artifact_unavailable") from None
            if row is None:
                return None
            stored = _load(self.storage, row.id, source, identity, scope, authorized_owner_id)
            if stored.payload_sha256 != envelope.payload_sha256 or stored.payload_kind != envelope.payload_kind:
                raise RecognitionError("recognition_artifact_invalid")
            return row
        return await run_in_threadpool(find)

    async def load_checkpoint_read(self, call, *, source, binding, authorized_owner_id):
        """Verify a settled visual receipt when interruption left no final assembly."""
        _, envelope = await run_in_threadpool(_read_bound_artifact, self.storage, call.artifact_id, binding, authorized_owner_id)
        _context(source, envelope.identity, binding, authorized_owner_id)
        if (envelope.payload_kind != "visual_read" or envelope.source != source
                or envelope.identity.key != call.identity_key
                or envelope.payload.requested_output_tokens != call.requested_output_tokens):
            raise RecognitionError("recognition_artifact_invalid")
        return envelope

    async def load(self, file_id: str, *, source: RecognitionSourceRefV1, identity: RecognitionCacheIdentityV1,
                   binding: RecognitionArtifactBindingV1, authorized_owner_id: str) -> RecognitionArtifactV1:
        source, identity, binding = _context(source, identity, binding, authorized_owner_id)
        if self.progress:
            await self.progress.set_current_step("recognition_restore", message="Checking stored recognition evidence")
        result = await run_in_threadpool(_load, self.storage, file_id, source, identity, binding, authorized_owner_id)
        if self.progress:
            await self.progress.increment_stage_metrics(recognition_artifacts_loaded=1)
        return result
