"""Lease-fenced teacher ZIP receipts and atomic transfer to independent originals."""
from __future__ import annotations

import time

from sqlalchemy import select

from backend.db import source_storage_repository as storage, workflow_repository as workflows
from backend.db.models import StoredFileRecord
from backend.db.session import session_scope
from backend.db.source_outcome_repository import WorkflowSourceItemRecord, _lock_source_write_operation
from backend.domain.errors import InvalidTransition, LeaseLost, VersionConflict


def unavailable():
    return InvalidTransition("Reselect the original class files.", code="submission_retry_source_unavailable")


def validate_container(container, manifest, owner_id, assignment_id):
    from backend.tools.file_processing import CLASS_ZIP_MAX_EXPANDED_BYTES, SUBMISSION_ARCHIVE_MAX_FILES
    if (not container or not isinstance(manifest, dict) or manifest.get("version") != 1 or container.kind != "submission_container"
            or container.owner_id != owner_id or container.source_quota_owner_id != owner_id
            or container.assignment_id != assignment_id or container.sha256 != manifest.get("sha256")
            or container.id != manifest.get("id")
            or container.storage_key != f"assignments/{assignment_id}/class-zips/{container.id}/input.zip"
            or not isinstance(manifest.get("members"), dict) or not isinstance(manifest.get("sizes"), list)
            or len(manifest["sizes"]) > SUBMISSION_ARCHIVE_MAX_FILES
            or any(type(size) is not int or size < 0 for size in manifest["sizes"])
            or sum(manifest["sizes"]) > CLASS_ZIP_MAX_EXPANDED_BYTES
            or not set(manifest["members"]).issubset(map(str, range(len(manifest["sizes"]))))
            or any(not isinstance(entry, dict) or not {"name", "id", "type", "sha256", "key", "error", "phase"} <= entry.keys()
                   for entry in manifest["members"].values())):
        raise unavailable()
    if manifest.get("complete"):
        if not manifest["sizes"] or container.source_quota_bytes or len(manifest["members"]) != len(manifest["sizes"]):
            raise unavailable()
    elif (container.availability_status != "available"
          or container.source_quota_bytes != sum(manifest["sizes"])):
        raise unavailable()


def supersede_in_session(session, task_id, owner_id, identity, replacement_ids):
    """Fence a running producer before adopting the new ZIP and its quota."""
    row = session.get(workflows.WorkflowOperationRecord, identity[0], with_for_update=True)
    if (not row or row.owner_id != owner_id or row.assignment_id != task_id or row.attempt != identity[1]
            or row.operation_type != "submission_recognition" or row.status not in {"pending", "running"}):
        raise VersionConflict("The previous recognition changed.", code="stale_revision")
    manifest = row.payload.get("class_zip", {})
    # A worker may have published another original while PUT was in progress.
    # Never adopt a replacement with a stale deletion manifest.
    ids = {entry["id"] for entry in manifest.get("members", {}).values()}
    if not manifest.get("complete"):
        ids.update(manifest.get("pointers", []))
    if ids.difference(replacement_ids):
        raise VersionConflict("The previous sources changed.", code="stale_revision")
    row.status, row.error_code = "error", "superseded"
    row.completed_at = row.updated_at = time.time()
    row.lease_owner = row.lease_token = row.lease_expires_at = row.lease_heartbeat_at = None
    session.flush()


def save_scopes(scopes, **fence):
    """Freeze attachment routing before a partial upload loses its raw text."""
    with session_scope() as session:
        op = _lock_source_write_operation(session, **fence)
        op.payload = workflows._validate_json_object(
            {**op.payload, "class_zip": {**op.payload["class_zip"], "scopes": scopes}},
            field="payload", max_bytes=workflows.MAX_OPERATION_PAYLOAD_BYTES)


# These are immutable for this exact archive and decoder contract. An
# interrupted write, transient reader failure or memory pressure must retry.
REJECTED_MEMBERS = frozenset({
    "submission_archive_member_unsafe_path", "submission_archive_member_too_large",
    "submission_archive_member_unreadable",
})


def record_zip_entry(producer, file, index, name, error, phase, verified_token):
    """Called in the same transaction as publishing the read-back verified object."""
    manifest = producer.payload["class_zip"]
    if (manifest.get("version") != 1 or manifest.get("complete")
            or file.assignment_id != producer.assignment_id or file.owner_id != producer.owner_id
            or not 0 <= index < len(manifest["sizes"]) or str(index) in manifest["members"]):
        raise unavailable()
    if file.kind == "submission_archive_member_reference":
        if error not in REJECTED_MEMBERS:
            return
        # A rejection is reusable evidence, never a verified original. It
        # cannot contribute to the completeness test or retire the container.
        field = "rejections"
        entry = dict(id=file.id, name=name, error=error)
    else:
        if (file.kind != "submission_archive_member" or file.size_bytes != manifest["sizes"][index]
                or file.original_name != name):
            raise unavailable()
        field = "members"
        entry = dict(id=file.id, name=name, sha256=file.sha256, type=file.content_type,
                     key=file.storage_key, error=error, phase=phase, token=verified_token)
    updated = {**manifest, field: {**manifest.get(field, {}), str(index): entry}}
    producer.payload = workflows._validate_json_object(
        {**producer.payload, "class_zip": updated}, field="payload", max_bytes=workflows.MAX_OPERATION_PAYLOAD_BYTES)


def validate_member(file, container, manifest, index):
    entry = manifest["members"][str(index)]
    if (not file or file.id != entry["id"] or file.kind != "submission_archive_member"
            or file.owner_id != container.owner_id or file.source_quota_owner_id != container.owner_id
            or file.assignment_id != container.assignment_id or file.storage_backend != container.storage_backend
            or file.original_name != entry["name"] or file.content_type != entry["type"]
            or file.sha256 != entry["sha256"] or file.storage_key != entry["key"]
            or not file.storage_key.startswith(f"assignments/{container.assignment_id}/class-zips/{container.id}/{index}/{file.id}/")
            or file.size_bytes != manifest["sizes"][index]
            or file.source_quota_bytes != (file.size_bytes if manifest.get("complete") else 0)):
        raise unavailable()


def handoff(*, owner_id, assignment_id, operation_id, expected_attempt, expected_lease_token, scopes):
    """Only the current worker can retire its dedicated temporary object.

    Individual PUTs have already passed a full size and SHA-256 read-back. The
    manifest and quota change commit with the durable, exact-key delete intent.
    A retry can never enter the intermediate state between these changes.
    """
    with session_scope() as session:
        op = _lock_source_write_operation(session, operation_id=operation_id, owner_id=owner_id,
            assignment_id=assignment_id, expected_attempt=expected_attempt, expected_lease_token=expected_lease_token)
        manifest = op.payload["class_zip"]
        if manifest.get("complete"):
            return
        storage._lock_source_epoch(session, assignment_id=assignment_id, owner_id=owner_id)
        workflow = session.get(workflows.AssignmentWorkflowRecord, assignment_id)
        if (op.operation_type != "submission_recognition" or not workflow
                or workflow.active_job_id != op.id or workflow.parse_job_id != op.id
                or workflow.workflow_revision != op.payload["base_workflow_revision"] + 1):
            raise LeaseLost("The class upload was superseded.")
        handoff_in_session(session, op, scopes)


def handoff_in_session(session, op, scopes):
    """Caller has fenced the producer, workflow revision and quota owner."""
    owner_id, assignment_id, expected_attempt = op.owner_id, op.assignment_id, op.attempt
    manifest = op.payload["class_zip"]
    if manifest.get("complete"):
        return
    container = session.get(StoredFileRecord, op.payload["input_file_id"], with_for_update=True)
    validate_container(container, manifest, owner_id, assignment_id)
    count = len(manifest["sizes"])
    if not count or len(manifest["members"]) != count or container.replacement_claim_group_id:
        return
    pairs = session.execute(select(WorkflowSourceItemRecord, StoredFileRecord)
        .join(StoredFileRecord, StoredFileRecord.id == WorkflowSourceItemRecord.stored_file_id)
        .where(WorkflowSourceItemRecord.operation_id == op.id, WorkflowSourceItemRecord.owner_id == owner_id,
               WorkflowSourceItemRecord.assignment_id == assignment_id,
               WorkflowSourceItemRecord.attempt == expected_attempt)
        .order_by(WorkflowSourceItemRecord.order_index).with_for_update()).all()
    if len(pairs) != count or len({file.id for _, file in pairs}) != count:
        return
    for index, (source, file) in enumerate(pairs):
        if (source.order_index != index or file.availability_status != "available"
                or file.kind != "submission_archive_member" or file.replacement_claim_group_id):
            return
        validate_member(file, container, manifest, index)
    # A terminal ancestor of this retry cannot resume. A separate live
    # operation or a source bound to the container still needs its bytes.
    if session.scalar(select(WorkflowSourceItemRecord.id).where(
            WorkflowSourceItemRecord.stored_file_id == container.id).limit(1)):
        return
    others = session.scalars(select(workflows.WorkflowOperationRecord).where(
        workflows.WorkflowOperationRecord.assignment_id == assignment_id,
        workflows.WorkflowOperationRecord.id != op.id,
        workflows.WorkflowOperationRecord.status.in_(("preparing", "pending", "running", "ready"))))
    if any(container.id in (row.artifact_refs or []) or (row.payload or {}).get("input_file_id") == container.id
           for row in others):
        return
    pointers = tuple(session.scalars(select(StoredFileRecord.id).where(
        StoredFileRecord.owner_id == owner_id, StoredFileRecord.assignment_id == assignment_id,
        StoredFileRecord.kind == "submission_archive_member_reference",
        StoredFileRecord.id.in_(manifest.get("pointers", [])))))
    for _, file in pairs:
        file.source_quota_bytes = file.size_bytes
    container.source_quota_bytes = 0
    op.payload = workflows._validate_json_object(
        {**op.payload, "class_zip": {**manifest, "complete": True, "scopes": scopes}},
        field="payload", max_bytes=workflows.MAX_OPERATION_PAYLOAD_BYTES)
    session.flush()
    storage.enqueue_replaced_source_cleanup_in_session(
        session, assignment_id=assignment_id, owner_id=owner_id,
        producer_operation_id=f"zip:{container.id}", producer_operation_attempt=1,
        source_file_ids=(container.id, *pointers))


def restore_member(file, index, data, backend, **fence):
    """Repair only the exact verified bytes under their existing lifecycle key."""
    from backend.db.file_repository import _verify_source_object

    with session_scope() as session:
        op = _lock_source_write_operation(session, **fence)
        manifest = op.payload["class_zip"]
        storage._lock_source_workflow_epoch(session, assignment_id=op.assignment_id, owner_id=op.owner_id)
        container = session.get(StoredFileRecord, manifest["id"])
        validate_container(container, manifest, op.owner_id, op.assignment_id)
        current = session.get(StoredFileRecord, file.id, with_for_update=True)
        validate_member(current, container, manifest, index)
        if (current.availability_status != "available" or current.storage_backend != backend.name
                or current.lifecycle_revision != file.lifecycle_revision):
            raise unavailable()
        backend.save(current.storage_key, data)
        _verify_source_object(storage=backend, storage_key=current.storage_key,
                              expected_size=current.size_bytes, expected_sha256=current.sha256)


def check_delete_dependencies(owner_id, assignment_id, file_id, backend):
    """Recheck live references and physical presence before each delete attempt."""
    with session_scope() as session:
        workflow = session.get(workflows.AssignmentWorkflowRecord, assignment_id)
        if not workflow or workflow.owner_id != owner_id:
            raise unavailable()
        current = session.get(workflows.WorkflowOperationRecord, workflow.parse_job_id) if workflow.parse_job_id else None
        if not current or current.owner_id != owner_id or current.assignment_id != assignment_id:
            raise unavailable()
        if session.scalar(select(WorkflowSourceItemRecord.id).where(
                WorkflowSourceItemRecord.stored_file_id == file_id).limit(1)):
            raise unavailable()
        for row in session.scalars(select(workflows.WorkflowOperationRecord).where(
                workflows.WorkflowOperationRecord.assignment_id == assignment_id,
                workflows.WorkflowOperationRecord.status.in_(("preparing", "pending", "running", "ready")))):
            if file_id in (row.artifact_refs or []) or row.payload.get("input_file_id") == file_id:
                bound = row.payload.get("class_zip", {})
                if not bound.get("complete") or bound.get("id") != file_id:
                    raise unavailable()
        if current.payload.get("input_file_id") != file_id:
            return  # Replaced by an independent upload.
        manifest = current.payload.get("class_zip")
        if not manifest or not manifest.get("complete"):
            raise unavailable()
        container = session.get(StoredFileRecord, file_id)
        validate_container(container, manifest, owner_id, assignment_id)
        files = {file.id: file for file in session.scalars(select(StoredFileRecord).where(
            StoredFileRecord.id.in_([item["id"] for item in manifest["members"].values()])))}
        checks = []
        for index in range(len(manifest["sizes"])):
            file = files.get(manifest["members"][str(index)]["id"])
            validate_member(file, container, manifest, index)
            if file.availability_status == "available":
                if file.storage_backend != backend.name:
                    raise unavailable()
                checks.append((file.storage_key, file.size_bytes, file.sha256, manifest["members"][str(index)].get("token")))
            elif file.availability_reason not in {"task_finalized", "replaced", "storage_delete_failed"}:
                raise unavailable()
    try:
        from backend.db.file_repository import _verify_source_object
        for key, size, digest, token in checks:
            if not token or backend.verification_token(key) != token:
                # A repaired object can have a new storage version. Re-read
                # only a changed or unverifiable version, bounded to one file.
                _verify_source_object(storage=backend, storage_key=key, expected_size=size, expected_sha256=digest)
    except Exception as exc:
        # The caller treats StorageObjectNotFound as successful deletion
        # only when that exception comes from deleting the container itself.
        raise unavailable() from exc
