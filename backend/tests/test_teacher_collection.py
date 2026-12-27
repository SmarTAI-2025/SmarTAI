"""Teacher and student entry points use the same, per-student grading operation."""
import time

from sqlalchemy import select

from backend.db.models import CollectionMember, SubmissionAnswerRecord, TaskCollection
from backend.db.session import session_scope
from backend.tests.test_student_work import client, finish, group, recognize, root, upload


def submitted(group, sid):
    owner, task, code, _ = group
    api = client(sid, "student")
    path = root + "/" + task
    assert api.post(root + "/join", json=code).is_success
    assert upload(api, path).is_success
    recognize(owner, task, sid)
    return api, path


def test_teacher_can_start_before_deadlines_without_repeating_or_locking_unseen_changes(group, monkeypatch):
    owner, task, _, _ = group
    teacher = client(owner)
    url = "/tasks/" + task + "/collection"
    with session_scope() as session:
        settings = session.get(TaskCollection, task)
        settings.soft_due = time.time() + 600
        settings.hard_due = time.time() + 1200
        settings.late_factor = 0.5
    first, path = submitted(group, "first")
    second, _ = submitted(group, "second")
    versions = {r["id"]: r["revision"] for r in teacher.get(url).json()["rows"]}
    assert first.post(path+"/grade", json={"revision": versions["first"]}).is_success
    assert second.put(path+"/answers/q1", json={"revision": versions["second"], "content": "New answer"}).is_success
    assert teacher.post(url+"/grade", json=versions).json() == {"blocked": ["second"], "queued": []}
    versions["second"] += 1
    assert second.post(url+"/grade", json=versions).status_code == 403
    response = teacher.post(url+"/grade", json=versions)
    assert response.json() == {"blocked": [], "queued": ["second"]}, response.text
    assert teacher.post(url+"/grade", json=versions).json()["queued"] == []
    with session_scope() as session:
        ids = [session.get(CollectionMember, (task, sid+"@example.edu")).run_id for sid in versions]
    calls = [finish((task, owner), run, monkeypatch, failed=()) for run in ids]
    assert calls[0]["problem_store"] == calls[1]["problem_store"]
    assert [list(c["student_store"]) for c in calls] == [["first"], ["second"]]
    review = "/tasks/" + task + "/reviews/first/q1"
    patch = {"teacher_score": 9, "teacher_comment": "Complete", "confirm": True,
             "expected_workflow_revision": teacher.get(url).json()["revision"]}
    assert first.put(review, json=patch).status_code == 403
    updated = teacher.put(review, json=patch)
    assert updated.is_success, updated.text
    result = first.get(path).json()["rows"][0]
    assert result["results"][0]["teacher_comment"] == "Complete"
    assert result["total"] == 9
    assert second.get(path).json()["rows"][0]["total"] == 8


def test_grace_only_for_blocked_work_keeps_time_and_cannot_replace_file(group, monkeypatch):
    owner, task, _, _ = group
    teacher = client(owner)
    url = "/tasks/" + task + "/collection"
    with session_scope() as session:
        settings = session.get(TaskCollection, task)
        settings.soft_due = time.time() - 100
        settings.late_factor = 0.5
    api, path = submitted(group, "first")
    def row():
        return api.get(path).json()["rows"][0]
    assert row()["can_edit"]
    with session_scope() as session:
        session.get(TaskCollection, task).hard_due = time.time() - 1
    locked = row()
    assert locked["locked"] and not locked["can_edit"]
    version = locked["revision"]
    assert api.put(path+"/answers/q1", json=dict(revision=version, content="try")).status_code == 409
    grant = {"until": (int(time.time()) // 60 + 10) * 60, "revision": version}
    assert teacher.post(url+"/first/review", data=grant).status_code == 409
    with session_scope() as session:
        session.scalar(select(SubmissionAnswerRecord)).flag = ["recognition_failed"]
    assert teacher.post(url+"/grade", json={"first": version}).json()["blocked"] == ["first"]
    allowed = teacher.post(url+"/first/review", data=grant)
    assert allowed.is_success, allowed.text
    assert row()["can_edit"]
    assert upload(api, path, revision=version+1).status_code == 409
    assert api.put(path+"/answers/q1", json=dict(revision=version+1, content="fixed")).is_success
    assert row()["submitted"] == locked["submitted"]
    assert api.post(path+"/grade", json=dict(revision=row()["revision"])).is_success
    with session_scope() as session:
        run = session.get(CollectionMember, (task, "first@example.edu")).run_id
    finish((task, owner), run, monkeypatch, failed=())
    graded = row()
    assert graded["total"] == graded["cap"] == 5
    assert graded["raw_total"] == graded["results"][0]["score"] == 8

