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
    collection = publish(task, owner, revision, "teacher-route", ["first@example.edu"], allow_student_grading=True)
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
        pending = api.get(path).json()["progress"]
        assert pending["phase"] == "pending" and pending["total_students"] == 1
        assert pending["messages"][0]["message"] == "activity_queued"
        assert not third.get(path).json()["progress"]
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
        source = sid + r" **bound** $n \ge n_0$, $\frac{|f(n)|}{|g(n)|} \le C$"
        patch = {"revision": row["revision"], "content": source}
        changed = api.put(path + "/answers/q1", json=patch)
        assert changed.is_success, changed.text
        assert api.put(path + "/answers/q1", json=patch).status_code == 409
        saved = api.get(path).json()["rows"][0]
        assert saved["answers"][0]["content"] == source
        version = saved["revision"]
        start = api.post(path + "/grade", json=dict(revision=version))
        assert start.is_success, start.text
        progress = api.get(path).json()["progress"]
        assert progress["phase"] == "grading" and progress["total_students"] == 1
        assert not progress["messages"] and not progress["active"]
        assert "run_id" not in progress and "provider_id" not in progress
        assert not collection_view.workspace(task, owner)["progress"]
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
@pytest.mark.parametrize("reuse_materials", [False, True])
def test_public_materials_are_allowlisted(group, prepared_visible, original_visible, reuse_materials):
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
    if reuse_materials:
        from backend.tests.test_linked_questions import reuse
        workflows.update_operation(original.job.id, owner_id=owner, expected_attempt=1, status="done")
        workflows.update_workflow(task, owner_id=owner, active_job_id=None, active_operation=None,
                                  presentation_status="problems_ready")
        reuse(owner, task)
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


@pytest.mark.parametrize("prepared_visible,original_visible", [(False, False), (True, False), (False, True), (True, True)])
def test_graded_rubric_is_independent_of_question_visibility(group, monkeypatch, prepared_visible, original_visible):
    from backend.db.models import TaskCollection
    owner, task, code, _ = group
    with session_scope() as session:
        settings = session.get(TaskCollection, task)
        settings.show_prepared_rubric, settings.show_rubric = prepared_visible, original_visible
    path = root + "/" + task
    api = client("first", "student")
    assert api.post(root + "/join", json=code).is_success
    assert upload(api, path).is_success
    recognize(owner, task, "first")
    version = api.get(path).json()["rows"][0]["revision"]
    assert api.post(path + "/grade", json={"revision": version}).is_success
    assert "review_criterion" not in api.get(path).text
    with session_scope() as session:
        run = session.get(CollectionMember, (task, "first@example.edu")).run_id
    finish((task, owner), run, monkeypatch, failed=())
    graded = api.get(path).json()
    question, = graded["questions"]
    mark, = graded["rows"][0]["results"]
    assert bool(question["criterion"]) == prepared_visible
    criterion = collection_view.workspace(task, owner)["questions"][0]["criterion"]
    assert criterion and (mark.get("review_criterion") or question["criterion"]) == criterion
    assert "reference_answer" not in question and "reference_answer" not in mark


@pytest.mark.parametrize("self_grading", [False, True])
def test_only_own_finished_review_can_open_test_cases_and_cited_original(group, monkeypatch, self_grading):
    from backend.db.models import GradeResultRecord, KnowledgeChunkRecord, GradingRunRecord, TaskCollection
    from backend.tests.test_knowledge_retrieval_versions import document
    owner, task, code, _ = group
    with session_scope() as session:
        session.get(TaskCollection, task).allow_student_grading = self_grading
    path = root + "/" + task
    first, second = (client(sid, "student") for sid in ("first", "second"))
    for api, sid in ((first, "first"), (second, "second")):
        assert api.post(root + "/join", json=code).is_success
        assert upload(api, path).is_success
        recognize(owner, task, sid)
        version = api.get(path).json()["rows"][0]["revision"]
        if self_grading:
            assert api.post(path + "/grade", json={"revision": version}).is_success
        else:
            assert api.post(path + "/confirm", json={"revision": version}).is_success
            assert not api.get(path).json()["rows"][0]["results"]
            response = client(owner).post(f"/tasks/{task}/collection/grade", json={sid: version})
            assert response.json()["queued"] == [sid]
        with session_scope() as session:
            run = session.get(CollectionMember, (task, sid+"@example.edu")).run_id
        finish((task, owner), run, monkeypatch, failed=())
    doc = document(owner, ["Cited course text"])
    other = document(owner, ["Unrelated course text"], name="private.txt")
    with session_scope() as session:
        chunk = session.scalar(select(KnowledgeChunkRecord).where(KnowledgeChunkRecord.document_id == doc.id))
        unrelated = session.scalar(select(KnowledgeChunkRecord.id).where(KnowledgeChunkRecord.document_id == other.id))
        ref = dict(document_id=doc.id, content_version=chunk.content_version, source_sha256=doc.sha256,
                   chunk_id=chunk.id, citation_id="kb:"+chunk.id, original_name=doc.original_name)
        record = session.scalar(select(GradeResultRecord).where(GradeResultRecord.student_id == "second"))
        result_id = record.id
        step = dict(step_no=1, desc="Scoring step", score=8, is_correct=True, trace="private-trace")
        record.ai_steps = [step]
        record.ai_expert_results = [dict(provider="Expert", provider_id="model", score=8, max_score=10,
            steps=[step], comment="Second student only", knowledge_citations=[ref], raw_output="private-output",
            programming_evidence=dict(evidence_id="private-receipt", execution_status="executed"))]
    data = second.get(path)
    assert all(secret not in data.text for secret in ("private-output", "private-trace", "private-receipt"))
    mark, = data.json()["rows"][0]["results"]
    expert, = mark["expert_results"]
    assert mark["steps"] == expert["steps"] and mark["steps"][0]["desc"] == "Scoring step"
    assert expert["provider_id"] == mark["primary_provider_id"] != "model"
    assert expert["knowledge_citations"][0]["chunk_id"] == ref["chunk_id"]
    assert mark["programming_judge_available"] and mark["result_id"] == result_id
    peer = first.get(path, params={"row": "second"})
    assert [row["id"] for row in peer.json()["rows"]] == ["first"]
    assert "Second student only" not in peer.text and result_id not in peer.text

    def judge(requested_run, row, teacher, assignment, *, include_hidden):
        assert include_hidden and requested_run == run and row.student_id == "second"
        assert (teacher, assignment) == (owner, task)
        return {"cases": [{"visibility": "hidden", "input": "test input"}]}
    monkeypatch.setattr(collection_view, "programming_judge", judge)
    prefix = path + "/result/" + result_id
    cases = prefix + "/programming-cases"
    citation = prefix + "/citations/" + ref["chunk_id"]
    download = citation + "/download"
    teacher_cases = f"/tasks/{task}/collection/result/{result_id}/programming-cases"
    assert second.get(cases).json() == client(owner).get(teacher_cases).json()
    assert "test input" in second.get(cases).text
    assert second.get(citation).json()["content"] == "Cited course text"
    assert second.get(download).content == b"Cited course text"
    assert second.get(prefix + "/citations/" + unrelated + "/download").status_code == 404
    assert first.get(teacher_cases).status_code == 403
    for endpoint in (cases, citation, download):
        assert first.get(endpoint).status_code == 404
    with session_scope() as session:
        session.get(KnowledgeChunkRecord, ref["chunk_id"]).content_version = "replaced"
    assert second.get(citation).status_code == second.get(download).status_code == 404
    with session_scope() as session:
        session.get(KnowledgeChunkRecord, ref["chunk_id"]).content_version = ref["content_version"]
        session.get(GradingRunRecord, run).status = "running"
    for endpoint in (cases, citation, download):
        assert second.get(endpoint).status_code == 404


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


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("replace", [False, True])
async def test_linked_inline_rubric_visibility_and_lifetime(monkeypatch, legacy, replace):
    from backend.services import source_files
    from backend.storage import get_storage
    from backend.tests.test_linked_questions import reuse
    from backend.tests.test_source_cleanup import _finish_task_delete, _task_delete_worker
    from backend.tests.test_task_source_files import _create_problem_selection

    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda who: Registry())
    monkeypatch.setattr(grading_input_security, "provider_configuration_fingerprint", lambda **kw: kw["owner_id"])
    owner, first, _ = prepared()
    storage = get_storage()
    selected = _create_problem_selection(owner_id=owner, task_id=first, storage=storage)
    text = "第 1 题：定义 6 分，解释 4 分。"
    op, _ = workflows.create_operation(assignment_id=first, owner_id=owner, operation_type="problem_source",
        input_hash="inline-rubric", initial_status="preparing",
        payload={"role": "rubric", "source_kind": "inline_text", "text": text})
    workflows.update_operation(op.id, owner_id=owner, expected_attempt=1, status="ready")
    ref = dict(role="rubric", source_kind="inline_text", source_operation_id=op.id, source_attempt=op.attempt)
    workflows.update_operation(selected.job.id, owner_id=owner, expected_attempt=1, status="done",
                               payload={"source_refs": [selected.ref, ref]})
    workflows.update_workflow(first, owner_id=owner, active_job_id=None, active_operation=None,
                              presentation_status="problems_ready")
    with session_scope() as session:
        session.add(UserRecord(id="reader", username="reader", role="student", email="reader@example.edu",
            password_hash="disabled", real_name="reader", student_number="1"))
    api = client("reader", "student")
    key = "inline-" + op.id

    def enroll(task, visible):
        setup = workflows.get_workflow(first, owner_id=owner).grading_setup
        workflow = workflows.update_workflow(task, owner_id=owner, grading_setup=setup)
        result = publish(task, owner, workflow.workflow_revision, "teacher-route", [], show_rubric=visible)
        assert api.post(root + "/join", json={"code": result["code"]}).is_success

    def check(task, visible):
        teacher = source_files.read_source_file_content(task_id=task, owner_id=owner, storage=storage, file_id=key)
        assert teacher.content == text.encode() and teacher.display_name == "rubric.txt"
        path = root + "/" + task
        assert not api.get(path).json()["questions"][0]["criterion"]
        files = api.get(path + "/files").json()
        assert [f["file_id"] for f in files] == [selected.stored.id] + ([key] if visible else [])
        result = api.get(path + "/files/" + key + "?as_text=true")
        assert result.status_code == (200 if visible else 404)
        if visible:
            assert result.content == teacher.content

    if not replace:
        enroll(first, True)
        check(first, True)
    second = reuse(owner, first)
    enroll(second, False)
    third = reuse(owner, second)
    enroll(third, True)
    if legacy:
        link = workflows.QuestionOriginalLink
        with session_scope() as session:
            for row in session.scalars(select(link).where(link.source_id == op.id)):
                row.source_id, row.unavailable_reason = None, "not_persisted"
    if replace:
        from backend.tests.test_linked_questions import publish as replace_material
        replace_material(owner, first, "problem_extraction")
        with pytest.raises(source_files.SourcePreviewNotFound):
            source_files.read_source_file_content(task_id=first, owner_id=owner, storage=storage, file_id=key)
    else:
        check(first, True)
    check(second, False)
    check(third, True)
    for task in (first, second, third):
        task_facade.delete_task(task_id=task, owner_id=owner)
        await _finish_task_delete(_task_delete_worker(), task)
        with session_scope() as session:
            assert (session.get(workflows.WorkflowOperationRecord, op.id) is None) == (task == third)
        if task != third:
            check(third, True)


def test_student_closure_keeps_graded_work_private_to_the_teacher(group, monkeypatch):
    from backend.db.auth_repository import register_without_invite
    from backend.services.account_closure import process_one_closure
    from backend.storage import get_storage
    from backend.tests.test_admin_account_lifecycle import accounts, headers

    owner, task, code, _ = group
    path = root + "/" + task
    api = client("first", "student")
    assert api.post(root + "/join", json=code).is_success
    assert upload(api, path).status_code == 202
    console, _, admin, _ = accounts()

    def close():
        return console.post("/admin/users/first/closure", headers=headers(admin),
                            json={"mode": "normal", "confirm_username": "first"})

    pending = close()
    assert pending.status_code == 409 and pending.json()["detail"]["code"] == "submission_in_progress"
    assert api.get(path).status_code == 200
    recognize(owner, task, "first")
    row, = api.get(path).json()["rows"]
    assert api.post(path + "/grade", json={"revision": row["revision"]}).is_success
    with session_scope() as session:
        run = session.get(CollectionMember, (task, "first@example.edu")).run_id
        key = session.get(StoredFileRecord, row["original_id"]).storage_key
    finish((task, owner), run, monkeypatch, failed=())
    assert get_storage().exists(key)

    response = close()
    assert response.status_code == 202, response.text
    assert process_one_closure(raise_errors=True)
    assert not get_storage().exists(key)
    replacement = register_without_invite(username="first", email="first@example.edu",
                                           role="student", password_hash="unused")
    with session_scope() as session:
        assert session.get(UserRecord, "first") is None
        assert session.get(StoredFileRecord, row["original_id"]) is None
        session.get(UserRecord, replacement.id).real_name = "Different student"
    other = client(replacement.id, "student")
    assert other.get(path).status_code == 404
    assert other.post(root + "/join", json=code).status_code == 404
    kept, = collection_view.workspace(task, owner)["rows"]
    assert kept["id"] == "first" and kept["name"] != "Different student"
    assert kept["original_id"] is None and kept["answers"][0]["content"] == "My solution"
    assert kept["results"][0]["score"] == 8


def test_student_original_storage_outage_is_retryable_and_scoped(group, monkeypatch):
    from backend.storage import get_storage
    from backend.tests.test_task_source_files import _UnavailableReadStorage

    _, task, code, _ = group
    api = client("first", "student")
    assert api.post(root + "/join", json=code).is_success
    path = root + "/" + task
    assert upload(api, path).is_success
    file_id = api.get(path).json()["rows"][0]["original_id"]
    files = path + "/files"
    url = files + "/" + file_id
    assert api.get(url).status_code == 200
    monkeypatch.setattr(get_storage(), "open", _UnavailableReadStorage().open)
    for endpoint in (url, files):
        response = api.get(endpoint)
        assert response.status_code == 503, response.text
        assert "secret-bucket" not in response.text
