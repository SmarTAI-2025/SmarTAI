"""Prepared questions, their originals, and the student/grading isolation boundary."""
import uuid

import pytest
from sqlalchemy import select

from backend.db import file_repository, workflow_repository
from backend.db.models import StoredFileRecord
from backend.db.session import session_scope
from backend.domain.errors import DomainError
from backend.services import source_files, task_facade
from backend.services.linked_questions import list_prepared_tasks
from backend.services.question_review_rows import add_question, delete_question
from backend.storage import get_storage
from backend.tests.test_question_review_rows import question_task
from backend.tests.test_task_background_workflows import _seed_task
from backend.tests.test_task_source_files import PDF, _create_problem_selection


def reuse(owner, source, key=None):
    return task_facade.create_task(owner_id=owner, course_id=None, semester_id=None, name="Second batch",
        question_source_task_id=source, idempotency_key=key or uuid.uuid4().hex)["task_id"]


def task(owner, task_id):
    return task_facade.get_task(task_id=task_id, owner_id=owner)


def publish(owner, task_id, kind):
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner)
    op, _ = workflow_repository.create_operation(assignment_id=task_id, owner_id=owner,
        operation_type=kind, input_hash=uuid.uuid4().hex, payload={}, initial_status="preparing")
    questions = kind == "problem_extraction"
    task_facade.activate_workflow_operation_atomic(task_id=task_id, owner_id=owner, operation_id=op.id,
        expected_operation_attempt=op.attempt, expected_workflow_revision=workflow.workflow_revision, operation_payload={},
        workflow_changes={"extract_job_id" if questions else "parse_job_id": op.id, "active_job_id": op.id,
                          "active_operation": kind, "presentation_status": "extracting_problems" if questions else "parsing_submissions"})
    return op


def test_reuse_is_atomic_teacher_scoped_and_idempotent():
    owner, source = question_task()
    stranger, empty_task = _seed_task()
    assert source in {row["task_id"] for row in list_prepared_tasks(owner)}
    assert source not in {row["task_id"] for row in list_prepared_tasks(stranger)}
    assert empty_task not in {row["task_id"] for row in list_prepared_tasks(stranger)}
    with pytest.raises(DomainError):
        reuse(stranger, source)
    with pytest.raises(DomainError):
        reuse(stranger, empty_task)
    second = reuse(owner, source, "same")
    assert reuse(owner, source, "same") == second
    linked = task(owner, second)
    assert linked["problem_data"] == task(owner, source)["problem_data"]
    assert (linked["status"], linked["student_data"], linked["grading_job_id"]) == ("problems_ready", {}, None)


def test_three_way_edits_stale_writes_and_group_freeze():
    owner, first = question_task()
    second = reuse(owner, first)
    third = reuse(owner, second)
    original_revision = task(owner, first)["workflow_revision"]
    added = add_question(task_id=third, owner_id=owner, expected_revision=task(owner, third)["workflow_revision"])
    with pytest.raises(DomainError, match="changed"):
        delete_question(task_id=first, owner_id=owner, expected_revision=original_revision, q_id=added["q_id"])
    task_facade.update_problem(task_id=second, owner_id=owner, q_id="q1", patch={"number": "2.1"})
    assert task(owner, first)["problem_data"] == task(owner, second)["problem_data"] == task(owner, third)["problem_data"]
    delete_question(task_id=first, owner_id=owner, expected_revision=task(owner, first)["workflow_revision"], q_id=added["q_id"])
    assert list(task(owner, third)["problem_data"]) == ["q1"]
    publish(owner, second, "submission_recognition")
    for member in (first, second, third):
        assert task(owner, member)["linked_questions_locked"]
    with pytest.raises(DomainError) as locked:
        task_facade.update_problem(task_id=first, owner_id=owner, q_id="q1", patch={"number": "3"})
    assert locked.value.code == "linked_questions_locked"
    with pytest.raises(DomainError) as locked:
        publish(owner, second, "problem_extraction")
    assert locked.value.code == "linked_questions_locked"
    publish(owner, third, "problem_extraction")
    assert task(owner, third)["linked_questions_locked"] is False
    assert task(owner, first)["problem_data"] == task(owner, second)["problem_data"]


def test_shared_original_is_one_file_and_survives_detachment_of_its_owner():
    owner, first = question_task()
    storage = get_storage()
    selected = _create_problem_selection(owner_id=owner, task_id=first, storage=storage)
    workflow_repository.update_operation(selected.job.id, owner_id=owner, expected_attempt=1, status="done")
    workflow_repository.update_workflow(first, owner_id=owner, active_job_id=None, active_operation=None,
                                        presentation_status="problems_ready")
    second = reuse(owner, first)
    third = reuse(owner, second)
    file_id = selected.stored.id
    def preview(task_id):
        return source_files.read_source_file_content(task_id=task_id, owner_id=owner, storage=storage, file_id=file_id)
    assert preview(second).content == preview(third).content == PDF
    with session_scope() as session:
        rows = session.scalars(select(StoredFileRecord).where(StoredFileRecord.owner_id == owner,
                                                               StoredFileRecord.kind == "problem_source")).all()
        assert [row.id for row in rows] == [file_id]
    publish(owner, first, "problem_extraction")
    assert preview(second).content == preview(third).content == PDF
    stored = file_repository.get_file(file_id=file_id, owner_id=owner)
    assert stored.assignment_id in {second, third} and stored.storage_key == selected.stored.storage_key
    with pytest.raises(DomainError):
        preview(first)


@pytest.mark.asyncio
async def test_delete_source_task_keeps_shared_object_and_last_delete_removes_it():
    from backend.tests.test_source_cleanup import _finish_task_delete, _task_delete_worker
    owner, source = question_task()
    storage = get_storage()
    selected = _create_problem_selection(owner_id=owner, task_id=source, storage=storage)
    workflow_repository.update_operation(selected.job.id, owner_id=owner, expected_attempt=1, status="done")
    workflow_repository.update_workflow(source, owner_id=owner, active_job_id=None, active_operation=None,
                                        presentation_status="problems_ready")
    linked = reuse(owner, source)
    task_facade.delete_task(task_id=source, owner_id=owner)
    await _finish_task_delete(_task_delete_worker(), source)
    assert source_files.read_source_file_content(task_id=linked, owner_id=owner, storage=storage,
                                                file_id=selected.stored.id).content == PDF
    from backend.db.source_storage_repository import replacement_source_file_ids
    assert replacement_source_file_ids(assignment_id=linked, owner_id=owner, operation_id=None,
                                       family="problem") == (selected.stored.id,)
    task_facade.delete_task(task_id=linked, owner_id=owner)
    await _finish_task_delete(_task_delete_worker(), linked)
    assert selected.stored.storage_key not in storage.list_keys("assignments/" + source + "/")


def test_grading_preserves_peer_original_and_frozen_question_basis(monkeypatch):
    from backend.tests.test_grading_source_readiness import _seed_legacy_structured_case
    from backend.tests.test_task_grading_retry import Registry, finish, start
    from backend.services import grading_runs
    from backend.db import source_outcome_repository
    seeded = _seed_legacy_structured_case(question_count=2)
    source, owner = seeded["assignment_id"], seeded["owner_id"]
    monkeypatch.setattr(grading_runs, "_registry_for", lambda _owner: Registry())
    monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", False)
    storage = get_storage()
    selected = _create_problem_selection(owner_id=owner, task_id=source, storage=storage)
    workflow_repository.update_operation(selected.job.id, owner_id=owner, expected_attempt=1, status="done")
    workflow_repository.update_workflow(source, owner_id=owner, active_job_id=None, active_operation=None,
                                        presentation_status="submissions_ready")
    source_outcome_repository.record_outcome(source_id=selected.source.id, owner_id=owner,
        expected_attempt=selected.source.attempt, status="parsed", student_candidate=None, matched_answer_count=0,
        unknown_question_ids=[], stable_error_code=None, failure_phase=None, retryable=False)
    linked = reuse(owner, source)
    assert task(owner, linked)["linked_questions_locked"] is True
    run = start((source, owner), "grade-with-linked-files")
    finish((source, owner), run["job_id"], monkeypatch, failed=())
    preview = source_files.read_source_file_content(task_id=linked, owner_id=owner, storage=storage,
                                                    file_id=selected.stored.id)
    assert preview.content == PDF
    with pytest.raises(DomainError) as locked:
        task_facade.update_problem(task_id=linked, owner_id=owner, q_id="q1", patch={"number": "changed"})
    assert locked.value.code == "linked_questions_locked"
    assert file_repository.get_file(file_id=selected.stored.id, owner_id=owner).assignment_id == linked
    later = reuse(owner, source)
    assert task(owner, later)["linked_questions_locked"]
    assert source_files.read_source_file_content(task_id=later, owner_id=owner, storage=storage,
                                                file_id=selected.stored.id).content == PDF


def test_concurrent_peer_edits_publish_one_consistent_basis():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    owner, first = question_task()
    second = reuse(owner, first)
    revisions = {member: task(owner, member)["workflow_revision"] for member in (first, second)}
    barrier = Barrier(2)

    def edit(member, number):
        barrier.wait(timeout=5)
        try:
            task_facade.update_problem(task_id=member, owner_id=owner, q_id="q1",
                patch={"number": number}, expected_revision=revisions[member])
        except DomainError as exc:
            return exc.code
        return "saved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(edit, [first, second], ["A", "B"]))
    assert sorted(results) == ["saved", "stale_revision"]
    assert task(owner, first)["problem_data"] == task(owner, second)["problem_data"]
