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
    collection = publish(task, owner, revision, "teacher-route", ["first@example.edu"])
    credentials = []
    monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", False)
    monkeypatch.setattr(grading_runs, "_registry_for", lambda who: Registry())
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda who: credentials.append(who) or Registry())
    monkeypatch.setattr(grading_input_security, "provider_configuration_fingerprint", lambda **kw: kw["owner_id"])
    monkeypatch.setattr(student_work, "stage_provider_configuration_fingerprint", lambda **kw: kw["owner_id"])
    async def fake(sources, problems, **kwargs):
        assert "test_cases" not in problems["q1"]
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


def test_visibility_upload_and_personal_grading(group, monkeypatch):
    owner, task, code, credentials = group
    path = root + "/" + task
    third = client("third", "student")
    assert third.get(path).status_code == 404
    assert client(owner).post(root + "/join", json=code).status_code == 403
    assert third.post(root + "/join", json=code).status_code == 200
    assert upload(third, path).status_code == 409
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
        start = api.post(path + "/grade", json=dict(revision=version, provider_id="test-provider"))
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
        assert row["results"][0]["score"] == 8
    assert credentials == ["first", "second", "first", "second"]
    with session_scope() as session:
        assert len(session.scalars(select(StoredFileRecord).where(StoredFileRecord.kind=="student_original")).all()) == 2
    assert len(collection_view.workspace(task, owner)["rows"]) == 3
