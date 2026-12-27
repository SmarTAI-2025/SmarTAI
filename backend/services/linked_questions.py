"""Reuse a completed preparation. Each task keeps its FK-bound question rows."""
from copy import deepcopy
import time
import uuid

from sqlalchemy import exists, select, update

from backend.db import assignment_repository
from backend.db.models import AssignmentRecord, AssignmentQuestionRecord, GradingRunRecord, SubmissionRecord
from backend.db.session import session_scope
from backend.db.workflow_repository import AssignmentWorkflowRecord as Workflow, PreparedQuestionGroup, WorkflowOperationRecord
from backend.domain.errors import InvalidTransition, NotFound, VersionConflict

_FIELDS = ("order_index", "number", "type", "stem", "criterion", "max_score", "reference_answer", "test_cases", "source")


def _prepared_query(owner_id):
    has_questions = exists().where(AssignmentQuestionRecord.assignment_id == Workflow.assignment_id,
                                   assignment_repository.active_question_clause())
    prepared_job = exists().where(WorkflowOperationRecord.id == Workflow.extract_job_id,
                                  WorkflowOperationRecord.assignment_id == Workflow.assignment_id,
                                  WorkflowOperationRecord.status.in_(("done", "completed")))
    # Manual review and imported historical rows may have no successful job receipt.
    return select(Workflow).join(AssignmentRecord, AssignmentRecord.id == Workflow.assignment_id).where(
        Workflow.owner_id == owner_id, AssignmentRecord.deletion_requested_at.is_(None), has_questions,
        Workflow.presentation_status != "extracting_problems",
        (Workflow.presentation_status.in_(("problems_ready", "parsing_submissions", "submissions_ready",
            "grading_setup", "grading", "graded", "finalized", "review_confirmed", "generating_analysis"))
         | ((Workflow.presentation_status == "draft") & Workflow.extract_job_id.is_(None))
         | prepared_job | Workflow.parse_job_id.is_not(None) | Workflow.grading_job_id.is_not(None)))


def list_prepared_tasks(owner_id):
    with session_scope() as session:
        query = _prepared_query(owner_id).with_only_columns(Workflow.assignment_id, AssignmentRecord.name)
        return [{"task_id": task_id, "name": name} for task_id, name in session.execute(
            query.order_by(Workflow.updated_at.desc(), Workflow.assignment_id))]


def lock_question_group(session, task_id, owner_id):
    # Always take related workflow locks in primary-key order, before any question writes.
    predicate = (Workflow.owner_id == owner_id, Workflow.assignment_id == task_id)
    group = session.scalar(select(Workflow.question_group_id).where(*predicate))
    if group:
        session.execute(update(PreparedQuestionGroup).where(PreparedQuestionGroup.id == group)
                        .values(locked=PreparedQuestionGroup.locked))
    else:
        claimed = session.execute(update(Workflow).where(*predicate, Workflow.question_group_id.is_(None))
                                  .values(workflow_revision=Workflow.workflow_revision))
        if claimed.rowcount != 1:
            if session.scalar(select(Workflow.assignment_id).where(*predicate)) is None:
                raise NotFound("workflow")
            raise VersionConflict("The prepared materials changed.", code="stale_revision")
    selector = Workflow.question_group_id == group if group else Workflow.assignment_id == task_id
    members = list(session.scalars(select(Workflow).where(Workflow.owner_id == owner_id, selector)
                   .order_by(Workflow.assignment_id).with_for_update().execution_options(populate_existing=True)))
    current = next((member for member in members if member.assignment_id == task_id), None)
    if current is None or current.question_group_id != group:
        raise VersionConflict("The prepared materials changed.", code="stale_revision")
    return current, members


def _copy_question(session, source, task_id, existing=None):
    fields = {field: deepcopy(getattr(source, field)) for field in _FIELDS}
    if existing is None:
        session.add(AssignmentQuestionRecord(id="q_" + uuid.uuid4().hex, assignment_id=task_id,
            q_id=source.q_id, version=source.version, created_at=time.time(), updated_at=time.time(), **fields))
    else:
        for field, value in fields.items():
            setattr(existing, field, value)
        existing.version = source.version
        existing.updated_at = time.time()


def attach_prepared_questions(session, target, source_id):
    from backend.services.linked_question_originals import attach_originals
    if session.scalar(_prepared_query(target.owner_id).where(Workflow.assignment_id == source_id)) is None:
        raise NotFound("prepared_question_source")
    source, _ = lock_question_group(session, source_id, target.owner_id)
    if session.scalar(_prepared_query(target.owner_id).where(Workflow.assignment_id == source_id)
                      .with_for_update(of=AssignmentRecord)) is None:
        raise NotFound("prepared_question_source")
    for question in session.scalars(select(AssignmentQuestionRecord).where(
            AssignmentQuestionRecord.assignment_id == source_id, assignment_repository.active_question_clause())):
        _copy_question(session, question, target.assignment_id)
    if not source.question_group_id:
        group = PreparedQuestionGroup(id=uuid.uuid4().hex, owner_id=target.owner_id, locked=has_started_answers(session, source))
        session.add(group)
        source.question_group_id = group.id
    target.question_group_id = source.question_group_id
    target.presentation_status = "problems_ready"
    for field in ("problem_file_name", "reference_file_name", "test_cases_file_name",
                  "question_recognition_provider_id", "initial_content_language"):
        setattr(target, field, getattr(source, field))
    if source.extract_job_id:
        preparation = session.get(WorkflowOperationRecord, source.extract_job_id)
        if preparation and preparation.assignment_id == source_id and preparation.operation_type == "question_preparation":
            language = (preparation.payload or {}).get("generation_language")
            if language in {"zh", "en"}:
                target.initial_content_language = language
    session.get(AssignmentRecord, target.assignment_id).status = "ready"
    attach_originals(session, source, target)


def lock_question_edit(session, task_id, owner_id):
    """Call before acquiring the individual question-edit workflow lock."""
    if session.get(Workflow, task_id) is None:
        return []
    current, members = lock_question_group(session, task_id, owner_id)
    if not current.question_group_id:
        return []
    group = session.get(PreparedQuestionGroup, current.question_group_id)
    if group.locked or any(has_started_answers(session, member) for member in members):
        raise InvalidTransition("A linked task has started answer recognition.", code="linked_questions_locked")
    return [member for member in members if member.assignment_id != task_id]


def has_started_answers(session, workflow):
    from backend.db.models import TaskCollection
    if session.get(TaskCollection, workflow.assignment_id):
        return True
    if workflow.parse_job_id or workflow.grading_job_id or workflow.presentation_status in {
        "parsing_submissions", "submissions_ready", "grading_setup", "grading", "graded", "finalized",
    }:
        return True
    return bool(session.scalar(select(exists().where(GradingRunRecord.assignment_id == workflow.assignment_id)
                                    | exists().where(SubmissionRecord.assignment_id == workflow.assignment_id))))


def before_input_publication(session, task_id, owner_id, stage, keep=(), *, workflow=None):
    """Serialize recognition, detachment and concurrent edits at publication."""
    from backend.services.linked_question_originals import release_originals
    current = workflow
    if current is None:
        current, _ = lock_question_group(session, task_id, owner_id)
    if not current.question_group_id:
        if stage == "questions":
            return release_originals(session, task_id, owner_id, reason="replaced", keep=keep)
        return set()
    if stage == "answers":
        from backend.db.models import TaskCollection
        if session.get(TaskCollection, task_id):
            raise InvalidTransition(code="collection_inputs_locked")
        session.get(PreparedQuestionGroup, current.question_group_id).locked = True
        return set()
    if has_started_answers(session, current):
        raise InvalidTransition("This task has started answer recognition.", code="linked_questions_locked")
    # This generation is independent of all former peers, but must still
    # become read-only when this task starts recognizing student answers.
    fresh = PreparedQuestionGroup(id=uuid.uuid4().hex, owner_id=owner_id, locked=False)
    session.add(fresh)
    released = release_originals(session, task_id, owner_id, reason="replaced", keep=keep)
    current.question_group_id = fresh.id
    return released


def require_editable(workflow):
    if workflow.question_group_id:
        with session_scope() as session:
            if session.get(PreparedQuestionGroup, workflow.question_group_id).locked:
                raise InvalidTransition("A linked task has started answer recognition.", code="linked_questions_locked")


def require_replaceable(workflow):
    if workflow.question_group_id:
        with session_scope() as session:
            if has_started_answers(session, workflow):
                raise InvalidTransition("This task has started answer recognition.", code="linked_questions_locked")


def question_lock_state(workflow):
    if not workflow.question_group_id:
        return {}
    with session_scope() as session:
        group = session.get(PreparedQuestionGroup, workflow.question_group_id)
        return {"linked_questions_locked": group.locked, "linked_question_replacement_locked": has_started_answers(session, workflow)}


def sync_normalized_edit(session, task_id, peers, question_ids):
    if peers:
        current = session.get(Workflow, task_id)
        current.workflow_revision += 1
        current.updated_at = time.time()
        sync_question_edits(session, task_id, peers, question_ids)


def sync_question_edits(session, origin_id, peers, question_ids):
    if not peers or not question_ids:
        return
    sources = list(session.scalars(select(AssignmentQuestionRecord).where(
        AssignmentQuestionRecord.assignment_id == origin_id, AssignmentQuestionRecord.q_id.in_(question_ids))))
    for peer in peers:
        existing = {q.q_id: q for q in session.scalars(select(AssignmentQuestionRecord).where(
            AssignmentQuestionRecord.assignment_id == peer.assignment_id, AssignmentQuestionRecord.q_id.in_(question_ids)))}
        for source in sources:
            _copy_question(session, source, peer.assignment_id, existing.get(source.q_id))
        peer.workflow_revision += 1
        peer.updated_at = time.time()
