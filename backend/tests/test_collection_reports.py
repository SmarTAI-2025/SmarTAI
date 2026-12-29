import csv
import io

from backend.db.models import CollectionMember, TaskCollection
from backend.db.session import session_scope
from backend.tests.test_student_work import client, finish, group
from backend.tests.test_teacher_collection import submitted


def test_collection_versions_follow_eligible_work_without_releasing_the_class(group, monkeypatch):
    owner, task, *_ = group
    teacher = client(owner)
    base = "/tasks/" + task
    url = base + "/artifacts"

    def state():
        return teacher.get(base + "/finalization").json()

    def generate(version, revision):
        response = teacher.post(url + "/generate", json={"expected_workflow_revision": revision})
        assert response.is_success, response.text
        result = response.json()
        assert result["final_result_version"] == version
        assert not result["final_result_dirty"]
        return result["unchanged"]

    def scores(version):
        response = teacher.get(f"{url}/{version}/grades_csv")
        assert response.is_success, response.text
        return list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))[1:]

    def grade(sid, failed=()):
        actor, path = submitted(group, sid)
        revision = actor.get(path).json()["rows"][0]["revision"]
        assert actor.post(path+"/grade", json={"revision": revision}).is_success
        with session_scope() as session:
            run = session.get(CollectionMember, (task, sid + "@example.edu")).run_id
        finish((task, owner), run, monkeypatch, failed=failed)
        return actor

    assert not state()["ready_for_confirmation"]
    grade("second", failed=("q1",))
    assert not state()["ready_for_confirmation"]
    first = grade("first")
    current = state()
    assert current["ready_for_confirmation"]
    assert not generate(1, current["workflow_revision"])
    assert generate(1, current["workflow_revision"])
    first_csv = scores(1)
    assert len(first_csv) == 1 and first_csv[0][2] == "8"
    assert first.get(url + "/1/grades_csv").status_code == 403
    with session_scope() as session:
        settings = session.get(TaskCollection, task)
        settings.soft_due = session.get(CollectionMember, (task, "first@example.edu")).submitted_at + .001
        settings.late_factor = .5
    with session_scope() as session:
        from backend.db.models import UserRecord
        session.get(UserRecord, "third").real_name = "Late"
    grade("third")
    current = state()
    assert current["final_result_dirty"]
    assert not generate(2, current["workflow_revision"])
    assert scores(1) == first_csv
    assert [row[2] for row in scores(2)] == ["8", "5"]
    assert scores(2)[1][5] == "8"
    patch = {"teacher_score": 9, "teacher_comment": "Revised", "confirm": True,
             "expected_workflow_revision": state()["workflow_revision"]}
    updated = teacher.put(base + "/reviews/first/q1", json=patch)
    assert updated.is_success, updated.text
    assert state()["final_result_dirty"]
    assert not generate(3, state()["workflow_revision"])
    assert scores(3)[0][2] == "9"
    assert scores(2)[0][2] == "8"
    assert scores(1) == first_csv
    for artifact in ["bundle", "published_answers_md", "published_answers_tex", "learning_report_md"]:
        assert teacher.get(f"{url}/1/{artifact}").is_success
