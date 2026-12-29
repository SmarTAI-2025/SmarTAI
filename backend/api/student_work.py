"""Personal access to published work. Only the authenticated student can edit."""
import hashlib
import time
import uuid

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from backend.api.tasks import _domain, source_response
from backend.auth import require_student
from backend.db import file_repository, source_storage_repository as quota, workflow_repository as workflows
from backend.db.models import (AssignmentRecord, CollectionMember, StoredFileRecord, TaskCollection, UserRecord)
from backend.db.session import session_scope
from backend.domain.errors import Forbidden, InvalidTransition, NotFound, SourceStorageQuotaExceeded, ValidationError, VersionConflict
from backend.llm.registry import get_scoped_expert_registry
from backend.services import collection_view, source_files, submission_uploads, task_facade
from backend.services.stage_provider_routing import resolve_stage_provider_route, stage_provider_configuration_fingerprint
from backend.services.upload_contract import UploadContractError, validate_submission_upload
from backend.storage import get_storage
from backend.tools.file_processing import inspect_upload_content

router = APIRouter(prefix="/tasks/student-work", tags=["student-work"])


class Code(BaseModel):
    code: str = Field(max_length=32)


class Version(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)


class Answer(Version):
    content: str = Field(max_length=200_000)


def _require_identity(session, current):
    # The quota lock serializes this check with a concurrent account closure.
    user = session.get(UserRecord, current.id)
    if not user or not user.is_active:
        raise NotFound("student_work")
    if not user.real_name:
        raise InvalidTransition(code="real_name_required")


def _lookup(code, current, join=False):
    with session_scope() as session:
        if join:
            quota._lock_quota_owner(session, current.id)
        collection = session.scalar(select(TaskCollection).where(
            TaskCollection.code == code.strip().upper()))
        if not collection or not current.email:
            raise NotFound("task")
        info = collection_view.metadata(session, collection)
        if join:
            _require_identity(session, current)
            key = (collection.assignment_id, current.email.lower())
            member = session.get(CollectionMember, key, with_for_update=True)
            if not member:
                member = CollectionMember(assignment_id=key[0], email=key[1])
                session.add(member)
            if member.joined_at and member.student_id != current.id:
                raise NotFound("task")
            member.student_id = current.id
            member.joined_at = member.joined_at or time.time()
        return info


@router.post("/lookup")
def lookup(request: Code, current=Depends(require_student)):
    return _domain(lambda: _lookup(request.code, current))


@router.post("/join")
def join(request: Code, current=Depends(require_student)):
    return _domain(lambda: _lookup(request.code, current, True))


@router.get("/mine")
def mine(current=Depends(require_student)):
    with session_scope() as session:
        return [dict(id=row.id, name=row.name) for row in session.scalars(
            select(AssignmentRecord).join(CollectionMember, CollectionMember.assignment_id == AssignmentRecord.id)
            .where(CollectionMember.student_id == current.id, CollectionMember.joined_at.is_not(None),
                AssignmentRecord.deletion_requested_at.is_(None), AssignmentRecord.status == "published")
            .order_by(CollectionMember.joined_at.desc()))]


def _access(session, task_id, current, lock=False):
    task = session.get(AssignmentRecord, task_id, with_for_update=lock)
    member = session.get(CollectionMember, (task_id, current.email.lower()), with_for_update=lock)
    if (not task or task.deletion_requested_at or task.status != "published" or not member
            or member.student_id != current.id or not member.joined_at
            or not session.get(UserRecord, task.teacher_id).is_active):
        raise NotFound("task")
    return task.teacher_id, member


def _owner(task_id, current):
    with session_scope() as session:
        return _access(session, task_id, current)[0]


@router.get("/{task_id}")
async def work(task_id: str, current=Depends(require_student)):
    claims = {}
    data = await run_in_threadpool(_domain, lambda: collection_view.workspace(
        task_id, _owner(task_id, current), current.id, _live_claims=claims))
    for run_id, claim in claims.items():
        await task_facade.merge_live_grading_counts(data["progress"], run_id, claim)
    return data


@router.get("/{task_id}/result/{result_id}/programming-cases")
def review_cases(task_id: str, result_id: str, current=Depends(require_student)):
    return _domain(lambda: collection_view.review_cases(task_id, _owner(task_id, current), result_id,
                                                       student_id=current.id))


def _review_citation(task_id, result_id, chunk_id, current, download=False):
    from backend.api.knowledge import read_citation, _download_original
    owner = _owner(task_id, current)
    result = collection_view.review_result(task_id, owner, result_id, student_id=current.id)
    for expert in result.ai_expert_results or ():
        for ref in expert.get("knowledge_citations") or ():
            if ref.get("chunk_id") != chunk_id or not ref.get("document_id"):
                continue
            doc_id = ref["document_id"]
            live = read_citation(doc_id, chunk_id, owner)
            if not all(ref.get(k) and ref[k] == live[k] for k in ("content_version", "source_sha256")):
                raise NotFound("knowledge_citation")
            if download:
                return _download_original(doc_id, owner, chunk_id=chunk_id, expected_sha256=ref["source_sha256"])
            return {key: live[key] for key in ("content", "content_version", "source_sha256")}
    raise NotFound("knowledge_citation")


@router.get("/{task_id}/result/{result_id}/citations/{chunk_id}")
def review_citation(task_id: str, result_id: str, chunk_id: str, current=Depends(require_student)):
    return _domain(lambda: _review_citation(task_id, result_id, chunk_id, current))


@router.get("/{task_id}/result/{result_id}/citations/{chunk_id}/download")
def review_document(task_id: str, result_id: str, chunk_id: str, current=Depends(require_student)):
    return _domain(lambda: _review_citation(task_id, result_id, chunk_id, current, download=True))


@router.get("/{task_id}/files")
def files(task_id: str, current=Depends(require_student)):
    return _domain(lambda: collection_view.materials(task_id, _owner(task_id, current), current.id))


@router.get("/{task_id}/files/{file_id}")
def original(task_id: str, file_id: str, current=Depends(require_student), as_text: bool = False):
    return _domain(lambda: source_response(source_files.read_source_file_content(task_id=task_id,
        owner_id=_owner(task_id, current), student_id=current.id, storage=get_storage(), file_id=file_id, as_text=as_text)))


def _store(session, task_id, sid, body, digest, name, content_type, key, storage):
    previous = session.scalar(select(StoredFileRecord).where(
        StoredFileRecord.assignment_id == task_id, StoredFileRecord.owner_id == sid,
        StoredFileRecord.kind == "student_original", StoredFileRecord.sha256 == digest,
        StoredFileRecord.availability_status == "available"))
    if previous:
        return previous
    usage = quota._usage_in_session(session, sid)
    if usage.used_bytes + len(body) > usage.limit_bytes:
        raise SourceStorageQuotaExceeded(details=usage.as_dict())
    row = StoredFileRecord(id=uuid.uuid4().hex, kind="student_original", assignment_id=task_id,
        owner_id=sid, original_name=name, storage_backend=storage.name, storage_key=key, size_bytes=len(body),
        content_type=content_type, sha256=digest, source_quota_owner_id=sid, source_quota_bytes=len(body))
    session.add(row)
    session.flush()
    storage.save(key, body)
    file_repository._verify_source_object(storage=storage, storage_key=key, expected_size=len(body),
        expected_sha256=digest)
    return row


def _recognition_fingerprint(current, provider_id, registry):
    route = resolve_stage_provider_route(owner_id=current.id, registry=registry, requested_route_id=provider_id)
    if not route.provider:
        raise ValidationError(code="recognition_provider_not_enabled")
    return stage_provider_configuration_fingerprint(owner_id=current.id, registry=registry, route=route)


def _enqueue(session, owner, member, provider_id, fingerprint):
    member.revision += 1
    member.recognition_id = uuid.uuid4().hex
    session.add(workflows.WorkflowOperationRecord(id=member.recognition_id, assignment_id=member.assignment_id,
        owner_id=owner, operation_type="student_recognition", input_hash=member.recognition_id,
        payload=dict(student_id=member.student_id, file_id=member.original_id, provider=provider_id, fingerprint=fingerprint)))
    return {"revision": member.revision}


@router.post("/{task_id}/retry-recognition", status_code=202)
def retry_recognition(task_id: str, revision: int = Form(ge=0), acknowledge_cost: bool = Form(),
                      provider_id: str = Form(min_length=1, max_length=240), current=Depends(require_student),
                      registry=Depends(get_scoped_expert_registry)):
    def retry():
        if not acknowledge_cost:
            raise InvalidTransition(code="retry_cost_confirmation_required")
        fingerprint = _recognition_fingerprint(current, provider_id, registry)
        with session_scope() as session:
            quota._lock_quota_owner(session, current.id)
            owner, member = _access(session, task_id, current, lock=True)
            collection = session.get(TaskCollection, task_id)
            if member.revision != revision:
                raise VersionConflict(code="stale_revision")
            if (not collection_view.locked(collection, member) or collection_view.locked(collection, member, editing=True)
                    or not collection_view.failed_original(session, member)):
                raise InvalidTransition(code="submission_locked")
            # Consume this authorization once. Neither the file nor the submission time changes.
            member.review_until = None
            return _enqueue(session, owner, member, provider_id, fingerprint)
    return _domain(retry)


def _upload(task_id, current, file, revision, provider_id, registry):
    name = source_files.safe_display_name(file.filename or "")
    limit = submission_uploads.individual_upload_limit(name, current.id)
    body = file.file.read(limit + 1)
    if not body or len(body) > limit:
        raise ValidationError(code="submission_upload_limit_exceeded")
    try:
        validate_submission_upload(name, body, owner_id=current.id)
        media = inspect_upload_content(body, name, file.content_type).content_type
    except (UploadContractError, ValueError) as exc:
        raise ValidationError(code=getattr(exc, "code", "invalid_upload")) from None
    fingerprint = _recognition_fingerprint(current, provider_id, registry)
    digest = hashlib.sha256(body).hexdigest()
    key = "assignments/" + task_id + "/student-originals/" + uuid.uuid4().hex
    storage = get_storage()
    try:
        with session_scope() as session:
            quota._lock_quota_owner(session, current.id)
            owner, member = _access(session, task_id, current, lock=True)
            _require_identity(session, current)
            collection = session.get(TaskCollection, task_id)
            if collection_view.locked(collection, member):
                raise InvalidTransition(code="submission_locked")
            if member.revision != revision:
                raise VersionConflict(code="stale_revision")
            if member.recognition_id:
                previous = session.get(workflows.WorkflowOperationRecord, member.recognition_id)
                if previous.status not in workflows.STUDENT_RECOGNITION_TERMINAL:
                    raise InvalidTransition(code="workflow_busy")
            original = _store(session, task_id, current.id, body, digest, name, media, key, storage)
            if collection_view.locked(collection, member):
                raise InvalidTransition(code="submission_locked")
            member.uploaded_at = member.submitted_at = time.time()
            member.original_id = original.id
            return _enqueue(session, owner, member, provider_id, fingerprint)
    except Exception:
        if storage.exists(key):
            storage.delete(key)
        raise


@router.post("/{task_id}/upload", status_code=202)
def upload(task_id: str, file: UploadFile = File(), revision: int = Form(ge=0),
           provider_id: str = Form(min_length=1, max_length=240), current=Depends(require_student),
           registry=Depends(get_scoped_expert_registry)):
    return _domain(lambda: _upload(task_id, current, file, revision, provider_id, registry))


def _read_job(operation):
    payload = operation.payload
    sid = payload["student_id"]
    with session_scope() as session:
        member = session.scalar(select(CollectionMember).where(CollectionMember.assignment_id == operation.assignment_id,
            CollectionMember.student_id == sid, CollectionMember.recognition_id == operation.operation_id))
        user = session.get(UserRecord, sid)
        if not member or member.original_id != payload["file_id"] or not user or not user.is_active:
            raise NotFound("student_work")
    registry = task_facade._registry_for_owner(sid)
    route = resolve_stage_provider_route(owner_id=sid, registry=registry, requested_route_id=payload["provider"])
    if stage_provider_configuration_fingerprint(owner_id=sid, registry=registry, route=route) != payload["fingerprint"]:
        raise InvalidTransition(code="recognition_plan_changed")
    stored = file_repository.get_file(file_id=payload["file_id"], owner_id=sid)
    if not stored or stored.assignment_id != operation.assignment_id or stored.availability_status != "available":
        raise NotFound("file")
    with get_storage().open(stored.storage_key) as stream:
        data = stream.read(stored.size_bytes + 1)
    if hashlib.sha256(data).hexdigest() != stored.sha256:
        raise ValidationError(code="recognition_artifact_invalid")
    return stored, registry, route, data


async def run_student_recognition(operation):
    stored, registry, route, data = await run_in_threadpool(_read_job, operation)
    await submission_uploads.recognize_submission_upload(assignment_id=operation.assignment_id,
        student_id=stored.owner_id, actor_id=stored.owner_id, source="online", filename=stored.original_name,
        content=data, content_type=stored.content_type, provider=route.provider, registry=registry,
        lease=operation, original=stored, recognition_route=route)


@router.put("/{task_id}/answers/{q_id}")
def answer(task_id: str, q_id: str, request: Answer, current=Depends(require_student)):
    patch = dict(content=request.content, review_status="confirmed")
    if not request.content.strip():
        patch["flag"] = ["manual_blank_confirmed"]
    return _domain(lambda: task_facade.update_student_answer(task_id=task_id, owner_id=_owner(task_id, current),
        display_student_id=current.id, q_id=q_id, patch=patch, expected_revision=request.revision,
        collection_student=current.id))


@router.post("/{task_id}/confirm")
def confirm(task_id: str, request: Version, current=Depends(require_student)):
    """Confirm only the reviewed version. No model call, grading job or new submission time."""
    def submit():
        owner = _owner(task_id, current)
        readiness = task_facade.grading_readiness(task_id=task_id, owner_id=owner, collection_student=current.id)
        if issues := readiness["blocking_issues"]:
            raise InvalidTransition(code=issues[0])
        with session_scope() as session:
            _, member = _access(session, task_id, current, lock=True)
            if session.get(TaskCollection, task_id).allow_student_grading:
                raise InvalidTransition(code="individual_grading_enabled")
            if member.revision != request.revision:
                raise VersionConflict(code="stale_revision")
            if member.run_id or not member.recognition_id or session.get(
                    workflows.WorkflowOperationRecord, member.recognition_id).status != "completed":
                raise InvalidTransition(code="submission_not_ready")
            member.confirmed_revision = request.revision
            return {"status": "confirmed"}
    return _domain(submit)


def start(task_id, owner, sid, revision, *, retry_failed=False):
    workflow = workflows.get_live_workflow(task_id, owner_id=owner)
    intent = "retry" if retry_failed else "personal"
    return task_facade.start_task_grading(task_id=task_id, owner_id=owner,
        expected_workflow_revision=workflow.workflow_revision, request_id=f"{intent}-{sid}-{revision}",
        retry_scope="failed_only" if retry_failed else "full_batch",
        collection_student=sid, member_revision=revision)


@router.post("/{task_id}/grade")
def grade(task_id: str, request: Version, current=Depends(require_student)):
    def begin():
        with session_scope() as session:
            owner, _ = _access(session, task_id, current)
            # The teacher locks this choice at publication. Check it before any grading work.
            if not session.scalar(select(TaskCollection.allow_student_grading).where(
                    TaskCollection.assignment_id == task_id)):
                raise Forbidden(code="teacher_grading_required")
        start(task_id, owner, current.id, request.revision)
        return {"status": "queued"}
    return _domain(begin)
