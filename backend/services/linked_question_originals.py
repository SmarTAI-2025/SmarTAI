"""References to the prepared originals only. A shared object is charged once."""
import time

from sqlalchemy import delete, select, update

from backend.db import course_library_repository, file_repository
from backend.db.models import AssignmentRecord, StoredFileRecord
from backend.db.session import session_scope
from backend.db.source_outcome_repository import WorkflowSourceItemRecord
from backend.db.workflow_repository import AssignmentWorkflowRecord as Workflow, QuestionOriginalLink as Link, WorkflowOperationRecord
from backend.domain.errors import VersionConflict

_ROLES = {"problem", "reference_answer", "rubric", "programming_tests"}


def _source_refs(session, source):
    operation = session.get(WorkflowOperationRecord, source.extract_job_id) if source.extract_job_id else None
    refs = []
    if operation and operation.assignment_id == source.assignment_id and operation.owner_id == source.owner_id:
        if operation.operation_type == "question_preparation":
            refs = operation.payload.get("source_refs") or (operation.checkpoint or {}).get("source_refs") or []
        elif operation.operation_type == "problem_extraction":
            refs = [{"role": "problem", "source_id": operation.payload.get("source_id"),
                     "source_operation_id": operation.id, "source_attempt": operation.attempt}]
    return [ref for ref in refs if isinstance(ref, dict) and ref.get("role") in _ROLES]


def _inline_link(session, source, ref):
    from backend.services.source_files import _inline_original
    if ref.get("source_kind") != "inline_text" or not ref.get("source_operation_id"):
        return None
    op = session.get(WorkflowOperationRecord, ref["source_operation_id"])
    if (op and op.assignment_id == source.assignment_id and op.owner_id == source.owner_id
            and ref.get("source_attempt", op.attempt) == op.attempt):
        inline = _inline_original(op, ref["role"])
        if inline:
            return dict(source_id=op.id, display_name=inline.descriptor["display_name"], unavailable_reason=None)


def _links(session, task_id, *, preview=False):
    rows = list(session.scalars(select(Link).where(Link.assignment_id == task_id).order_by(Link.position)))
    # Before inline previews, linking marked text as not_persisted. Recover only from
    # the same group's selected input at the same position, never from generated text.
    missing = [row for row in rows if row.role in {"problem", "rubric"} and not row.source_id
               and not row.file_id and row.unavailable_reason == "not_persisted"]
    if not missing:
        return rows
    member = session.get(Workflow, task_id)
    if not member or not member.question_group_id:
        return rows
    group = (Workflow.question_group_id == member.question_group_id, Workflow.owner_id == member.owner_id)
    sources = session.scalars(select(Workflow).where(*group, Workflow.extract_job_id.is_not(None)).limit(2)).all()
    if len(sources) != 1:
        return rows
    refs = _source_refs(session, sources[0])
    for row in missing:
        if not 0 <= row.position < len(refs) or refs[row.position]["role"] != row.role:
            continue
        values = _inline_link(session, sources[0], refs[row.position])
        if not values:
            continue
        if preview:
            rows[rows.index(row)] = Link(assignment_id=task_id, position=row.position, role=row.role, **values)
        else:
            session.execute(update(Link).where(Link.assignment_id.in_(select(Workflow.assignment_id).where(*group)),
                Link.position == row.position, Link.role == row.role, Link.unavailable_reason == "not_persisted",
                Link.file_id.is_(None), Link.source_id.is_(None)).values(**values))
    return rows


def _capture(session, source):
    for ref in _source_refs(session, source):
        if inline := _inline_link(session, source, ref):
            yield dict(role=ref["role"], **inline)
            continue
        item = session.get(WorkflowSourceItemRecord, ref["source_id"]) if ref.get("source_id") else None
        file = None
        if (item and item.assignment_id == source.assignment_id and item.owner_id == source.owner_id
                and item.operation_id == ref.get("source_operation_id") and item.attempt == ref.get("source_attempt")
                and (not ref.get("stored_file_id") or item.stored_file_id == ref["stored_file_id"])):
            file = session.scalar(select(StoredFileRecord).where(StoredFileRecord.id == item.stored_file_id,
                StoredFileRecord.owner_id == source.owner_id, StoredFileRecord.kind == "problem_source",
                StoredFileRecord.assignment_id == source.assignment_id).with_for_update())
        elif ref.get("source_kind") == "library" and ref.get("library_material_id"):
            from backend.db.models import CourseMaterialRecord, KnowledgeDocumentRecord
            file = session.scalar(select(StoredFileRecord).join(KnowledgeDocumentRecord,
                KnowledgeDocumentRecord.id == StoredFileRecord.knowledge_document_id).join(CourseMaterialRecord,
                CourseMaterialRecord.document_id == KnowledgeDocumentRecord.id).where(
                StoredFileRecord.id == ref.get("stored_file_id"), StoredFileRecord.owner_id == source.owner_id,
                CourseMaterialRecord.id == ref["library_material_id"], StoredFileRecord.assignment_id.is_(None)))
        yield dict(role=ref["role"], library_material_id=ref.get("library_material_id") if ref.get("source_kind") == "library" else None, file_id=file.id if file else None, source_id=item.id if item and file else None,
                   display_name=(file.original_name if file else ref.get("display_name") or source.problem_file_name or "source"),
                   unavailable_reason=None if file else "not_persisted")


def attach_originals(session, source, target):
    links = _links(session, source.assignment_id)
    if not links:
        for position, values in enumerate(_capture(session, source)):
            link = Link(assignment_id=source.assignment_id, position=position, **values)
            session.add(link)
            links.append(link)
    # A replacement preflight can hold quota credit on a last-reader object.
    # Serialize registration with both new claims and final releases.
    file_ids = {link.file_id for link in links if link.file_id}
    for stored in session.scalars(select(StoredFileRecord).where(StoredFileRecord.id.in_(file_ids))
                                  .order_by(StoredFileRecord.id).with_for_update()):
        if stored.replacement_claim_group_id and (stored.replacement_claim_expires_at or 0) > time.time():
            raise VersionConflict("The question originals are being replaced.", code="stale_revision")
    for link in links:
        reason = link.unavailable_reason
        if reason == "task_finalized" and link.file_id and session.scalar(select(Link.assignment_id).where(
                Link.file_id == link.file_id, Link.unavailable_reason.is_(None)).limit(1)):
            reason = None
        session.add(Link(assignment_id=target.assignment_id, position=link.position, role=link.role,
            library_material_id=link.library_material_id,
            file_id=link.file_id, source_id=link.source_id, display_name=link.display_name,
            unavailable_reason=reason))


def preview_materials(storage, workflow, owner_id, file_id, allowed_roles):
    from backend.services.source_files import _descriptor_for_stored, _inline_original, _ResolvedSource, _unavailable_descriptor
    with session_scope() as session:
        task_id = workflow.assignment_id
        rows = _links(session, task_id, preview=True)
        if not rows:
            return None
        materials = []
        for link in rows:
            if allowed_roles is not None and link.role not in allowed_roles:
                continue
            if not link.file_id and link.source_id and not link.unavailable_reason:
                if file_id and file_id != "inline-" + link.source_id:
                    continue
                op = session.scalar(select(WorkflowOperationRecord).join(Workflow,
                    Workflow.assignment_id == WorkflowOperationRecord.assignment_id).where(
                    WorkflowOperationRecord.id == link.source_id, WorkflowOperationRecord.owner_id == owner_id,
                    Workflow.owner_id == owner_id, Workflow.question_group_id == workflow.question_group_id))
                if inline := _inline_original(op, link.role):
                    materials.append((link.role, inline))
                continue
            if file_id and link.file_id != file_id:
                continue
            stored = session.get(StoredFileRecord, link.file_id) if link.file_id else None
            if stored and link.library_material_id:
                material = course_library_repository.get_material(link.library_material_id, owner_id)
                if material is None or material.sha256 != stored.sha256:
                    stored = None
            if stored and stored.owner_id == owner_id:
                dto = file_repository._record_to_dto(stored)
            else:
                dto = None
            if link.unavailable_reason or dto is None:
                resolved = _ResolvedSource(_unavailable_descriptor(display_name=link.display_name,
                    source_id=link.source_id, file_id=link.file_id, reason=link.unavailable_reason or "missing"), dto)
            else:
                resolved = _descriptor_for_stored(storage=storage, task_id=dto.assignment_id or task_id,
                                                  source_id=link.source_id, stored=dto)
            materials.append((link.role, resolved))
        return materials


def linked_file_ids(session, task_id):
    return set(session.scalars(select(Link.file_id).where(Link.assignment_id == task_id,
        Link.file_id.is_not(None), Link.unavailable_reason.is_(None))))


def release_originals(session, task_id, owner_id, *, reason, file_ids=None, keep=()):
    """Transfer responsibility for live originals, leaving their key and quota charge intact."""
    links = _links(session, task_id)
    selected = [link for link in links if not link.unavailable_reason and link.file_id
                and (file_ids is None or link.file_id in file_ids)]
    ids = {link.file_id for link in selected}
    if file_ids is not None:
        ids.update(session.scalars(select(Link.file_id).where(Link.file_id.in_(file_ids), Link.unavailable_reason.is_(None))))
    else:
        ids.update(session.scalars(select(Link.file_id).join(StoredFileRecord, StoredFileRecord.id == Link.file_id).where(
            StoredFileRecord.assignment_id == task_id, Link.unavailable_reason.is_(None))))
    # File lock serializes competing final releases and registration of new references.
    files = list(session.scalars(select(StoredFileRecord).where(StoredFileRecord.id.in_(ids),
        StoredFileRecord.owner_id == owner_id).order_by(StoredFileRecord.id).with_for_update())) if ids else []
    for link in selected:
        link.unavailable_reason = reason
    session.flush()

    def successor(condition):
        return session.scalar(select(Link.assignment_id).join(AssignmentRecord,
            AssignmentRecord.id == Link.assignment_id).where(condition,
            Link.assignment_id != task_id, Link.unavailable_reason.is_(None),
            AssignmentRecord.teacher_id == owner_id, AssignmentRecord.deletion_requested_at.is_(None))
            .order_by(Link.assignment_id).limit(1))

    for file in files:
        if file.assignment_id != task_id or file.availability_status != "available" or file.id in keep:
            continue
        if target := successor(Link.file_id == file.id):
            file.assignment_id = target
    # Keep the sole text record alive when its original task is replaced or deleted.
    # File-only cleanup must not touch inline materials.
    sources = [link.source_id for link in links if link.source_id and not link.file_id and not link.unavailable_reason]
    if file_ids is None and sources:
        for op in session.scalars(select(WorkflowOperationRecord).where(
                WorkflowOperationRecord.id.in_(sources), WorkflowOperationRecord.owner_id == owner_id,
                WorkflowOperationRecord.operation_type == "problem_source").order_by(WorkflowOperationRecord.id)
                .with_for_update()):
            if op.assignment_id == task_id and (target := successor(Link.source_id == op.id)):
                op.assignment_id = target
                # A transferred original cannot be replayed as a preflight for the other task.
                op.input_hash, op.status = op.id, "done"
    if reason == "replaced":
        session.execute(delete(Link).where(Link.assignment_id == task_id))
    session.flush()
    return {file.id for file in files if file.assignment_id == task_id}


def foreign_storage_keys(assignment_id, keys):
    if not keys:
        return set()
    with session_scope() as session:
        return set(session.scalars(select(StoredFileRecord.storage_key).where(
            StoredFileRecord.assignment_id != assignment_id, StoredFileRecord.kind == "problem_source",
            StoredFileRecord.storage_key.in_(keys))))


def preserve_historical_file_rows(session, task_id):
    # An old recognition receipt may still reference an unavailable transferred file.
    for file in session.scalars(select(StoredFileRecord).where(StoredFileRecord.assignment_id == task_id,
            StoredFileRecord.availability_status == "unavailable", StoredFileRecord.kind == "problem_source",
            StoredFileRecord.id.in_(select(WorkflowSourceItemRecord.stored_file_id).where(
                WorkflowSourceItemRecord.assignment_id != task_id)))):
        file.assignment_id = session.scalar(select(WorkflowSourceItemRecord.assignment_id).where(
            WorkflowSourceItemRecord.stored_file_id == file.id, WorkflowSourceItemRecord.assignment_id != task_id).limit(1))
    session.flush()
