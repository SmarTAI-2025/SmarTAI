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
    assert teacher.post(path + "/confirm", json={"revision": revision}).status_code == 403
    assert first.post(path + "/confirm", json={"revision": revision - 1}).status_code == 409
    for _ in range(2):
        assert first.post(path + "/confirm", json={"revision": revision}).json() == {"status": "confirmed"}
    row = first.get(path).json()["rows"][0]
    assert row["confirmed"] and not row["needs_confirmation"] and not row["grading"]
    assert not credentials and row["submitted"] == work["rows"][0]["submitted"]
    assert teacher.post(grade, json={"first": revision}).json()["queued"] == ["first"]
    assert teacher.post(grade, json={"first": revision}).json()["queued"] == []
    assert first.post(path + "/confirm", json={"revision": revision}).status_code == 409


def test_no_deadline_requires_current_confirmation_after_edits_and_replacements(group, monkeypatch):
    owner, task, _, _ = group
    with session_scope() as session:
        session.get(TaskCollection, task).allow_student_grading = False
    api, path = submitted(group, "first")
    teacher = client(owner)
    grade = f"/tasks/{task}/collection/grade"

    def row():
        return api.get(path).json()["rows"][0]

    for replace in (False, True):
        previous = row()
        version = previous["revision"]
        assert previous["needs_confirmation"] and not previous["confirmed"]
        assert teacher.post(grade, json={"first": version}).json()["blocked"] == ["first"]
        assert api.post(path + "/confirm", json={"revision": version}).is_success
        assert row()["can_edit"] and row()["confirmed"]
        if replace:
            assert upload(api, path, body=b"new file", revision=version).is_success
            recognize(owner, task, "first")
        else:
            assert api.put(path + "/answers/q1", json={"revision": version, "content": "updated"}).is_success
        assert teacher.post(grade, json={"first": version}).json()["blocked"] == ["first"]
        assert api.post(path + "/confirm", json={"revision": version}).status_code == 409
    current = row()
    assert current["needs_confirmation"] and not current["confirmed"]
    version = current["revision"]
    assert api.post(path + "/confirm", json={"revision": version}).is_success
    assert teacher.post(grade, json={"first": version}).json()["queued"] == ["first"]
    assert not row()["can_edit"]
    with session_scope() as session:
        run = session.get(CollectionMember, (task, "first@example.edu")).run_id
    finish((task, owner), run, monkeypatch, failed=())
    assert row()["results"][0]["score"] == 8


def test_unconfirmed_work_requires_finished_recognition_and_no_red_issues_even_after_close(group):
    owner, task, code, _ = group
    with session_scope() as session:
        session.get(TaskCollection, task).allow_student_grading = False
    first, path = submitted(group, "first")
    second = client("second", "student")
    assert second.post(root + "/join", json=code).is_success
    assert upload(second, path).is_success
    with session_scope() as session:
        session.get(TaskCollection, task).hard_due = time.time() - 1
        session.scalar(select(SubmissionAnswerRecord)).flag = ["recognition_failed"]
    versions = {}
    for sid, api in (("first", first), ("second", second)):
        versions[sid] = api.get(path).json()["rows"][0]["revision"]
        assert api.post(path + "/confirm", json={"revision": versions[sid]}).status_code == 409
    teacher = client(owner)
    grade = f"/tasks/{task}/collection/grade"
    assert teacher.post(grade, json=versions).json() == {"blocked": ["first", "second"], "queued": []}
    recognize(owner, task, "second")
    versions["second"] = second.get(path).json()["rows"][0]["revision"]
    assert teacher.post(grade, json=versions).json() == {"blocked": ["first"], "queued": ["second"]}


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
    assert first.post(path+"/confirm", json={"revision": versions["first"]}).status_code == 409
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
    from backend.analytics.ask_workspace import load_snapshot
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
    results = client(owner).get(f"/tasks/{task}/result").json()["results"]
    assert {r["student_id"]: r["student_number"] for r in results} == {f"pupil{i}": str(i) for i in range(6)}
    snapshot = load_snapshot(task, owner)
    people = {r["student_id"]: r for r in snapshot.tables["students"]}
    for row in rows:
        person = people[row["id"]]
        assert person["student_name"] == "Pupil(旁听)" and person["student_number"] == row["number"]
        assert person["total_score"] == row["total"]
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


def test_only_teacher_retries_current_failed_run_and_keeps_student_locked(group, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from backend.db import grading_repository as grading
    from backend.db.models import GradingRunRecord
    from backend.services import grading_input_security

    owner, task, _, _ = group
    teacher = client(owner)
    url = "/tasks/" + task + "/collection"
    pupil, path = submitted(group, "first")

    def row():
        return pupil.get(path).json()["rows"][0]

    def current():
        with session_scope() as session:
            return session.get(CollectionMember, (task, "first@example.edu")).run_id

    def fail():
        run = current()
        grading.claim_lease(run, worker_id="test", lease_seconds=60)
        grading.mark_failed(run, worker_id="test", error_message="provider_submit_uncertain")

    before = row()
    assert pupil.post(path + "/grade", json={"revision": before["revision"]}).is_success
    fail()
    body = {"revisions": {"first": row()["revision"]}, "acknowledge_cost": True}
    assert pupil.post(url + "/retry", json=body).status_code == 403
    assert teacher.post(url + "/retry", json=dict(body, acknowledge_cost=False)).status_code == 409
    assert teacher.post(url + "/retry", json={"revisions": body["revisions"]}).status_code == 422
    assert teacher.post(url + "/grade", json=body["revisions"]).json()["queued"] == []
    with monkeypatch.context() as patch:
        patch.setattr(grading_input_security, "provider_configuration_fingerprint", lambda **kw: "different")
        assert teacher.post(url + "/retry", json=body).status_code == 409
    gate = Barrier(3)

    def retry(_):
        gate.wait(timeout=10)
        return client(owner).post(url + "/retry", json=body)

    with ThreadPoolExecutor(max_workers=3) as pool:
        replies = list(pool.map(retry, range(3)))
    assert all(r.is_success or r.status_code == 409 for r in replies), [r.text for r in replies]
    with session_scope() as session:
        runs = session.scalars(select(GradingRunRecord).where(GradingRunRecord.assignment_id == task)).all()
        assert sorted(r.status for r in runs) == ["failed", "queued"]
    fail()
    # A second tab's previous confirmation cannot retry a newer failure.
    assert teacher.post(url + "/retry", json=body).json()["queued"] == []
    failed = row()
    assert failed["grading"] == "failed" and failed["locked"] and not failed["can_edit"]
    assert upload(pupil, path, revision=failed["revision"]).status_code == 409
    body["revisions"]["first"] = failed["revision"]
    assert teacher.post(url + "/retry", json=body).json()["queued"] == ["first"]
    finish((task, owner), current(), monkeypatch, failed=())
    success = row()
    assert success["total"] == 8 and success["submitted"] == before["submitted"]
    body["revisions"]["first"] = success["revision"]
    assert teacher.post(url + "/retry", json=body).json()["queued"] == []


def test_partial_failure_reuses_other_grades_and_teacher_review(request, monkeypatch):
    from backend.tests.rubric_fixtures import add_reviewed_question
    from backend.tests import test_student_work
    from backend.services import submission_uploads

    prepared = test_student_work.prepared

    def with_two_questions():
        owner, task, revision = prepared()
        criterion = "Award up to 10 points."
        add_reviewed_question(task, teacher_id=owner, q_id="q2", order_index=1, number="2",
            type="concept", stem="Second", criterion=criterion, max_score=10)
        return owner, task, revision

    monkeypatch.setattr(test_student_work, "prepared", with_two_questions)
    group = request.getfixturevalue("group")
    owner, task, _, _ = group
    parse = submission_uploads.parse_student_answer_sources

    async def recognize_two(*args, **kwargs):
        items = await parse(*args, **kwargs)
        items[0].student["stu_ans"].append({"q_id": "q2", "content": "Second solution"})
        return items

    monkeypatch.setattr(submission_uploads, "parse_student_answer_sources", recognize_two)
    pupil, path = submitted(group, "first")
    teacher = client(owner)
    url = "/tasks/" + task + "/collection"

    def finish_run(failed):
        with session_scope() as session:
            run = session.get(CollectionMember, (task, "first@example.edu")).run_id
        return finish((task, owner), run, monkeypatch, failed=failed)

    row = pupil.get(path).json()["rows"][0]
    assert teacher.post(url + "/grade", json={"first": row["revision"]}).json()["queued"] == ["first"]
    original = finish_run(("q2",))
    workspace = teacher.get(url).json()
    assert workspace["rows"][0]["grading"] == "partial_failed"
    patch = {"teacher_score": 9, "teacher_comment": "Saved", "confirm": True,
             "expected_workflow_revision": workspace["revision"]}
    assert teacher.put("/tasks/" + task + "/reviews/first/q1", json=patch).is_success
    version = {"first": workspace["rows"][0]["revision"]}
    retried = teacher.post(url + "/retry", json={"revisions": version, "acknowledge_cost": True})
    assert retried.is_success and retried.json()["queued"] == ["first"], retried.text
    retry = finish_run(())
    assert retry["question_ids_by_student"] == {"first": {"q2"}}
    for key in ("student_store", "problem_store", "grading_setup"):
        assert original[key] == retry[key]
    restored = pupil.get(path).json()["rows"][0]
    assert restored["total"] == 17 and restored["results"][0]["teacher_comment"] == "Saved"
