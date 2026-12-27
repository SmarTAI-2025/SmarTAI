import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.api import student_work
from backend.api.collections import publish
from backend.db import source_storage_repository, workflow_repository as workflows
from backend.db.models import CollectionMember, StoredFileRecord, UserRecord
from backend.db.session import session_scope
from backend.main import app
from backend.services import collection_view, grading_input_security, grading_runs, submission_uploads, task_facade
from backend.services.workflow_worker import LeasedOperation
from backend.tests.test_task_background_workflows import _Registry
from backend.tests.test_task_collection import client, prepared
from backend.tests.test_task_grading_retry import finish

root = "/tasks/student-work"


class Registry(_Registry):
    def select(self, *args, **kwargs):
        return self

    def count(self):
        return 1

    def is_shared(self, provider_id):
        return True


@pytest.fixture
def group(monkeypatch):
    owner, task, revision = prepared()
    with session_scope() as session:
        for sid in ("first", "second", "third"):
            session.add(UserRecord(id=sid, username=sid, email=sid+"@example.edu", role="student",
                password_hash="disabled", real_name=sid if sid != "third" else None, student_number=sid))
    credentials = []
    monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", False)
    monkeypatch.setattr(grading_runs, "_registry_for", lambda who: credentials.append(who) or Registry())
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda who: credentials.append(who) or Registry())
    monkeypatch.setattr(grading_input_security, "provider_configuration_fingerprint", lambda **kw: kw["owner_id"])
    collection = publish(task, owner, revision, "teacher-route", ["first@example.edu"])
    monkeypatch.setattr(student_work, "stage_provider_configuration_fingerprint", lambda **kw: kw["owner_id"])
    async def fake(sources, problems, **kwargs):
        assert not {"criterion", "test_cases", "reference_answer"}.intersection(problems["q1"])
        return [SimpleNamespace(student={"stu_ans": [{"q_id": "q1", "content": "My solution"}]},
            unknown_question_ids=[])]
    async def parse(sources, problems, provider, **kwargs):
        return await fake(sources, problems, **kwargs)
    monkeypatch.setattr(submission_uploads, "parse_student_answer_sources", parse)
    app.dependency_overrides[student_work.get_scoped_expert_registry] = Registry
    try:
        yield owner, task, dict(code=collection["code"]), credentials
    finally:
        app.dependency_overrides.pop(student_work.get_scoped_expert_registry)


def upload(api, path, body=b"my solution", revision=0):
    return api.post(path + "/upload", data=dict(revision=revision, provider_id="test-provider"),
        files={"file": ("answer.txt", body, "text/plain")})


def recognize(owner, task, sid):
    with session_scope() as session:
        op = session.get(CollectionMember, (task, sid+"@example.edu")).recognition_id
    claim = workflows.claim_operation(op, owner_id=owner, worker_id="test", lease_seconds=120)
    asyncio.run(student_work.run_student_recognition(LeasedOperation(claim, worker_id="test", lease_seconds=120)))


def test_roster_reads_current_profile_and_storage_is_account_scoped(group):
    owner, task, code, _ = group
    with session_scope() as session:
        student = session.get(UserRecord, "first")
        student.real_name = student.student_number = None
    teacher = client(owner)
    api = client("first", "student")
    usage = "/tasks/source-storage/usage"
    path = root + "/" + task

    def roster_row():
        row, = teacher.get(f"/tasks/{task}/collection").json()["rows"]
        return row["name"], row["number"]

    assert roster_row() == ("first", "first@example.edu")
    assert api.post(root + "/join", json=code).status_code == 409
    profile = {"real_name": "Test Student", "student_number": "00123"}
    assert api.put("/auth/student-identity", json=profile).is_success
    assert roster_row() == ("Test Student", "00123")
    assert api.put("/auth/student-identity", json={**profile, "student_number": "42"}).status_code == 409
    assert api.post(root + "/join", json=code).is_success
    assert api.get(usage).json()["used_bytes"] == 0
    teacher_bytes = teacher.get(usage).json()["used_bytes"]
    assert upload(api, path).status_code == 202
    recognize(owner, task, "first")
    assert api.get(usage).json()["used_bytes"] == len(b"my solution")
    assert teacher.get(usage).json()["used_bytes"] == teacher_bytes
    assert client("second", "student").get(usage).json()["used_bytes"] == 0
    assert api.get("/tasks/" + task).status_code == 403
    assert roster_row() == ("Test Student", "00123")


def test_visibility_upload_and_personal_grading(group, monkeypatch):
    owner, task, code, credentials = group
    path = root + "/" + task
    third = client("third", "student")
    assert third.get(path).status_code == 404
    assert client(owner).post(root + "/join", json=code).status_code == 403
    assert third.post(root + "/join", json=code).status_code == 409
    with session_scope() as session:
        session.get(UserRecord, "third").real_name = "Third"
    assert third.post(root + "/join", json=code).status_code == 200
    runs = []
    for sid in ("first", "second"):
        api = client(sid, "student")
        assert api.post(root + "/lookup", json=code).json()["name"] == "Assignment"
        assert api.get(path).status_code == 404
        assert api.post(root + "/join", json=code).is_success
        assert api.get("/tasks/" + task).status_code == 403
        response = upload(api, path)
        assert response.status_code == 202, response.text
        assert upload(api, path).status_code == 409
        recognize(owner, task, sid)
        data = api.get(path).json()
        assert "test_cases" not in data["questions"][0]
        row, = data["rows"]
        assert not row["late"]
        assert row["id"] == sid and row["guest"] == (sid != "first")
        file = path + "/files/" + row["original_id"]
        assert third.get(file).status_code == 404
        assert api.get(file).content == b"my solution"
        assert source_storage_repository.source_quota_usage(sid).used_bytes == len(b"my solution")
        assert client(owner).delete("/tasks/source-storage/originals/" + row["original_id"]).status_code == 404
        assert row["answers"][0]["content"] == "My solution"
        patch = {"revision": row["revision"], "content": sid+"-corrected"}
        changed = api.put(path + "/answers/q1", json=patch)
        assert changed.is_success, changed.text
        assert api.put(path + "/answers/q1", json=patch).status_code == 409
        version = api.get(path).json()["rows"][0]["revision"]
        start = api.post(path + "/grade", json=dict(revision=version))
        assert start.is_success, start.text
        assert upload(api, path, revision=version+1).status_code == 409
        assert api.put(path + "/answers/q1", json={**patch, "revision": version+1}).status_code == 409
        with session_scope() as session:
            runs.append(session.get(CollectionMember, (task, sid+"@example.edu")).run_id)
    assert len(set(runs)) == 2
    from backend.db.models import GradingRunRecord as G
    with session_scope() as session:
        states = [(g.id, g.status, g.lease_owner, g.collection_student) for g in session.scalars(select(G))]
        assert [g[0] for g in states]==runs and all(g[1]=="queued" and not g[2] for g in states), (states, runs)
    for sid, run in zip(("first", "second"), runs):
        call = finish((task, owner), run, monkeypatch, failed=())
        assert list(call["student_store"]) == [sid]
        row, = client(sid, "student").get(path).json()["rows"]
        mark, = row["results"]
        assert mark["score"] == 8
        assert "result_id" not in mark and mark["expert_results"] == [] and mark["logs"] is None
        assert "teacher-route" not in client(sid, "student").get(path).text
    assert credentials == ["first", "second", owner, owner]
    with session_scope() as session:
        assert len(session.scalars(select(StoredFileRecord).where(StoredFileRecord.kind=="student_original")).all()) == 2
    assert len(collection_view.workspace(task, owner)["rows"]) == 3


@pytest.mark.parametrize("prepared_visible,original_visible", [(False, False), (True, False), (False, True), (True, True)])
def test_public_materials_are_allowlisted(group, prepared_visible, original_visible):
    from backend.db.models import AssignmentQuestionRecord, TaskCollection
    from backend.storage import get_storage
    from backend.tests.test_task_source_files import _create_problem_selection
    owner, task, code, _ = group
    api = client("first", "student")
    path = root + "/" + task
    api.post(root + "/join", json=code)
    original = _create_problem_selection(owner_id=owner, task_id=task, storage=get_storage())
    refs = [original.ref]
    for role in ("rubric", "reference_answer", "programming_tests"):
        op, _ = workflows.create_operation(assignment_id=task, owner_id=owner, operation_type="problem_source",
            input_hash="typed-"+role, initial_status="preparing",
            payload={"role": role, "source_kind": "inline_text", "text": "private-"+role})
        refs.append(dict(role=role, source_kind="inline_text", source_operation_id=op.id))
    workflows.update_operation(original.job.id, owner_id=owner, expected_attempt=1, payload={"source_refs": refs})
    with session_scope() as session:
        record = session.get(TaskCollection, task)
        record.show_rubric = original_visible
        record.show_prepared_rubric = prepared_visible
        question = session.scalar(select(AssignmentQuestionRecord).where(AssignmentQuestionRecord.assignment_id == task))
        question.reference_answer = "never expose this"
        question.test_cases = [{"input": "never expose this input", "output": "never expose this output"}]
    response = api.get(path)
    assert "never expose this" not in response.text
    public = response.json()["questions"][0]
    assert bool(public["criterion"]) == prepared_visible
    assert public["material_presence"] == {"answer": True, "rubric": True, "tests": True}
    assert not {"reference_answer", "test_cases", "solution_code", "material_provenance"} & public.keys()
    files = api.get(path + "/files").json()
    assert [f["role"] for f in files] == (["problem", "rubric"] if original_visible else ["problem"])
    for ref in refs[1:]:
        download = api.get(path + "/files/inline-" + ref["source_operation_id"])
        if original_visible and ref["role"] == "rubric":
            assert download.content == b"private-rubric"
        else:
            assert download.status_code == 404


def test_replacement_uses_one_original_and_task_deletion_cascades(group, monkeypatch):
    from backend.db.models import TaskCollection, SubmissionRecord, AssignmentRecord
    from backend.storage import get_storage
    from backend.tests.test_source_cleanup import _task_delete_worker, _finish_task_delete
    owner, task, code, _ = group
    api = client("first", "student")
    path = root + "/" + task
    api.post(root + "/join", json=code)
    for body in (b"wrong", b"solution", b"solution"):
        version = api.get(path).json()["rows"][0]["revision"]
        assert upload(api, path, body, version).is_success
        recognize(owner, task, "first")
    with session_scope() as session:
        keys = session.scalars(select(StoredFileRecord.storage_key).where(
            StoredFileRecord.owner_id == "first", StoredFileRecord.kind=="student_original")).all()
    assert len(keys) == 2
    from backend.db.models import GradingRunRecord
    version = api.get(path).json()["rows"][0]["revision"]
    assert api.post(path + "/grade", json={"revision": version}).is_success
    with session_scope() as session:
        run = session.get(CollectionMember, (task, "first@example.edu")).run_id
    finish((task, owner), run, monkeypatch, failed=())
    assert api.get(path).json()["rows"][0]["total"] == 8
    assert collection_view.workspace(task, owner)["rows"][0]["total"] == 8
    assert task_facade.delete_task(task_id=task, owner_id=owner)["status"] == "deletion_pending"
    assert api.get(path).status_code == 404
    assert api.get(root + "/mine").json() == []
    async def drain():
        await _finish_task_delete(_task_delete_worker(), task)
    asyncio.run(drain())
    with session_scope() as session:
        for table in (TaskCollection, CollectionMember, SubmissionRecord, StoredFileRecord):
            assert session.scalar(select(table).where(table.assignment_id==task)) is None
        assert session.get(AssignmentRecord, task) is None
        assert session.get(GradingRunRecord, run) is None
    assert all(not get_storage().exists(key) for key in keys)
    assert source_storage_repository.source_quota_usage("first").used_bytes == 0


def test_grading_model_change_rejected_without_locking_student(group, monkeypatch):
    owner, task, code, _ = group
    api = client("first", "student")
    path = root + "/" + task
    api.post(root + "/join", json=code)
    assert upload(api, path).is_success
    recognize(owner, task, "first")
    row = api.get(path).json()["rows"][0]
    monkeypatch.setattr(grading_input_security, "provider_configuration_fingerprint", lambda **kw: "different")
    result = api.post(path + "/grade", json=dict(revision=row["revision"]))
    assert result.status_code == 409 and "collection_grading_basis_changed" in result.text
    assert not api.get(path).json()["rows"][0]["locked"]
