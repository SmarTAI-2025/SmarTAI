"""Archive member ownership through the same durable import used by the task UI."""
from backend.tests.rubric_fixtures import add_reviewed_question

import io
import zipfile
from unittest.mock import AsyncMock

import pytest

from backend.db import file_repository
from backend.domain.errors import DomainError
from backend.services import task_facade
from backend.services.submission_manual_review import continue_manually
from backend.storage import get_storage
from backend.tests.test_programming_source_answers import SUM, seed
from backend.tests.test_submission_incremental import _claim, _registry

CODE = b"def sum_positive(xs):\n    return sum(x for x in xs if x>0)\n"
PROJECT = "submission_programming_multiple_files"


def zipped(entries):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, contents in entries:
            z.writestr(name, contents)
    return out.getvalue()


async def batch(monkeypatch, entries, *, mode="filename", roster=None):
    owner, task = seed(SUM)
    registry = _registry(monkeypatch, AsyncMock(side_effect=AssertionError("No native source needs a model")))
    queued = task_facade.queue_task_submission_parsing(task_id=task, owner_id=owner, content=zipped(entries),
        filename="class.zip", content_type="application/zip", identity_mode=mode, roster_entries=roster, registry=registry)
    await task_facade.run_durable_submission_recognition(_claim(owner, queued["job_id"]))
    return owner, task, queued["job_id"], task_facade.get_task(task_id=task, owner_id=owner)


@pytest.mark.asyncio
@pytest.mark.parametrize("paths", [
    ["classA/S1_Alice/main.py", "classA/S2_Bob/src/main.py"],
    ["S1_Alice.py", "S2_Bob.py"], ["classA/S1_Alice.py", "classA/S2_Bob.py"],
])
async def test_unique_students_preserve_full_archive_paths(monkeypatch, paths):
    _, _, _, task = await batch(monkeypatch, [(name, CODE) for name in paths])
    assert set(task["student_data"]) == {"S1", "S2"}
    assert [(task["student_data"][sid]["source_filename"], task["student_data"][sid]["identity_status"])
            for sid in ("S1", "S2")] == [(name, "matched") for name in paths]


@pytest.mark.asyncio
@pytest.mark.parametrize("paths", [
    ["class/S1_Alice/main.py", "class/S1_Alice/lib/helper.py"],
    ["class/main.py", "class/helper.py"], ["main.py", "helper.py"],
])
async def test_multiple_files_never_publish_phantom_students_and_keep_originals(monkeypatch, paths):
    owner, tid, job, task = await batch(monkeypatch, [(name, CODE) for name in paths])
    assert not task["student_data"]
    assert {s["reason_code"] for s in task["submission_sources"]} == {PROJECT}
    assert all(s["requires_reupload"] for s in task["submission_sources"])
    originals = [f for f in file_repository.list_files(owner_id=owner, assignment_id=tid)
                 if f.kind == "submission_archive_member"]
    assert sorted(f.original_name for f in originals) == sorted(paths)
    for f in originals:
        with get_storage().open(f.storage_key) as inp:
            assert inp.read() == CODE
    with pytest.raises(DomainError) as exc:
        await continue_manually(task_id=tid, owner_id=owner, job_id=job, expected_revision=task["workflow_revision"])
    assert exc.value.code == PROJECT
    assert not task_facade.get_task(task_id=tid, owner_id=owner)["student_data"]


@pytest.mark.asyncio
async def test_mixed_batch_manual_recovers_only_independent_student(monkeypatch):
    archive = [("class/S1_Alice/main.py", CODE), ("class/S1_Alice/helpers/util.py", CODE),
               ("class/S2_Bob/main.py", CODE)]
    owner, tid, job, task = await batch(monkeypatch, archive)
    assert not task["student_data"]
    assert {s["file_name"]: s["status"] for s in task["submission_sources"]} == {
        path: ("parsed" if "S2_Bob" in path else "failed") for path, _ in archive}
    await continue_manually(task_id=tid, owner_id=owner, job_id=job, expected_revision=task["workflow_revision"])
    after = task_facade.get_task(task_id=tid, owner_id=owner)
    assert set(after["student_data"]) == {"S2"}
    assert after["student_data"]["S2"]["stu_ans"][0]["content"].encode() == CODE
    assert all(s["requires_reupload"] and s["reason_code"] == PROJECT
               for s in after["submission_sources"] if "S1_Alice" in s["file_name"])
    assert not task_facade.grading_readiness(task_id=tid, owner_id=owner)["ready"]


@pytest.mark.asyncio
async def test_roster_matches_whole_path_components_and_does_not_disclose_or_guess(monkeypatch):
    roster = [{"stu_id": "S1", "stu_name": "Alice"}, {"stu_id": "S10", "stu_name": "Bob"}]
    _, _, _, task = await batch(monkeypatch, [("class_S1/Alice/main.py", CODE), ("class_S1/S10/main.py", CODE)],
                                 mode="roster", roster=roster)
    assert {k: (v["stu_name"], v["identity_status"]) for k, v in task["student_data"].items()} == {
        "S1": ("Alice", "matched"), "S10": ("Bob", "matched")}
    _, _, _, anonymous = await batch(monkeypatch, [("class_S1/project/main.py", CODE)], mode="roster", roster=roster)
    row, = anonymous["student_data"].values()
    assert row["identity_status"] == "needs_review" and row["stu_id"] not in {"S1", "S10"}
    _, _, _, collision = await batch(monkeypatch, [("class/S1_Bob/main.py", CODE)], mode="roster", roster=roster)
    row, = collision["student_data"].values()
    assert row["identity_status"] == "needs_review" and row["stu_id"] not in {"S1", "S10"}


@pytest.mark.asyncio
async def test_nested_student_archive_is_still_opaque(monkeypatch):
    _, _, _, task = await batch(monkeypatch, [("class/S1_Alice/project.zip", zipped([("secret.py", CODE)])),
                                              ("class/S2_Bob/main.py", CODE)])
    assert {s["file_name"]: s["reason_code"] for s in task["submission_sources"]} == {
        "class/S1_Alice/project.zip": "submission_archive_nested_unsupported", "class/S2_Bob/main.py": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("member", ["project/lib/helper.py", "project/lib/helper.txt", "many"])
async def test_individual_zip_preserves_files_and_cannot_replace_previous_revision(monkeypatch, member):
    from backend.db import assignment_repository, course_repository, submission_repository
    from backend.services import submissions
    from backend.tests.test_ocr_normalized_ingest import _seed_user
    owner, tid = seed(SUM)
    student = "student-" + owner
    _seed_user(student, "student")
    course = assignment_repository.get_assignment(tid, actor_id=owner).course_id
    course_repository.enroll(course, student_id=student, actor_id=owner)
    assignment_repository.publish(tid, teacher_id=owner, expected_version=1)
    previous = submissions.submit_online(student_id=student, assignment_id=tid, answers=[{"q_id":"q2", "content":"prior"}])
    registry = _registry(monkeypatch, AsyncMock(side_effect=AssertionError("No model call")))
    entries = [("project/main.py", CODE), (member, b"def helper(): return 1\n")] if member != "many" else [
        (f"project/lib/part{i}.py", CODE) for i in range(25)]
    data = zipped(entries)
    for _ in range(2):
        with pytest.raises(DomainError) as error:
            await submissions.submit_student_file_with_ocr(student_id=student, assignment_id=tid,
                filename="project.zip", content=data, content_type="application/zip", provider=registry.provider, registry=registry)
        assert error.value.code == PROJECT
    originals = {f.original_name: f for f in file_repository.list_files(owner_id=student) if f.kind == "submission"}
    assert set(originals) == ({"project.zip", "project/main.py", member} if member != "many" else {"project.zip"})
    with get_storage().open(originals["project.zip"].storage_key) as stream:
        assert stream.read() == data
    assert submission_repository.get_submission_for_student(tid, student_id=student).current_revision_id == previous.id
    registry.provider.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("programming", [False, True])
async def test_folder_identity_is_scoped_to_programming_documents(monkeypatch, programming):
    import json
    from types import SimpleNamespace
    from backend.tests.test_task_background_workflows import _seed_task
    from backend.db import assignment_repository
    owner, tid = _seed_task()
    add_reviewed_question(tid, teacher_id=owner, q_id="q1", number="1", order_index=0,
        type="programming" if programming else "calculation", stem=SUM if programming else "Calculate 2+3.",
        criterion="Award 10 points for the correct solution.")
    reply = dict(stu_id="unidentified", stu_name="[Unknown Student]", stu_ans=[
        dict(q_id="q1", number="1", type="programming" if programming else "calculation", content="The answer is five.", flag=[])])
    registry = _registry(monkeypatch, lambda _: SimpleNamespace(content=json.dumps(reply)))
    queued = task_facade.queue_task_submission_parsing(task_id=tid, owner_id=owner, filename="class.zip",
        content=zipped([("class/S2_Bob/work.txt", b"Question 1: The answer is five.")]),
        content_type="application/zip", registry=registry)
    await task_facade.run_durable_submission_recognition(_claim(owner, queued["job_id"]))
    saved = task_facade.get_task(task_id=tid, owner_id=owner)
    row, = saved["student_data"].values()
    assert row["source_filename"] == "class/S2_Bob/work.txt"
    assert row["stu_ans"][0]["content"] == "The answer is five."
    assert (row["stu_id"], row["identity_status"]) == (("S2", "matched") if programming else ("unidentified", "needs_review"))


@pytest.mark.asyncio
async def test_anonymous_project_does_not_implicate_an_identified_student(monkeypatch):
    entries = [("class/project/main.py", CODE), ("class/project/helper.py", CODE),
               ("class/S2_Bob.py", CODE)]
    _, _, _, task = await batch(monkeypatch, entries)
    assert {s["file_name"]: s["reason_code"] for s in task["submission_sources"]} == {
        name: (None if name.endswith("S2_Bob.py") else PROJECT) for name, _ in entries}


@pytest.mark.asyncio
@pytest.mark.parametrize("paths,labels", [
    (["class/Ada.py", "class/Bo.py"], {"Ada.py", "Bo.py"}),
    (["class/Ada/main.py", "class/Bo/main.py"], {"Ada", "Bo"}),
])
async def test_distinct_unverified_file_or_folder_labels_keep_separate_candidates(monkeypatch, paths, labels):
    _, _, _, task = await batch(monkeypatch, [(name, CODE) for name in paths])
    assert set(task["student_data"]) == labels
    assert all(row["identity_status"] == "needs_review" for row in task["student_data"].values())
    assert {row["source_filename"] for row in task["student_data"].values()} == set(paths)


@pytest.mark.asyncio
async def test_programming_archive_uses_named_filename_identity_for_project_ownership(monkeypatch):
    files = ["T01_Alex/T01_Alex_Q4.py", "T01_Alex/T01_Alex_Q5.py", "AB12345_Bo/main.py"]
    _, _, _, task = await batch(monkeypatch, [(path, CODE) for path in files])
    assert {r["file_name"]: r["reason_code"] for r in task["submission_sources"]} == {
        files[0]: PROJECT, files[1]: PROJECT, files[2]: None}
    assert not task["student_data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("manual", [False, True])
async def test_two_question_files_publish_one_student_with_exact_answers(monkeypatch, manual):
    from backend.db import workflow_repository
    from backend.services.task_execution import stop_task_run

    owner, tid = seed("Read one integer from stdin.", "Implement def second(x).")
    registry = _registry(monkeypatch, AsyncMock(side_effect=AssertionError("Unexpected model call")))
    code = {"q2": b"print(input())\n", "q3": b"def wrong_name(x):\n    return x\n"}
    data = zipped([("S1_Alice/Q3.py", code["q3"]), ("S1_Alice/Q2.py", code["q2"])])
    queued = task_facade.queue_task_submission_parsing(task_id=tid, owner_id=owner, content=data,
        filename="class.zip", content_type="application/zip", registry=registry)
    job = queued["job_id"]
    if manual:
        revision = workflow_repository.get_workflow(tid, owner_id=owner).workflow_revision
        stop_task_run(task_id=tid, owner_id=owner, job_id=job, expected_revision=revision)
        revision = workflow_repository.get_workflow(tid, owner_id=owner).workflow_revision
        await continue_manually(task_id=tid, owner_id=owner, job_id=job, expected_revision=revision)
    else:
        await task_facade.run_durable_submission_recognition(_claim(owner, job))
    task = task_facade.get_task(task_id=tid, owner_id=owner)
    assert set(task["student_data"]) == {"S1"}
    answers = task["student_data"]["S1"]["stu_ans"]
    assert {a["q_id"]: a["content"].encode() for a in answers} == code
    assert all(a["source_language"] == "python" for a in answers)
    assert all("recognition_manual_pending" not in a["flag"] for a in answers)
    files = {s["source_id"]: s["file_name"] for s in task["submission_sources"]}
    choices = task["student_data"]["S1"]["source_choices"]
    assert len(choices) == len(files) == 2
    assert {c["source_id"]: c["filename"] for c in choices} == files
    registry.provider.ainvoke.assert_not_awaited()


def test_same_question_or_unknown_label_does_not_separate_a_project():
    from backend.services.submission_archive_ownership import archive_layout
    problems = {"a": {"type": "programming", "number": "4"}, "b": {"type": "programming", "number": "5"}}
    for second in ("backup_Q4.cpp", "Q9.py", "helper.py", "Q4_Q5.py"):
        paths = ["S1_Alice/Q4.py", "S1_Alice/" + second]
        _, _, blocked = archive_layout(paths, set(paths), [], programming=True, problems=problems)
        assert blocked == set(paths)


def test_question_shaped_student_id_is_not_a_question_label():
    from backend.services.programming_submission_mapping import filename_question_id
    from backend.services.submission_archive_ownership import archive_layout
    problems = {"input": {"type": "programming", "number": "4"}}
    path = "Q4_Alice.py"
    owners, _, _ = archive_layout([path], {path}, [], programming=True, problems=problems)
    assert owners[path].student_id == "Q4"
    assert filename_question_id(path, problems) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("folder", "restart", "doc_id"), [(True, False, "S1"), (False, True, "S1"), (False, False, "s1")])
async def test_written_answers_and_numbered_files_share_one_review_row(monkeypatch, folder, restart, doc_id):
    import asyncio
    import json
    from types import SimpleNamespace
    from backend.tests.test_submission_incremental import _questions

    owner, tid = seed("Read from stdin.", "Implement def count_positive(nums).")
    add_reviewed_question(tid, teacher_id=owner, order_index=2, q_id="trace", number="1",
        type="reasoning", stem="Give the output.", criterion="Exact output.")
    def reply(messages):
        assert [p["q_id"] for p in _questions(messages)] == ["trace"]
        return SimpleNamespace(content=json.dumps({"stu_id": "S1", "stu_name": "Alice", "stu_ans": [
            dict(q_id="trace", number="1", type="reasoning", content="three", flag=[])]}))

    registry = _registry(monkeypatch, reply)
    prefix = "S1_Alice/" if folder else "S1_Alice_"
    entries = [(prefix + "Q3.py", CODE), (prefix + "Q2.py", b"print(input())\n"),
               ("S1_Alice/work.txt" if folder else f"{doc_id}_Alice.txt", b"Question 1: three")]
    queued = task_facade.queue_task_submission_parsing(task_id=tid, owner_id=owner, content=zipped(entries),
        filename="class.zip", content_type="application/zip", registry=registry)
    operation = _claim(owner, queued["job_id"])
    if restart:
        def interrupt(**kwargs):
            raise asyncio.CancelledError()
        with monkeypatch.context() as patch:
            patch.setattr(task_facade.source_outcome_repository, "record_outcome", interrupt)
            with pytest.raises(asyncio.CancelledError):
                await task_facade.run_durable_submission_recognition(operation)
    await task_facade.run_durable_submission_recognition(operation)
    task = task_facade.get_task(task_id=tid, owner_id=owner)
    student, = task["student_data"].values()
    assert student["stu_id"].casefold() == "s1" and student["identity_status"] == "matched"
    assert {a["q_id"]: a["content"] for a in student["stu_ans"]} == {
        "trace": "three", "q2": "print(input())\n", "q3": CODE.decode()}
    assert [(s["status"], s["matched_answer_count"]) for s in task["submission_sources"]] == [("parsed", 1)] * 3
    registry.provider.ainvoke.assert_awaited_once()


def test_question_folder_alone_cannot_identify_the_owner_of_an_anonymous_program():
    from backend.services.submission_archive_ownership import archive_layout

    path = "Q4/main.py"
    owners, uncertain, blocked = archive_layout([path], {path}, [], programming=True)
    assert path in uncertain and not blocked
    assert not owners.get(path) or not owners[path].name

@pytest.mark.asyncio
async def test_flat_roster_id_resembling_a_question_uses_the_trailing_question_label(monkeypatch):
    owner, tid = seed("Read from stdin.", "Implement def second(x).")
    registry = _registry(monkeypatch, AssertionError("Unexpected model call"))
    entries = [("Q2_Alice_Q2.py", b"print(input())\n"), ("Q2_Alice_Q3.py", b"def second(x): return x\n")]
    queued = task_facade.queue_task_submission_parsing(task_id=tid, owner_id=owner, content=zipped(entries),
        filename="class.zip", content_type="application/zip", registry=registry, identity_mode="roster",
        roster_entries=[{"stu_id": "Q2", "stu_name": "Alice"}])
    await task_facade.run_durable_submission_recognition(_claim(owner, queued["job_id"]))
    task = task_facade.get_task(task_id=tid, owner_id=owner)
    assert set(task["student_data"]) == {"Q2"}
    student = task["student_data"]["Q2"]
    assert (student["stu_name"], student["identity_status"]) == ("Alice", "matched")
    assert {a["q_id"]: a["content"].encode() for a in student["stu_ans"]} == {
        "q2": entries[0][1], "q3": entries[1][1]}
    assert all(s["status"] == "parsed" for s in task["submission_sources"])
    registry.provider.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_path,owned", [("S1_Alice/Q3.py", True), ("Q3.py", False),
    ("S1_Alice/S2_Bob/Q3.py", False)])
async def test_manual_review_of_empty_numbered_source_preserves_known_ownership(monkeypatch, empty_path, owned):
    owner, tid = seed(SUM, "Read from stdin.")
    registry = _registry(monkeypatch, AssertionError("Unexpected model call"))
    entries = [(empty_path, b""), ("S1_Alice/Q2.py", CODE)]
    queued = task_facade.queue_task_submission_parsing(task_id=tid, owner_id=owner, content=zipped(entries),
        filename="class.zip", content_type="application/zip", registry=registry)
    await task_facade.run_durable_submission_recognition(_claim(owner, queued["job_id"]))
    task = task_facade.get_task(task_id=tid, owner_id=owner)
    assert {s["file_name"]: s["status"] for s in task["submission_sources"]} == {
        empty_path: "failed", "S1_Alice/Q2.py": "parsed"}
    await continue_manually(task_id=tid, owner_id=owner, job_id=queued["job_id"], expected_revision=task["workflow_revision"])
    task = task_facade.get_task(task_id=tid, owner_id=owner)
    assert set(task["student_data"]) == {"S1"}
    student = task["student_data"]["S1"]
    assert (student["stu_name"], student["identity_status"]) == ("Alice", "matched")
    answers = {a["q_id"]: a for a in student["stu_ans"]}
    assert answers["q2"]["content"].encode() == CODE and not answers["q2"]["flag"]
    assert answers["q3"]["content"] == ""
    assert ("submission_source_empty" in answers["q3"]["flag"]) is owned
    sources = {s["file_name"]: s for s in task["submission_sources"]}
    failed = sources[empty_path]
    assert failed["reason_code"] == "submission_source_empty" and failed["requires_reupload"]
    assert failed["student_candidate"] == ("S1" if owned else None)
    assert failed["matched_answer_count"] == 0
    if owned:
        assert [row["q_id"] for row in failed["answer_diagnostics"]] == ["q3"]
        assert sources["S1_Alice/Q2.py"]["answer_required_diagnostic_count"] == 0
        task_facade.update_student_answer(task_id=tid, owner_id=owner, display_student_id="S1", q_id="q3",
            patch={"content": "print(input())", "review_status": "confirmed"}, expected_revision=task["workflow_revision"])
        repaired = task_facade.get_task(task_id=tid, owner_id=owner)
        assert all(not s["requires_reupload"] and s["answer_required_diagnostic_count"] == 0
                   for s in repaired["submission_sources"])
        assert all("submission_source_empty" not in a["flag"] for a in repaired["student_data"]["S1"]["stu_ans"])
    registry.provider.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("path,expected_ids", [("S1_Alice/Q2.py", {"S1"}), ("Q2.py", set())])
async def test_empty_source_alone_creates_a_row_only_for_an_identified_owner(monkeypatch, path, expected_ids):
    owner, tid, job, task = await batch(monkeypatch, [(path, b"")])
    await continue_manually(task_id=tid, owner_id=owner, job_id=job, expected_revision=task["workflow_revision"])
    task = task_facade.get_task(task_id=tid, owner_id=owner)
    assert set(task["student_data"]) == expected_ids
    source, = task["submission_sources"]
    assert source["requires_reupload"] and source["reason_code"] == "submission_source_empty"
    assert source["student_candidate"] == next(iter(expected_ids), None)
    if expected_ids:
        answer, = task["student_data"]["S1"]["stu_ans"]
        assert answer["q_id"] == "q2" and "submission_source_empty" in answer["flag"]


@pytest.mark.asyncio
async def test_empty_duplicate_does_not_displace_the_readable_answer(monkeypatch):
    owner, tid, job, task = await batch(monkeypatch, [("S1_Alice/Q2.py", CODE), ("S1_Alice/backup/Q2.py", b"")])
    await continue_manually(task_id=tid, owner_id=owner, job_id=job, expected_revision=task["workflow_revision"])
    task = task_facade.get_task(task_id=tid, owner_id=owner)
    assert set(task["student_data"]) == {"S1"}
    answer, = task["student_data"]["S1"]["stu_ans"]
    assert answer["content"].encode() == CODE and not answer["flag"]
    duplicate = next(s for s in task["submission_sources"] if "/backup/" in s["file_name"])
    assert duplicate["requires_reupload"] and duplicate["matched_answer_count"] == 0
