"""Role projections of the same membership, answer revisions and reviews."""
import time
from collections import defaultdict

from sqlalchemy import select

from backend.db import assignment_repository, grading_repository, workflow_repository
from backend.db.models import (AssignmentRecord, AssignmentTagRecord, CollectionMember, CourseRecord, GradeResultRecord,
                               GradingRunRecord, SubmissionAnswerRecord, SubmissionRecord, StoredFileRecord, TagRecord, TaskCollection, UserRecord)
from backend.db.session import session_scope
from backend.domain.errors import NotFound
from backend.services import source_files, task_facade
from backend.services.math_final_feedback import final_result_feedback
from backend.services.programming_judge_results import programming_judge, programming_overview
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


def _available_original(member):
    return ((StoredFileRecord.id == member.original_id)
            & (StoredFileRecord.assignment_id == member.assignment_id)
            & (StoredFileRecord.owner_id == member.student_id)
            & (StoredFileRecord.kind == "student_original")
            & (StoredFileRecord.availability_status == "available"))


def failed_original(session, member):
    """A deadline exception is bound to one failed attempt and the same student's live original."""
    if not member.original_id or not member.recognition_id or member.run_id:
        return False
    operation = session.get(workflow_repository.WorkflowOperationRecord, member.recognition_id)
    return bool(operation and operation.status in workflow_repository.STUDENT_RECOGNITION_FAILURES
                and operation.operation_type == "student_recognition"
                and operation.assignment_id == member.assignment_id
                and operation.payload.get("file_id") == member.original_id
                and operation.payload.get("student_id") == member.student_id
                and session.scalar(select(StoredFileRecord.id).where(_available_original(member))))


def late(collection, member):
    return bool(collection.soft_due and member.submitted_at and member.submitted_at >= collection.soft_due)


def _answers(session, task_id, student_ids, questions):
    if not student_ids:
        return {}
    review = workflow_repository.SubmissionAnswerPresentationRecord
    query = (select(SubmissionRecord.student_id, SubmissionAnswerRecord, review.review_status)
        .join(SubmissionAnswerRecord, SubmissionAnswerRecord.revision_id == SubmissionRecord.current_revision_id)
        .outerjoin(review, review.answer_id == SubmissionAnswerRecord.id)
        .where(SubmissionRecord.assignment_id == task_id, SubmissionRecord.student_id.in_(student_ids))
        .order_by(SubmissionAnswerRecord.id))
    grouped, statuses = defaultdict(list), {}
    for sid, answer, status in session.execute(query):
        grouped[sid].append(answer)
        statuses[answer.id] = status
    problems = task_facade._answer_match_problems(questions)
    return {sid: task_facade._serialize_review_answers(answers, statuses, questions, match_problems=problems)
            for sid, answers in grouped.items()}


def _fields(data, *keys):
    return {key: data[key] for key in keys if key in data}


def _steps(steps):
    output = []
    for step in steps or ():
        value = _fields(step, "part_id", "step_no", "desc", "is_correct", "score", "deduction_base",
                        "rounding_adjustment", "is_alternative", "programming_test_suite", "programming_test_summary")
        for key in ("awards", "deductions"):
            if step.get(key) is not None:
                value[key] = [_fields(entry, "item_id", "desc", "points", "is_correct") for entry in step[key]]
        output.append(value)
    return output


def _student_feedback(reviewed, primary):
    # Keep expert grouping and the primary selection without exposing connection IDs,
    # raw provider responses, logs, retrieval hits or internal execution records.
    public = _fields(reviewed, "q_id", "type", "score", "provisional_score", "max_score", "confidence", "comment",
                     "synthesis_method", "requires_human_review", "review_reasons", "initial_review_reasons",
                     "teacher_score", "teacher_comment", "review_status", "reviewed_at", "programming_judge_available")
    experts, aliases = [], {}
    for expert in reviewed.get("expert_results") or ():
        vote = _fields(expert, "provider", "score", "max_score", "confidence", "comment", "error_kind")
        if failure := expert.get("provider_failure"):
            vote["provider_failure"] = _fields(failure, "code", "http_status")
        if provider := expert.get("provider_id"):
            vote["provider_id"] = aliases.setdefault(provider, f"expert-{len(aliases) + 1}")
        vote["steps"] = _steps(expert.get("steps"))
        if evidence := expert.get("programming_evidence"):
            facts = _fields(evidence, "contract", "score_status", "execution_status", "score_review_reason")
            if evidence.get("partial_check"):
                facts["partial_check"] = _fields(evidence["partial_check"], "status")
            vote["programming_evidence"] = facts
        vote["knowledge_citations"] = [
            _fields(c, "citation_id", "chunk_id", "document_id", "content_version", "source_sha256", "original_name",
                    "page_number", "unit", "confidence", "warning_codes", "coverage_complete")
            for c in expert.get("knowledge_citations") or () if c.get("chunk_id") and c.get("document_id")]
        experts.append(vote)
    if primary in aliases:
        public["primary_provider_id"] = aliases[primary]
    if public.get("programming_judge_available") or any(e["knowledge_citations"] for e in experts):
        public["result_id"] = reviewed["result_id"]
    return dict(public, steps=_steps(reviewed["steps"]), expert_results=experts, logs=None, hits=None)


def results(items, personal, setup, private_rubrics):
    language = setup.get("feedback_language", "en")
    primary = setup.get("primary_provider_id")
    if personal and items:
        items = final_result_feedback(items, language=language)
    output = []
    for item in items:
        reviewed = programming_overview(task_facade._serialize_correction(item, primary_provider_id=primary),
                                        language=language)
        if personal:
            reviewed = _student_feedback(reviewed, primary)
            # Unpublished criteria belong to graded questions only, never to the question preview.
            if item.result_status != "failed" and item.q_id in private_rubrics:
                reviewed["review_criterion"] = private_rubrics[item.q_id]
        output.append(reviewed)
    return output


def _personal_progress(recognition, run, owner_id, count):
    """Only a member's aggregate counters and known steps, never job or provider details."""
    if run and run.status in {"queued", "running"}:
        from backend.services.task_history_progress import progress_fields
        snapshot = task_facade._grading_progress(run.id, owner_id) if run.status == "running" else {}
        numeric = {key: snapshot[key] for key in ("completed_units", "running_units", "saved_units",
                   "fully_saved_units", "pending_finalization_units") if isinstance(snapshot.get(key), int)}
        return dict(phase="grading", total_students=1, total_questions=count, messages=[], active=[],
                    **numeric, **progress_fields("grading", snapshot))
    if not recognition or recognition.status not in {"pending", "running"}:
        return None
    step, event = {
        "submission_staged": ("reading_source", "activity_reading"),
        "submission_parser_pending": ("recognizing_submissions", "activity_recognizing"),
        "submission_candidate_ready": ("consolidating_submission_results", "activity_saved"),
    }.get(recognition.checkpoint_stage, ("preparing_submission_files", "activity_preparing"))
    pending = recognition.status == "pending"
    return dict(phase="pending" if pending else "parsing", total_students=1, total_questions=count,
                completed_units=0, active=[],
                current_step=step, stage_metrics={"identities_matched": 1},
                messages=[dict(level="info", ts=recognition.updated_at, message="activity_queued" if pending else event)])


def workspace(task_id, owner_id, student_id=None, *, _live_claims=None):
    workflow = workflow_repository.get_live_workflow(task_id, owner_id=owner_id)
    questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
    query = select(CollectionMember, UserRecord, GradingRunRecord, workflow_repository.WorkflowOperationRecord,
                   StoredFileRecord.id).outerjoin(
        UserRecord, (UserRecord.email == CollectionMember.email) & (UserRecord.role == "student")
        & (CollectionMember.student_id.is_(None) | (CollectionMember.student_id == UserRecord.id))
        & UserRecord.is_active.is_(True)).outerjoin(GradingRunRecord, GradingRunRecord.id == CollectionMember.run_id
        ).outerjoin(workflow_repository.WorkflowOperationRecord,
            workflow_repository.WorkflowOperationRecord.id == CollectionMember.recognition_id
        ).outerjoin(StoredFileRecord, _available_original(CollectionMember)).where(CollectionMember.assignment_id == task_id)
    if student_id:
        query = query.where(CollectionMember.student_id == student_id, CollectionMember.joined_at.is_not(None))
    rows = []
    with session_scope() as session:
        collection = session.get(TaskCollection, task_id)
        if not collection:
            raise NotFound("task")
        head = metadata(session, collection)
        # Public model IDs can be matched to a student's own options. Never send
        # the ID of a private connection, provider or OCR credential.
        suggested = workflow.submission_recognition_provider_id or ""
        if student_id and suggested.startswith("sg_"):
            head["suggested_model"] = suggested
        # Fetch the visible membership revisions first. A concurrent save can only
        # make this view stale, never authorize edits against an unseen revision.
        members = session.execute(query.order_by(CollectionMember.email)).all()
        ready, runs = [], []
        for member, _, run, recognition, _ in members:
            if run and (run.collection_student != member.student_id or run.assignment_id != task_id
                        or run.teacher_id != owner_id):
                raise NotFound("run")
            if run and run.status in {"completed", "partial_failed"}:
                runs.append(run)
            if recognition and recognition.status == "completed":
                ready.append(member.student_id)
        answers = _answers(session, task_id, ready, questions)
        grades = grading_repository.collection_results(session, runs, {q.id for q in questions})
        private_rubrics = ({q.q_id: q.criterion for q in questions}
                           if student_id and not head["show_prepared_rubric"] else {})
        maximum = sum(float(q.max_score) for q in questions)
        # A late upload may still be editable, but the teacher can grade it immediately.
        cutoff = collection.soft_due or collection.hard_due
        require_confirmation = not collection.allow_student_grading and (not cutoff or time.time() < cutoff)
        for member, user, run, recognition, original_id in members:
            sid = member.student_id
            is_late = late(collection, member)
            factor = collection.late_factor if is_late else 1
            marks = results(grades.get(member.run_id, ()), bool(student_id), workflow.grading_setup or {}, private_rubrics)
            cap = round(maximum * factor, 6)
            earned = round(sum(m["score"] or 0 for m in marks), 6) if marks else None
            confirmed = member.confirmed_revision == member.revision
            can_edit = not locked(collection, member, editing=True)
            rows.append(dict(id=sid or member.email, name=(user.real_name or user.username) if user else "—",
                number=user.student_number if user and user.real_name else member.email,
                uploaded=member.uploaded_at, submitted=member.submitted_at, revision=member.revision,
                recognition=("failed" if recognition and recognition.status in workflow_repository.STUDENT_RECOGNITION_FAILURES
                             else recognition.status if recognition else None),
                grading=run.status if run else None,
                locked=locked(collection, member), guest=bool(collection.has_roster and not member.on_roster),
                answers=answers.get(sid, []),
                results=marks, late=is_late, factor=factor, cap=cap, raw_total=earned,
                total=min(earned, cap) if earned is not None else None, review_until=member.review_until,
                can_edit=can_edit, confirmed=confirmed,
                needs_confirmation=require_confirmation and not confirmed and not run,
                original_id=original_id))
    if student_id and len(rows) != 1:
        raise NotFound("task")
    progress = None
    if student_id:
        # These records have been scoped to this assignment and member above.
        _, _, run, recognition, _ = members[0]
        progress = _personal_progress(recognition, run, owner_id, len(questions))
        if _live_claims is not None and run and run.status == "running":
            _live_claims[run.id] = (run.lease_owner, run.lease_expiry)
    return dict(task=head, revision=workflow.workflow_revision, rows=rows, progress=progress,
        questions=[dict(q_id=q.q_id, number=q.number, type=q.type, stem=q.stem,
                        criterion=q.criterion if not student_id or head["show_prepared_rubric"] else "",
                        # Presence is public. Never serialize solutions, cases, filenames or private provenance.
                        material_presence=dict(answer=bool((q.reference_answer or "").strip()),
                                               rubric=bool((q.criterion or "").strip()), tests=bool(q.test_cases)),
                        max_score=float(q.max_score)) for q in questions])


def review_result(task_id, owner_id, result_id, *, student_id):
    """Only a member's current, finished result can authorize linked evidence."""
    run, result = GradingRunRecord, GradeResultRecord
    query = (select(result.grading_run_id, result.student_id, result.submission_revision_id,
                    result.q_id, result.ai_expert_results)
             .join(run, run.id == result.grading_run_id)
             .join(CollectionMember, CollectionMember.run_id == run.id)
             .join(AssignmentRecord, AssignmentRecord.id == run.assignment_id)
             .where(AssignmentRecord.id == task_id, AssignmentRecord.teacher_id == owner_id,
                    AssignmentRecord.deletion_requested_at.is_(None), AssignmentRecord.status == "published",
                    CollectionMember.assignment_id == task_id, CollectionMember.joined_at.is_not(None),
                    CollectionMember.student_id == result.student_id, run.collection_student == result.student_id,
                    run.teacher_id == owner_id, run.status.in_(("completed", "partial_failed")),
                    result.id == result_id, result.result_status != "failed"))
    if student_id is not None:
        query = query.where(result.student_id == student_id)
    with session_scope() as session:
        row = session.execute(query).one_or_none()
        if row is None:
            raise NotFound("grade_result")
        return row


def review_cases(task_id, owner_id, result_id, *, student_id):
    row = review_result(task_id, owner_id, result_id, student_id=student_id)
    return {"programming_judge": programming_judge(row.grading_run_id, row, owner_id, task_id, include_hidden=True)}


def materials(task_id, owner_id, student_id):
    _, docs, originals = source_files._resolve_current_sources(task_id=task_id, owner_id=owner_id,
        storage=get_storage(), student_id=student_id)
    return [dict(item.descriptor, role=role) for role, item in docs if item.stored or item.descriptor.get("file_id")] + [
        dict(item.descriptor, role="submission") for item in originals]
