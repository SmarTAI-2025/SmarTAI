"""Role projections of the same membership, answer revisions and reviews."""
import time

from sqlalchemy import select

from backend.db import assignment_repository, grading_repository, submission_repository, workflow_repository
from backend.db.models import (AssignmentRecord, AssignmentTagRecord, CollectionMember, CourseRecord,
                               GradingRunRecord, TagRecord, TaskCollection, UserRecord)
from backend.db.session import session_scope
from backend.domain.errors import NotFound
from backend.services import source_files, task_facade
from backend.storage import get_storage


def metadata(session, collection):
    task = session.get(AssignmentRecord, collection.assignment_id)
    if not task or task.deletion_requested_at or task.status != "published":
        raise NotFound("task")
    owner = session.get(UserRecord, task.teacher_id)
    if not owner or not owner.is_active:
        raise NotFound("task")
    workflow = session.get(workflow_repository.AssignmentWorkflowRecord, task.id)
    return dict(id=task.id, name=task.name, teacher=owner.username, semester=workflow.semester_id,
        course_name=session.get(CourseRecord, task.course_id).name,
        tags=list(session.scalars(select(TagRecord.name).join(AssignmentTagRecord).where(
            AssignmentTagRecord.assignment_id == task.id, TagRecord.owner_id == owner.id))),
        **task_facade.collection_fields(collection))


def locked(collection, member, editing=False):
    now = time.time()
    if editing and not member.run_id and member.review_until and now < member.review_until:
        return False
    return bool(member.run_id or (collection.hard_due and now >= collection.hard_due) or (
        collection.soft_due and now >= collection.soft_due and member.uploaded_at
        and member.uploaded_at < collection.soft_due))


def multiplier(collection, member):
    if collection.soft_due and member.submitted_at and member.submitted_at >= collection.soft_due:
        return collection.late_factor
    return 1


def results(run, personal):
    if not run or run.status not in {"completed", "partial_failed"}:
        return []
    output = []
    for item in grading_repository.list_results_for_run(run.id, include_missing=True):
        if item.student_id != run.collection_student:
            continue
        reviewed = task_facade._serialize_correction(item)
        if personal:
            reviewed.update(steps=[], expert_results=[], logs=None, hits=None)
            reviewed.pop("result_id", None)
        output.append(reviewed)
    return output


def workspace(task_id, owner_id, student_id=None):
    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
    if student_id:
        own = submission_repository.get_submission_for_student(task_id, student_id=student_id)
        submissions = [own] if own else []
    else:
        submissions = task_facade._active_submissions(task_id, owner_id)
    students = task_facade._serialize_student_data(task_id, owner_id, submissions, questions)
    query = select(CollectionMember, UserRecord, GradingRunRecord, workflow_repository.WorkflowOperationRecord).outerjoin(
        UserRecord, (UserRecord.email == CollectionMember.email) & (UserRecord.role == "student")
        & UserRecord.is_active.is_(True)).outerjoin(GradingRunRecord, GradingRunRecord.id == CollectionMember.run_id
        ).outerjoin(workflow_repository.WorkflowOperationRecord,
            workflow_repository.WorkflowOperationRecord.id == CollectionMember.recognition_id
        ).where(CollectionMember.assignment_id == task_id)
    if student_id:
        query = query.where(CollectionMember.student_id == student_id, CollectionMember.joined_at.is_not(None))
    rows = []
    with session_scope() as session:
        collection = session.get(TaskCollection, task_id)
        if not collection:
            raise NotFound("task")
        head = metadata(session, collection)
        for member, user, run, recognition in session.execute(query.order_by(CollectionMember.email)):
            sid = member.student_id
            student = students.get(sid, {})
            factor = multiplier(collection, member)
            if run and (run.collection_student != sid or run.assignment_id != task_id):
                raise NotFound("run")
            marks = results(run, bool(student_id))
            maximum = sum(float(q.max_score) for q in questions)
            cap = round(maximum * factor, 6)
            earned = round(sum(m["score"] or 0 for m in marks), 6) if marks else None
            from backend.api.collections import batch_ready
            rows.append(dict(batch_ready=batch_ready(head, member.submitted_at, time.time()),id=sid or member.email, name=(user.real_name or user.username) if user else "—",
                number=user.student_number if user and user.real_name else member.email,
                uploaded=member.uploaded_at, submitted=member.submitted_at, revision=member.revision,
                recognition=recognition.status if recognition else None, grading=run.status if run else None,
                locked=locked(collection, member), guest=bool(collection.has_roster and not member.on_roster),
                answers=student.get("stu_ans", []) if recognition and recognition.status == "completed" else [],
                results=marks, factor=factor, cap=cap, raw_total=earned,
                total=min(earned, cap) if earned is not None else None, review_until=member.review_until,
                can_edit=not locked(collection, member, editing=True),
                original_id=member.original_id))
    if student_id and len(rows) != 1:
        raise NotFound("task")
    return dict(task=head, revision=workflow.workflow_revision, rows=rows,
        questions=[dict(q_id=q.q_id, number=q.number, type=q.type, stem=q.stem,
                        criterion=q.criterion if not student_id or head["show_prepared_rubric"] else "",
                        max_score=float(q.max_score)) for q in questions])


def materials(task_id, owner_id, student_id):
    _, docs, originals = source_files._resolve_current_sources(task_id=task_id, owner_id=owner_id,
        storage=get_storage(), student_id=student_id)
    return [dict(item.descriptor, role=role) for role, item in docs if item.stored or item.descriptor.get("file_id")] + [
        dict(item.descriptor, role="submission") for item in originals]
