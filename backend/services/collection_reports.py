"""Versioned teacher exports for independently graded submissions.

The manifest pins immutable runs and append-only teacher decisions. Creating a
report neither releases a run nor changes admission for subsequent students.
"""
import time

from sqlalchemy import select, update

from backend.db import assignment_repository, grading_repository, workflow_repository as workflows
from backend.db.models import (CollectionMember, GradingRunRecord, SubmissionAnswerRecord,
                               TaskCollection, UserRecord)
from backend.db.session import session_scope
from backend.domain.errors import InvalidTransition, VersionConflict
from backend.domain.grading_review import review_state
from backend.services import collection_view, result_artifacts, task_facade


def _eligible(session, task_id, owner, collection, questions):
    query = (select(CollectionMember, GradingRunRecord, UserRecord)
             .join(GradingRunRecord, GradingRunRecord.id == CollectionMember.run_id)
             .outerjoin(UserRecord, UserRecord.id == CollectionMember.student_id)
             .where(CollectionMember.assignment_id == task_id,
                    GradingRunRecord.teacher_id == owner, GradingRunRecord.assignment_id == task_id,
                    GradingRunRecord.collection_student == CollectionMember.student_id,
                    GradingRunRecord.status.in_(("completed", "partial_failed")))
             .order_by(CollectionMember.email))
    members = session.execute(query).all()
    ids = {q.id for q in questions}
    results = grading_repository.collection_results(session, [run for _, run, _ in members], ids)
    entries = []
    for member, run, user in members:
        grades = results[run.id]
        if (not ids or len(grades) != len(ids) or {r.question_id for r in grades} != ids
                or any(task_facade._correction_review_blocks_finalization(r) for r in grades)):
            continue
        entries.append(dict(
            run=run.id, number=user.student_number if user and user.real_name else member.email,
            name=(user.real_name or user.username) if user else "—",
            factor=collection.late_factor if collection_view.late(collection, member) else 1,
            reviews=[r.teacher_review["id"] for r in grades if r.teacher_review],
            # The advisory queue on a result can change when reviewed later.
            attention=[r.q_id for r in grades if review_state(task_facade._serialize_correction(r))[0]],
        ))
    return entries


def status(task_id, owner, latest):
    with session_scope() as session:
        collection = session.get(TaskCollection, task_id)
        if not collection:
            return None
        questions = assignment_repository._list_questions(session, task_id, owner)
        entries = _eligible(session, task_id, owner, collection, questions)
        dirty = bool(latest and latest.manifest.get("collection_rows") != entries)
        return dict(collection_ready_count=len(entries), ready_for_confirmation=bool(entries),
                    final_result_dirty=dirty)


def snapshot(session, task_id, owner, entries, version, timestamp, questions):
    runs = session.scalars(select(GradingRunRecord).where(
        GradingRunRecord.assignment_id == task_id, GradingRunRecord.teacher_id == owner,
        GradingRunRecord.id.in_([item["run"] for item in entries]))).all()
    grades = grading_repository.collection_results(session, runs, {q.id for q in questions},
        review_ids=[key for item in entries for key in item["reviews"]])
    revisions = {r.submission_revision_id for rows in grades.values() for r in rows}
    answers = {}
    for revision, qid, content in session.execute(select(SubmissionAnswerRecord.revision_id,
            SubmissionAnswerRecord.q_id, SubmissionAnswerRecord.content)
            .where(SubmissionAnswerRecord.revision_id.in_(revisions))
            .order_by(SubmissionAnswerRecord.revision_id, SubmissionAnswerRecord.q_id, SubmissionAnswerRecord.id)):
        answers.setdefault(revision, []).append(dict(q_id=qid, content=content))
    results = []
    maximum = sum(float(q.max_score) for q in questions)
    for entry in entries:
        rows = grades.get(entry["run"])
        if not rows or len(rows) != len(questions):
            raise VersionConflict("artifact_source_changed")
        results.append(dict(student_id=entry["number"], student_name=entry["name"],
            total_cap=round(maximum * entry["factor"], 6),
            corrections=[dict(q_id=r.q_id, score=r.effective_score, max_score=r.ai_max_score,
                              review_at_export=r.q_id in entry["attention"]) for r in rows],
            student_answers=answers.get(rows[0].submission_revision_id, [])))
    payload = dict(results=results, problem_data={q.q_id: task_facade._serialize_problem(q) for q in questions})
    return dict(version=version, created_at=timestamp, payload=payload, fingerprint=task_facade._hash_json(payload))


def download(record):
    with session_scope() as session:
        questions = assignment_repository._list_questions(session, record.assignment_id, record.owner_id)
        return snapshot(session, record.assignment_id, record.owner_id, record.manifest["collection_rows"],
                        record.result_version, record.manifest["confirmed_at"], questions)


def generate(task_id, owner, expected_revision):
    with session_scope() as session:
        collection = session.get(TaskCollection, task_id)
        if not collection:
            return None
        # Reviews mutate scores only after locking the workflow. Read the
        # eligible run set after taking that gate, without locking runs in reverse order.
        workflow_type = workflows.AssignmentWorkflowRecord
        if session.bind.dialect.name == "sqlite":
            session.execute(update(workflow_type).where(workflow_type.assignment_id == task_id,
                workflow_type.owner_id == owner).values(updated_at=workflow_type.updated_at))
        workflow = session.get(workflow_type, task_id, with_for_update=True)
        assignment = workflows._lock_live_assignment(session, assignment_id=task_id, owner_id=owner)
        questions = assignment_repository._list_questions(session, task_id, owner)
        entries = _eligible(session, task_id, owner, collection, questions)
        if not entries:
            raise InvalidTransition(code="incomplete_result_matrix")
        artifact = workflows.ResultArtifactManifestRecord
        current = session.scalar(select(artifact).where(artifact.assignment_id == task_id,
            artifact.owner_id == owner, artifact.result_version == workflow.final_result_version))
        if (current and result_artifacts.is_current_artifact_manifest(current.manifest)
                and current.manifest.get("collection_rows") == entries):
            return False
        if workflow.workflow_revision != expected_revision:
            raise VersionConflict("workflow_revision_conflict")
        now = time.time()
        version = workflow.final_result_version + 1
        data = snapshot(session, task_id, owner, entries, version, now, questions)
        manifest = result_artifacts.build_artifact_manifest(task_id=task_id, task_name=assignment.name,
                                                            snapshot=data, generated_at=now)
        manifest["collection_rows"] = entries
        workflows.save_report(session, workflow, entries[0]["run"], version, manifest, now)
        return True
