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


def test_teacher_only_rejects_direct_student_grading_and_allows_batch_before_close(group):
    owner, task, _, credentials = group
    with session_scope() as session:
        settings = session.get(TaskCollection, task)
        settings.allow_student_grading = False
        settings.hard_due = time.time() + 1200
    first, path = submitted(group, "first")
    work = first.get(path).json()
    assert work["task"]["allow_student_grading"] is False
    revision = work["rows"][0]["revision"]
    credentials.clear()
    denied = first.post(path + "/grade", json={"revision": revision})
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "teacher_grading_required"
    assert not credentials
    assert first.get(path).json()["rows"][0]["grading"] is None
    teacher = client(owner)
    grade = f"/tasks/{task}/collection/grade"
    assert teacher.post(grade, json={"first": revision}).json()["blocked"] == ["first"]
    with session_scope() as session:
        session.get(CollectionMember, (task, "first@example.edu")).confirmed_revision = revision
    assert teacher.post(grade, json={"first": revision}).json()["queued"] == ["first"]
    assert teacher.post(grade, json={"first": revision}).json()["queued"] == []


def test_soft_deadline_includes_both_on_time_and_new_late_work_without_confirmation(group):
    owner, task, _, _ = group
    with session_scope() as session:
        settings = session.get(TaskCollection, task)
        settings.allow_student_grading = False
        settings.soft_due, settings.hard_due = time.time() + 300, time.time() + 600
    first, path = submitted(group, "first")
    assert first.get(path).json()["rows"][0]["needs_confirmation"]
    with session_scope() as session:
        session.get(CollectionMember, (task, "first@example.edu")).uploaded_at = time.time() - 120
        session.get(TaskCollection, task).soft_due = time.time() - 60
    second, _ = submitted(group, "second")
    assert first.get(path).json()["rows"][0]["locked"]
    late = second.get(path).json()["rows"][0]
    assert late["late"] and late["can_edit"] and not late["needs_confirmation"]
    teacher = client(owner)
    url = f"/tasks/{task}/collection"
    versions = {r["id"]: r["revision"] for r in teacher.get(url).json()["rows"]}
    assert teacher.post(url + "/grade", json=versions).json()["queued"] == ["first", "second"]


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
    record = teacher.get(url).json()["rows"][0]["results"][0]
    cases = url + "/result/" + record["result_id"] + "/programming-cases"
    assert teacher.get(cases).json() == {"programming_judge": None}
    assert first.get(cases).status_code == 403
    assert teacher.get(url + "/result/unknown/programming-cases").status_code == 404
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


def test_teacher_refresh_keeps_queries_bounded_and_respects_individual_caps(group, monkeypatch):
    from sqlalchemy import event
    from backend.db.models import UserRecord
    from backend.services import collection_view

    owner, task, _, _ = group
    with session_scope() as session:
        engine = session.get_bind()
        settings = session.get(TaskCollection, task)
        settings.soft_due = time.time() - 60
        settings.late_factor = .8
        for i in range(6):
            sid = f"pupil{i}"
            session.add(UserRecord(id=sid, username=sid, email=sid + "@example.edu", role="student",
                                   password_hash="disabled", real_name="Pupil", student_number=str(i)))

    def refresh():
        queries = []
        def track(*args):
            queries.append(args[2])
        event.listen(engine, "before_cursor_execute", track)
        try:
            rows = collection_view.workspace(task, owner)["rows"]
            return [r for r in rows if r["grading"]], len(queries)
        finally:
            event.remove(engine, "before_cursor_execute", track)

    for i in range(6):
        sid = f"pupil{i}"
        api, path = submitted(group, sid)
        row, = api.get(path).json()["rows"]
        assert api.post(path + "/grade", json={"revision": row["revision"]}).is_success
        with session_scope() as session:
            run = session.get(CollectionMember, (task, sid+"@example.edu")).run_id
        finish((task, owner), run, monkeypatch, failed=(), score=7 if i % 2 else 9)
        if i == 0:
            _, baseline = refresh()

    rows, queries = refresh()
    assert len(rows) == 6
    for i, row in enumerate(rows):
        assert row["late"] and row["guest"] and row["number"] == str(i)
        assert row["results"][0]["score"] == (7 if i % 2 else 9)
        assert row["total"] == (7 if i % 2 else 8)
        assert row["answers"][0]["content"] == "My solution"
    assert queries <= baseline + 2, (baseline, queries)
    student = client("pupil2", "student").get(root + "/" + task).json()
    only, = student["rows"]
    assert only["id"] == "pupil2" and only["total"] == 8
    assert only["answers"] == rows[2]["answers"]

def test_concurrent_teacher_and_student_clicks_share_one_grade(group):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from backend.db.models import GradingRunRecord

    owner, task, _, _ = group
    api, path = submitted(group, "first")
    version = api.get(path).json()["rows"][0]["revision"]
    teacher_path = "/tasks/" + task + "/collection/grade"
    gate = Barrier(4)

    def start(index):
        gate.wait(timeout=10)
        if index % 2:
            return client(owner).post(teacher_path, json={"first": version})
        return client("first", "student").post(path + "/grade", json={"revision": version})

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(start, range(4)))
    assert all(r.is_success or r.status_code == 409 for r in responses), [r.text for r in responses]
    with session_scope() as session:
        run, = session.scalars(select(GradingRunRecord).where(GradingRunRecord.assignment_id == task)).all()
        member = session.get(CollectionMember, (task, "first@example.edu"))
        assert (run.teacher_id, run.collection_student, run.status) == (owner, "first", "queued")
        assert member.run_id == run.id and member.revision == version + 1
    assert client(owner).post(teacher_path, json={"first": version}).json()["queued"] == []
    assert api.get(path).json()["rows"][0]["locked"]
