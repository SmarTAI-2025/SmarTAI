"""Teacher endpoints, durable workers and real disposable storage. No provider traffic."""
import asyncio
import io
import json
import re
import time
import zipfile
from collections import Counter
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import UploadFile
from sqlalchemy import select
from starlette.datastructures import Headers

from backend.api import tasks
from backend.config import settings
from backend.db import class_zip_repository, file_repository, workflow_repository as workflows
from backend.db.session import session_scope
from backend.domain.errors import LeaseLost, VersionConflict
from backend.services import source_files, submission_source_pipeline, task_facade, workflow_inputs
from backend.storage import get_storage
from backend.tests.test_grading_checkpoints import migrated_postgres_when_selected, pg_database  # noqa: F401
from backend.tests.rubric_fixtures import add_reviewed_question
from backend.tests.test_admin_business_config import client, save
from backend.tests.test_submission_incremental import _claim, _registry
from backend.tests.test_submission_source_pipeline_integrity import (
    _drain_replacement_worker, _replacement_cleanup_worker,
)
from backend.tests.test_task_background_workflows import _BackgroundTasks, _seed_task
from backend.tools.structured_llm import PermanentLLMError


def create(user, name="Class"):
    task = tasks.create_task(tasks.CreateTaskRequest(name=name), current=user, idempotency_key=name)["task_id"]
    add_reviewed_question(task, teacher_id=user.id, q_id="q1", order_index=0, number="1", type="concept",
                          stem="Original", criterion="Award up to 10 points for the method and result.", max_score=10)
    return task


def archive(count=2, repeats=10):
    stream = io.BytesIO()
    parts = [f"StudentCode{i}. 1. This is a synthetic example answer.".encode() * repeats for i in range(1, count+1)]
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for i, data in enumerate(parts, 1):
            z.writestr(f"S{i}_Student{i}.txt", data)
        z.writestr("__MACOSX/ignored.txt", b"ignored")
        z.writestr(".DS_Store", b"ignored")
    return stream.getvalue(), sum(map(len, parts))


def teacher(monkeypatch, *, fail=0, owner=None):
    user = SimpleNamespace(id=owner or _seed_task()[0], auth_scope="user", role="teacher")
    calls = Counter()

    async def answer(messages):
        i = int(re.search(r"StudentCode([0-9]+)", messages[-1].content).group(1))
        calls[i] += 1
        if i == fail and calls[i] == 1:
            raise PermanentLLMError("synthetic interruption")
        return SimpleNamespace(content=json.dumps(dict(stu_id=f"S{i}", stu_name=f"Student{i}",
            stu_ans=[dict(q_id="q1", number="1", type="concept", content=f"Answer {i}", flag=[])])))

    return SimpleNamespace(user=user, task=create(user), registry=_registry(monkeypatch, answer), calls=calls)


async def submit(case, data, **kwargs):
    return await tasks.parse_submissions_endpoint(
        task_id=case.task, current=case.user, registry=case.registry, background_tasks=_BackgroundTasks(),
        file=UploadFile(io.BytesIO(data), filename="class.zip", size=len(data),
                        headers=Headers({"content-type": "application/zip"})) if data else None,
        roster_file=None, identity_mode="filename", recognition_provider_id=None,
        replace_confirmed=kwargs.pop("replace_confirmed", False), **kwargs)


def state(case):
    return task_facade.get_task(task_id=case.task, owner_id=case.user.id)


async def retry(case, job):
    result = await tasks.retry_submission_recognition_endpoint(task_id=case.task, job_id=job,
        request=tasks.RetrySubmissionRecognitionRequest(expected_workflow_revision=state(case)["workflow_revision"]),
        background_tasks=_BackgroundTasks(), current=case.user, registry=case.registry)
    assert isinstance(result, dict), result.body
    return result["job_id"]


def operation(case, job):
    return workflows.get_operation(job, owner_id=case.user.id)


def originals(case):
    return {f.id: f for f in file_repository.list_files(owner_id=case.user.id, assignment_id=case.task)
            if f.kind.startswith(("submission_archive_member", "submission_container"))}


async def run(case, job):
    await task_facade.run_durable_submission_recognition(_claim(case.user.id, job))
    return operation(case, job).payload["class_zip"]


async def retire():
    worker = _replacement_cleanup_worker("zip-test")
    try:
        assert await worker.poll_once()
        await _drain_replacement_worker(worker)
    finally:
        await worker.shutdown()


def watch_reads(monkeypatch):
    storage = get_storage()
    reads, unpacked = [], []
    original, unzip = storage.open, zipfile.ZipFile.open

    def opened(key, *args, **kwargs):
        if "/class-zips/" in key:
            reads.append(key)
        return original(key, *args, **kwargs)

    def unpack(z, info, *args, **kwargs):
        if isinstance(info, zipfile.ZipInfo):
            unpacked.append(info.filename)
        return unzip(z, info, *args, **kwargs)

    monkeypatch.setattr(storage, "open", opened)
    monkeypatch.setattr(zipfile.ZipFile, "open", unpack)
    return reads, unpacked


@pytest.mark.asyncio
async def test_single_structure_write_failure_keeps_queued_files_and_paid_answers(monkeypatch):
    case = teacher(monkeypatch)
    case.registry.provider.effective_concurrency = 1
    job = (await submit(case, archive(5)[0]))["job_id"]
    storage = get_storage()
    save = storage.save
    refused = []

    def fail_one(key, content):
        if key.endswith("-result.json") and not refused:
            refused.append(json.loads(content)[0]["filename"])
            raise OSError("one structure write failed")
        return save(key, content)

    monkeypatch.setattr(storage, "save", fail_one)
    await run(case, job)
    assert len(refused) == 1
    assert case.calls == Counter(range(1, 6))
    sources = state(case)["submission_sources"]
    assert len(sources) == 5
    assert [(s["file_name"], s["reason_code"], s["failure_phase"]) for s in sources if s["status"] != "parsed"] == [
        (refused[0], "submission_persistence_failed", "result_persistence")]
    await run(case, await retry(case, job))
    assert state(case)["status"] == "submissions_ready"
    assert len(state(case)["student_data"]) == 5
    assert case.calls == Counter(range(1, 6))


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "corrupt", "missing_failed_unit"])
async def test_unavailable_previous_aggregate_falls_back_to_units_on_failed_only_retry(monkeypatch, damage):
    case = teacher(monkeypatch, fail=2)
    job = (await submit(case, archive(3)[0]))["job_id"]
    await run(case, job)
    assert state(case)["submission_source_summary"]["failed"] == 1
    storage = get_storage()
    read = storage.open
    failed_unit = next(f.storage_key for f in file_repository.list_files(owner_id=case.user.id, assignment_id=case.task)
                       if f.kind == "submission_source_parse_v1" and task_facade._load_submission_results(f)[0].status == "parse_failed")

    def without_aggregate(key, *args, **kwargs):
        if key.endswith(f"{job}-attempt-1-parsed.json"):
            if damage == "corrupt":
                return io.BytesIO(b"[]")
            raise FileNotFoundError("unavailable aggregate")
        if damage == "missing_failed_unit" and key == failed_unit:
            raise FileNotFoundError("unavailable unit")
        return read(key, *args, **kwargs)

    monkeypatch.setattr(storage, "open", without_aggregate)
    await run(case, await retry(case, job))
    assert case.calls == Counter([1, 2, 3, 2])
    assert state(case)["status"] == "submissions_ready"
    assert len(state(case)["student_data"]) == 3


@pytest.mark.asyncio
async def test_only_eighth_retried_after_delete_then_preview_grade_and_retain(monkeypatch):
    case = teacher(monkeypatch, fail=8)
    data, total = archive(12)
    storage = get_storage()
    reads, unpacked = watch_reads(monkeypatch)
    upload = await submit(case, data)
    job = upload["job_id"]
    queued = operation(case, job)
    files = originals(case)
    container = files[queued.payload["input_file_id"]]
    assert storage.exists(container.storage_key) and container.source_quota_bytes == total > len(data)
    manifest = await run(case, job)
    assert manifest["complete"] and len(unpacked) == 12
    assert state(case)["submission_source_summary"]["failed"] == 1
    files = originals(case)
    assert files[container.id].availability_status == "cleanup_pending"
    assert files[container.id].source_quota_bytes == 0
    assert sum(f.source_quota_bytes for f in files.values()) == total
    assert all(storage.exists(f.storage_key) for f in files.values())
    assert tasks.get_source_storage_usage(case.user)["temporary_zip_cleanup_bytes"] == len(data)
    await retire()
    assert not storage.exists(container.storage_key)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total
    reads.clear()
    unpacked.clear()
    await run(case, await retry(case, job))
    assert reads == [manifest["members"]["7"]["key"]] and not unpacked
    assert case.calls == Counter([*range(1, 13), 8])
    snapshot = state(case)
    assert snapshot["submission_source_summary"]["failed"] == 0
    assert {s["stu_ans"][0]["content"] for s in snapshot["student_data"].values()} == {
        f"Answer {i}" for i in range(1, 13)}
    reads.clear()
    args = dict(task_id=case.task, owner_id=case.user.id)
    assert workflow_inputs.submission_inputs(**args)["input"]["available"]
    first = manifest["members"]["0"]
    preview = source_files.read_source_file_content(**args, file_id=first["id"], storage=storage, as_text=True)
    assert b"StudentCode1." in preview.content and set(reads) == {first["key"]}
    await grade_and_retain(case, monkeypatch)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total
    assert all(storage.exists(f.storage_key) for f in files.values() if f.id != container.id)
    assert workflow_inputs.submission_inputs(**args)["input"]["available"]


async def grade_and_retain(case, monkeypatch):
    from backend.db.provider_repository import upsert_provider_config
    from backend.models import ProviderConfig, TaskGradingSetup
    from backend.services import grading_runs
    from backend.tests.test_source_cleanup import _worker, _drain
    from backend.tests.test_task_grading_retry import Registry, finish

    monkeypatch.setattr(grading_runs, "_registry_for", lambda _owner: Registry())
    monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", False)
    provider = upsert_provider_config(case.user.id, ProviderConfig(provider_type="openai", api_key="synthetic-only",
        model="gpt-test", base_url="https://api.openai.com/v1"), master_key="test-suite-provider-master-key-0123456789abcdef")
    setup = TaskGradingSetup(selected_provider_ids=[provider.id], primary_provider_id=provider.id, knowledge_scope="none")
    workflow = workflows.update_workflow(case.task, owner_id=case.user.id,
        grading_setup=setup.model_dump(mode="json"), grading_setup_fingerprint="approved")
    grading = tasks.start_grading(case.task, tasks.GradeRequest(
        expected_workflow_revision=workflow.workflow_revision, request_id="test-grade-zip"), case.user)
    assert isinstance(grading, dict), grading.body
    batch = await asyncio.to_thread(finish, (case.task, case.user.id), grading["job_id"], monkeypatch, failed=())
    assert len(batch["student_store"]) == len(case.calls)
    worker = _worker()
    try:
        assert not await worker.poll_once()
        await _drain(worker)
    finally:
        await worker.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("repeats", [1, 100])
async def test_admin_effective_expanded_limit_before_put(client, monkeypatch, delta, repeats):
    case = teacher(monkeypatch, owner="teacher")
    data, total = archive(repeats=repeats)
    assert save(client, {"unfinished_source_quota_bytes": total + delta}, user="teacher").status_code == 200
    assert tasks.get_source_storage_usage(case.user)["limit_bytes"] == total + delta
    reads, _ = watch_reads(monkeypatch)
    response = await submit(case, data)
    if delta < 0:
        assert response.status_code >= 400 and not originals(case) and not reads
        assert tasks.get_source_storage_usage(case.user)["used_bytes"] == 0
    else:
        assert response["job_id"] and tasks.get_source_storage_usage(case.user)["used_bytes"] == total


@pytest.mark.asyncio
async def test_two_tasks_share_atomic_reservation_and_rollback_on_activation_loss(monkeypatch):
    case = teacher(monkeypatch)
    other = SimpleNamespace(**{**vars(case), "task": create(case.user, "Other")})
    data, total = archive()
    monkeypatch.setattr(settings, "unfinished_source_quota_bytes", 2 * total - 1)
    storage = get_storage()
    put = storage.save
    entered, resume = Event(), Event()
    keys = []

    def held_put(key, content):
        keys.append(key)
        if len(keys) == 1:
            entered.set()
            assert resume.wait(15)
        return put(key, content)

    def stale(**_):
        raise VersionConflict("changed")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "save", held_put)
        patch.setattr(task_facade, "activate_workflow_operation_atomic", stale)
        first = asyncio.create_task(asyncio.to_thread(asyncio.run, submit(case, data)))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            usage = tasks.get_source_storage_usage(case.user)
            assert usage["reserved_bytes"] == usage["used_bytes"] == total
            assert (await submit(other, data)).status_code >= 400 and len(keys) == 1
        finally:
            resume.set()
        assert (await first).status_code == 409
    assert not storage.exists(keys[0]) and not originals(case)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == 0
    assert (await submit(other, data))["job_id"]


@pytest.mark.asyncio
async def test_missing_seventh_answer_is_not_counted_as_a_match(monkeypatch):
    case = teacher(monkeypatch)
    for i in range(2, 8):
        add_reviewed_question(case.task, teacher_id=case.user.id, q_id=f"q{i}", order_index=i - 1,
                              number=str(i), type="concept", stem=f"Question {i}", max_score=10,
                              criterion="Award up to 10 points for the method and result.")
    sends = []

    async def answer(messages):
        sends.append(messages)
        return SimpleNamespace(content=json.dumps(dict(stu_id="S1", stu_name="Student1",
            stu_ans=[dict(q_id=f"q{i}", number=str(i), type="concept", content=f"Answer {i}", flag=[])
                     for i in range(1, 7)])))

    case.registry = _registry(monkeypatch, answer)
    job = (await submit(case, archive(1)[0]))["job_id"]
    await run(case, job)
    row, = state(case)["submission_sources"]
    assert len(sends) == 3
    assert row["reason_code"] == "submission_parse_invalid"
    assert row["matched_answer_count"] == operation(case, job).progress["stage_metrics"]["answers_split"] == 6
    assert row["answer_required_diagnostic_count"] == 1

    # Legacy workers counted the server-created empty slot as a match. Correct
    # the public count from this attempt's evidence without changing its audit.
    from backend.db.source_outcome_repository import WorkflowSourceOutcomeRecord
    with session_scope() as session:
        session.get(WorkflowSourceOutcomeRecord, row["source_id"]).matched_answer_count = 7
        saved = session.get(workflows.WorkflowOperationRecord, job)
        saved.progress = {**saved.progress, "stage_metrics": {**saved.progress["stage_metrics"], "answers_split": 7}}
    current = task_facade.task_state(task_id=case.task, owner_id=case.user.id)
    assert current["submission_sources"][0]["matched_answer_count"] == 6
    assert current["progress"]["stage_metrics"]["answers_split"] == 6
    assert operation(case, job).progress["stage_metrics"]["answers_split"] == 7
    with session_scope() as session:
        assert session.get(WorkflowSourceOutcomeRecord, row["source_id"]).matched_answer_count == 7
        saved = session.get(workflows.WorkflowOperationRecord, job)
        saved.payload = {**saved.payload, "question_snapshot": []}
    assert state(case)["submission_sources"][0]["matched_answer_count"] == 7
    assert len(sends) == 3


@pytest.mark.asyncio
async def test_mixed_member_failures_are_order_independent_and_retry_each_file(monkeypatch):
    from backend.domain.errors import ValidationError

    case = teacher(monkeypatch)
    job = (await submit(case, archive(6)[0]))["job_id"]
    reads = []
    faults = {1: "submission_parse_invalid", 2: "submission_archive_processing_unavailable",
              3: "pdf_extraction_failed"}
    read = task_facade.read_question_source

    async def read_member(**kwargs):
        i = int(re.match(r"S(\d+)_", kwargs["filename"]).group(1))
        reads.append(i)
        if i in faults:
            raise ValidationError("synthetic", code=faults[i])
        return await read(**kwargs)

    monkeypatch.setattr(task_facade, "read_question_source", read_member)
    for order in (faults.copy(), {1: faults[3], 2: faults[1], 3: faults[2]}, {}):
        faults = order
        await run(case, job)
        snapshot = state(case)
        rows = snapshot["submission_sources"]
        assert {i: row["reason_code"] for i, row in enumerate(rows, 1) if row["status"] == "failed"} == order
        if order:
            assert snapshot["error"] == operation(case, job).progress["error_detail"] == "submission_batch_incomplete"
            # A legacy progress snapshot can still hold the first member's code.
            with session_scope() as session:
                saved = session.get(workflows.WorkflowOperationRecord, job)
                saved.error_code = order[1]
                saved.progress = {**saved.progress, "error_detail": order[1]}
                session.get(workflows.AssignmentWorkflowRecord, case.task).error_code = order[1]
            current = task_facade.task_state(task_id=case.task, owner_id=case.user.id)
            assert current["error"] == current["progress"]["error_detail"] == "submission_batch_incomplete"
            assert operation(case, job).error_code == order[1]
            job = await retry(case, job)
    assert snapshot["submission_source_summary"]["parsed"] == 6
    assert Counter(reads) == Counter({1: 3, 2: 3, 3: 3, 4: 1, 5: 1, 6: 1})
    assert case.calls == Counter(range(1, 7))


@pytest.mark.asyncio
async def test_manual_review_does_not_copy_uncertainty_from_another_member(monkeypatch):
    from backend.domain.errors import RecognitionError
    from backend.services.submission_manual_review import continue_manually

    case = teacher(monkeypatch)
    job = (await submit(case, archive(3)[0]))["job_id"]
    read = task_facade.read_question_source

    async def read_member(**kwargs):
        if kwargs["filename"].startswith("S1_"):
            raise RecognitionError("provider_submit_uncertain")
        if kwargs["filename"].startswith("S2_"):
            raise RecognitionError("provider_response_invalid")
        return await read(**kwargs)

    monkeypatch.setattr(task_facade, "read_question_source", read_member)
    await run(case, job)
    before = state(case)
    assert before["error"] == "provider_submit_uncertain"
    await continue_manually(task_id=case.task, owner_id=case.user.id, job_id=job,
                            expected_revision=before["workflow_revision"])
    after = state(case)
    assert [r["recognition_reason_code"] for r in after["submission_sources"]] == [
        "provider_submit_uncertain", "provider_response_invalid", None]
    assert case.calls == Counter([3])
    assert any(s["stu_ans"][0]["content"] == "Answer 3" for s in after["student_data"].values())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "storage", "memory"])
async def test_lost_retry_member_cannot_prevent_a_second_members_real_retry(monkeypatch, fault):
    from backend.domain.errors import RecognitionError, ValidationError
    from backend.services import class_zip_sources

    case = teacher(monkeypatch)
    job = (await submit(case, archive(3)[0]))["job_id"]
    read = task_facade.read_question_source

    async def first_pass(**kwargs):
        if kwargs["filename"].startswith(("S1_", "S2_")):
            raise ValidationError("synthetic", code="submission_parse_invalid")
        return await read(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(task_facade, "read_question_source", first_pass)
        manifest = await run(case, job)
    await retire()
    temporary = fault != "missing"
    if temporary:
        read_member = class_zip_sources.read_member

        def interrupted_read(file, *args):
            if file.original_name.startswith("S1_"):
                if fault == "memory":
                    raise RecognitionError("submission_memory_busy")
                raise TimeoutError("storage")
            return read_member(file, *args)

        monkeypatch.setattr(class_zip_sources, "read_member", interrupted_read)
    else:
        get_storage().delete(manifest["members"]["0"]["key"])
    await run(case, await retry(case, job))
    rows = state(case)["submission_sources"]
    assert rows[0]["reason_code"] == {
        "storage": "submission_archive_processing_unavailable", "memory": "submission_memory_busy",
        "missing": "submission_retry_source_unavailable",
    }[fault]
    assert rows[0]["requires_reupload"] is not temporary
    assert [r["status"] for r in rows] == ["failed", "parsed", "parsed"]
    assert case.calls == Counter([2, 3])
    if temporary:
        monkeypatch.setattr(class_zip_sources, "read_member", read_member)
        await run(case, await retry(case, state(case)["parse_job_id"]))
        assert state(case)["submission_source_summary"]["parsed"] == 3
        assert case.calls == Counter([1, 2, 3])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["temporary", "unknown", "corrupt"])
async def test_retry_distinguishes_host_io_from_invalid_members(monkeypatch, failure):
    import errno
    import fitz
    from backend.tools import file_processing as files

    case = teacher(monkeypatch)
    monkeypatch.setattr(files, "SUBMISSION_ARCHIVE_MAX_EXPANDED_BYTES", 100)
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as pack:
        for i in (1, 2):
            with fitz.open() as pdf:
                pdf.new_page().insert_text((72, 72), f"StudentCode{i}. 1. Answer for this class.")
                pack.writestr(f"S{i}_Student{i}.pdf", pdf.tobytes())
    job = (await submit(case, data.getvalue()))["job_id"]
    opened = zipfile.ZipFile.open

    def interrupted(reader, info, *args, **kwargs):
        if isinstance(info, zipfile.ZipInfo) and info.filename.startswith("S1_"):
            if failure == "corrupt":
                raise zipfile.BadZipFile("failed to read member")
            if failure == "unknown":
                raise RuntimeError("reader interrupted")
            raise OSError(errno.EIO, "temporary read failure")
        return opened(reader, info, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(zipfile.ZipFile, "open", interrupted)
        first = await run(case, job)
    assert case.calls == Counter([2])
    row = state(case)["submission_sources"][0]
    if failure == "corrupt":
        assert first["rejections"]["0"]["error"] == "submission_archive_member_unreadable"
        assert row["requires_reupload"]
        return
    assert not first.get("rejections") and not row["requires_reupload"]
    assert row["reason_code"] == "submission_archive_processing_unavailable"
    assert (await run(case, await retry(case, job)))["complete"]
    assert case.calls == Counter([1, 2])


@pytest.mark.asyncio
async def test_failed_member_put_leaves_pointer_and_retains_zip_until_recovery(monkeypatch):
    case = teacher(monkeypatch)
    data, total = archive(12)
    job = (await submit(case, data))["job_id"]
    save_file = submission_source_pipeline.save_file

    def fail_eighth(**kwargs):
        if kwargs["original_name"].startswith("S8_"):
            raise OSError("synthetic PUT failure")
        return save_file(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(submission_source_pipeline, "save_file", fail_eighth)
        partial = await run(case, job)
    assert not partial.get("complete") and len(partial["members"]) == 11
    files = originals(case)
    assert files[partial["pointers"][0]].kind == "submission_archive_member_reference"
    failed, = [row for row in state(case)["submission_sources"] if row["status"] == "failed"]
    assert failed["size_bytes"] == partial["sizes"][7]
    assert failed["size_bytes"] != files[partial["pointers"][0]].size_bytes
    assert files[partial["id"]].availability_status == "available"
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total
    reads, unpacked = watch_reads(monkeypatch)
    complete = await run(case, await retry(case, job))
    assert complete["complete"] and unpacked == ["S8_Student8.txt"]
    assert reads.count(files[partial["id"]].storage_key) == 1
    await retire()
    assert not get_storage().exists(files[partial["id"]].storage_key)
    assert not get_storage().exists(files[partial["pointers"][0]].storage_key)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total
    assert case.calls == Counter(range(1, 13))


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["missing", "corrupt", "other_version", "wrong_owner"])
async def test_missing_or_untrusted_original_never_dispatches_after_delete(monkeypatch, lost):
    case = teacher(monkeypatch, fail=2)
    job = (await submit(case, archive()[0]))["job_id"]
    manifest = await run(case, job)
    await retire()
    member = manifest["members"]["1"]
    storage = get_storage()
    if lost == "missing":
        storage.delete(member["key"])
    elif lost == "corrupt":
        storage.save(member["key"], b"x" * manifest["sizes"][1])
    elif lost == "other_version":
        with session_scope() as session:
            row = session.get(workflows.WorkflowOperationRecord, job)
            row.payload = {**row.payload, "class_zip": {**manifest, "version": 2}}
        result = await tasks.retry_submission_recognition_endpoint(task_id=case.task, job_id=job,
            request=tasks.RetrySubmissionRecognitionRequest(expected_workflow_revision=state(case)["workflow_revision"]),
            background_tasks=_BackgroundTasks(), current=case.user, registry=case.registry)
        assert b"submission_retry_source_unavailable" in result.body
        return
    else:
        other, _ = _seed_task()
        with session_scope() as session:
            session.get(file_repository.StoredFileRecord, member["id"]).owner_id = other
    retry_job = await retry(case, job)
    await run(case, retry_job)
    assert operation(case, retry_job).error_code == "submission_retry_source_unavailable"
    assert case.calls == Counter([1, 2]) and not state(case)["student_data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["missing", "corrupt"])
async def test_delete_failure_remains_visible_and_zip_repairs_one_lost_member(monkeypatch, lost):
    case = teacher(monkeypatch, fail=2)
    data, total = archive()
    job = (await submit(case, data))["job_id"]
    manifest = await run(case, job)
    storage = get_storage()
    key = originals(case)[manifest["id"]].storage_key
    with monkeypatch.context() as patch:
        def fail_delete(path):
            assert path == key
            raise OSError("interrupted delete")
        patch.setattr(storage, "delete", fail_delete)
        await retire()
    assert storage.exists(key)
    usage = tasks.get_source_storage_usage(case.user)
    assert usage["used_bytes"] == total and usage["temporary_zip_cleanup_bytes"] == len(data)
    assert originals(case)[manifest["id"]].availability_reason == "storage_delete_failed"

    def due():
        with session_scope() as session:
            cleanup = session.scalar(select(workflows.WorkflowOperationRecord).where(
                workflows.WorkflowOperationRecord.assignment_id == case.task,
                workflows.WorkflowOperationRecord.error_code == "source_replacement_cleanup_failed"))
            cleanup.expires_at = 0

    member = manifest["members"]["1"]
    if lost == "missing":
        storage.delete(member["key"])
    else:
        storage.save(member["key"], b"x" * manifest["sizes"][1])
    due()
    await retire()
    assert storage.exists(key)  # Lost after verified publication but before DELETE.
    reads, unpacked = watch_reads(monkeypatch)
    await run(case, await retry(case, job))
    assert reads.count(key) == 1 and unpacked == [member["name"]]
    assert storage.exists(member["key"]) and case.calls == Counter([1, 2, 2])
    due()
    await retire()
    assert not storage.exists(key) and storage.exists(member["key"])
    usage = tasks.get_source_storage_usage(case.user)
    assert usage["used_bytes"] == total and not usage["temporary_zip_cleanup_bytes"]


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["before_switch", "after_switch", "after_delete"])
async def test_reclaim_expired_worker_at_handoff_or_after_paid_units(monkeypatch, point):
    case = teacher(monkeypatch)
    # Interrupt before the last dispatch, or after all units have receipts.
    data, total = archive(2 if point == "after_delete" else 1)
    job = (await submit(case, data))["job_id"]
    lease = _claim(case.user.id, job)
    container = originals(case)[lease.payload["input_file_id"]]
    handoff = class_zip_repository.handoff
    save_file = file_repository.save_file

    def interrupt_switch(**kwargs):
        if point == "after_switch":
            handoff(**kwargs)
        raise LeaseLost("interrupted at handoff")

    def interrupt_aggregate(**kwargs):
        if kwargs["kind"] == "submission_recognition_result":
            raise LeaseLost("interrupted after all units")
        return save_file(**kwargs)

    with monkeypatch.context() as patch:
        if point == "after_delete":
            patch.setattr(file_repository, "save_file", interrupt_aggregate)
        else:
            patch.setattr(class_zip_repository, "handoff", interrupt_switch)
        with pytest.raises(LeaseLost):
            await task_facade.run_durable_submission_recognition(lease)
    assert get_storage().exists(container.storage_key)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total
    if point == "after_delete":
        await retire()
        assert not get_storage().exists(container.storage_key)
    with session_scope() as session:
        session.get(workflows.WorkflowOperationRecord, job).lease_expires_at = time.time() - 1
    with pytest.raises(LeaseLost):
        handoff(owner_id=case.user.id, assignment_id=case.task, operation_id=job,
                expected_attempt=lease.attempt, expected_lease_token=lease.lease_token, scopes={})
    reads, unpacked = watch_reads(monkeypatch)
    result = await run(case, job)
    assert result["complete"] and operation(case, job).status == "done"
    assert container.storage_key not in reads and not unpacked
    if point == "after_delete":
        assert not reads and case.calls == Counter([1, 2])
    else:
        await retire()
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total


@pytest.mark.asyncio
async def test_manual_review_after_delete_preserves_edits_on_stale_retry(monkeypatch):
    from backend.services.submission_manual_review import continue_manually
    case = teacher(monkeypatch, fail=2)
    job = (await submit(case, archive()[0]))["job_id"]
    await run(case, job)
    await retire()
    args = dict(task_id=case.task, owner_id=case.user.id)
    await continue_manually(**args, job_id=job, expected_revision=state(case)["workflow_revision"])
    snapshot = state(case)
    assert snapshot["student_data"]["S1"]["stu_ans"][0]["content"] == "Answer 1"
    task_facade.update_student_answer(**args, display_student_id="S1", q_id="q1", patch={"content": "Teacher edit"},
                                      expected_revision=snapshot["workflow_revision"])
    response = await tasks.retry_submission_recognition_endpoint(task_id=case.task, job_id=job,
        request=tasks.RetrySubmissionRecognitionRequest(expected_workflow_revision=state(case)["workflow_revision"]),
        background_tasks=_BackgroundTasks(), current=case.user, registry=case.registry)
    assert response.status_code >= 400
    assert state(case)["student_data"]["S1"]["stu_ans"][0]["content"] == "Teacher edit"
    assert case.calls == Counter([1, 2])


@pytest.mark.asyncio
async def test_rejected_replacement_preserves_queue_then_replay_retires_exact_generation(monkeypatch):
    case = teacher(monkeypatch)
    first, original_total = archive()
    replacement, new_total = archive(repeats=100)
    monkeypatch.setattr(settings, "unfinished_source_quota_bytes", new_total - 1)
    first_job = (await submit(case, first))["job_id"]
    old = originals(case)[operation(case, first_job).payload["input_file_id"]]
    revision = state(case)["workflow_revision"]
    args = dict(replace_confirmed=True, expected_workflow_revision=revision)
    assert (await submit(case, replacement, **args)).status_code >= 400
    assert operation(case, first_job).status == "pending" and get_storage().exists(old.storage_key)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == original_total
    monkeypatch.setattr(settings, "unfinished_source_quota_bytes", new_total)
    second = (await submit(case, replacement, **args))["job_id"]
    assert operation(case, first_job).error_code == "superseded"
    assert (await submit(case, replacement, **args)).status_code == 409
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == original_total + new_total
    await retire()
    assert not get_storage().exists(old.storage_key)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == new_total
    assert (await run(case, second))["complete"]
    assert case.calls == Counter([1, 2])


@pytest.mark.asyncio
async def test_mixed_pdf_text_and_unsafe_member_cannot_drop_fallback(monkeypatch):
    import fitz

    case = teacher(monkeypatch, fail=2)
    stream = io.BytesIO()
    with fitz.open() as doc:
        doc.new_page().insert_text((60, 60), "StudentCode1. Question 1. This is my sample answer.")
        pdf = doc.tobytes()
    text = b"StudentCode2. 1. This is a synthetic example answer."
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("S1_Student1.pdf", pdf)
        z.writestr("S2_Student2.txt", text)
        z.writestr("../not-safe.txt", b"x")
    size = len(pdf) + len(text) + 1
    monkeypatch.setattr(settings, "unfinished_source_quota_bytes", size)
    job = (await submit(case, stream.getvalue()))["job_id"]
    manifest = await run(case, job)
    assert not manifest.get("complete") and len(manifest["members"]) == 2 and manifest["pointers"]
    assert get_storage().exists(originals(case)[manifest["id"]].storage_key)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == size
    assert case.calls == Counter([1, 2])
    reads, unpacked = watch_reads(monkeypatch)
    second = await run(case, await retry(case, job))
    assert reads == [manifest["members"]["1"]["key"]] and not unpacked
    assert second["pointers"] == manifest["pointers"] and not second.get("complete")
    assert state(case)["submission_source_summary"]["failed"] == 1
    assert case.calls == Counter([1, 2, 2])


@pytest.mark.asyncio
async def test_cancel_before_claim_and_manual_commit_can_retire_zip(monkeypatch):
    from backend.services.submission_manual_review import continue_manually
    from backend.services.task_execution import stop_task_run
    case = teacher(monkeypatch)
    job = (await submit(case, archive()[0]))["job_id"]
    args = dict(task_id=case.task, owner_id=case.user.id, job_id=job)
    stop_task_run(**args, expected_revision=state(case)["workflow_revision"])
    key = originals(case)[operation(case, job).payload["input_file_id"]].storage_key
    assert get_storage().exists(key)
    await continue_manually(**args, expected_revision=state(case)["workflow_revision"])
    await retire()
    assert not get_storage().exists(key) and not case.calls
    assert len(state(case)["student_data"]) == 2


@pytest.mark.asyncio
async def test_s3_exact_version_checked_before_delete_and_saved_form_restarts_whole_class(monkeypatch):
    import hashlib
    from backend import storage
    from backend.storage.object import S3Storage
    from backend.tests.test_source_cleanup import _MemoryS3Client

    gets, heads = [], []

    class S3Client(_MemoryS3Client):
        def head_object(self, *, Bucket, Key):
            heads.append(Key)
            super().head_object(Bucket=Bucket, Key=Key)
            return {"ETag": hashlib.sha256(self.objects[Key]).hexdigest()}

        def get_object(self, *, Bucket, Key, Range=None):
            if "/class-zips/" in Key:
                gets.append(Key)
                assert Range == f"bytes=0-{len(self.objects[Key])}"
            return {**super().get_object(Bucket=Bucket, Key=Key),
                    "ETag": hashlib.sha256(self.objects[Key]).hexdigest()}

    adapter = S3Storage.__new__(S3Storage)
    adapter.bucket = "private-test-bucket"
    adapter.client = S3Client()
    monkeypatch.setattr(storage, "build_storage", lambda: adapter)
    get_storage.cache_clear()
    try:
        case = teacher(monkeypatch, fail=2)
        data, total = archive()
        job = (await submit(case, data))["job_id"]
        manifest = await run(case, job)
        zip_key = originals(case)[manifest["id"]].storage_key
        keys = [m["key"] for m in manifest["members"].values()]
        gets.clear()
        await retire()
        assert not gets and set(keys) <= set(heads)
        assert zip_key not in adapter.client.objects
        assert sum(len(adapter.client.objects[key]) for key in keys) == total
        queued = await submit(case, None, reuse_input_from_job_id=job,
                              expected_workflow_revision=state(case)["workflow_revision"])
        await run(case, queued["job_id"])
        assert "retry_from" not in operation(case, queued["job_id"]).payload
        assert sorted(gets) == sorted(keys) and case.calls == Counter([1, 2, 1, 2])
    finally:
        get_storage.cache_clear()


@pytest.mark.asyncio
async def test_authenticated_linked_task_upload_locks_questions_only_after_admission(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.auth import create_token
    case = teacher(monkeypatch, fail=2)
    original = case.task
    app = FastAPI()
    app.include_router(tasks.router)
    app.dependency_overrides[tasks.get_scoped_expert_registry] = lambda: case.registry
    token = create_token(case.user.id, "teacher", auth_version=0)
    http = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    created = http.post("/tasks/", json={"name": "Second", "question_source_task_id": original})
    assert created.status_code == 200, created.text
    case.task = created.json()["task_id"]
    data, total = archive()
    files = {"file": ("class.zip", data, "application/zip")}
    url = f"/tasks/{case.task}"
    monkeypatch.setattr(settings, "unfinished_source_quota_bytes", total - 1)
    assert http.post(url + "/parse_submissions", files=files).status_code >= 400
    assert not http.get(f"/tasks/{original}").json()["linked_questions_locked"]
    monkeypatch.setattr(settings, "unfinished_source_quota_bytes", total)
    job = http.post(url + "/parse_submissions", files=files).json()["job_id"]
    assert http.get(f"/tasks/{original}").json()["linked_questions_locked"]
    await run(case, job)
    await retire()
    reads, unpacked = watch_reads(monkeypatch)
    retry_job = http.post(url + f"/submission-recognition/{job}/retry", json={
        "expected_workflow_revision": state(case)["workflow_revision"]}).json()["job_id"]
    await run(case, retry_job)
    assert not unpacked and len(reads) == 1 and case.calls == Counter([1, 2, 2])
    assert not http.get(f"/tasks/{original}").json()["student_data"]


@pytest.mark.asyncio
async def test_delete_does_not_wait_for_recognition_response(monkeypatch):
    case = teacher(monkeypatch)
    data, total = archive(1)
    job = (await submit(case, data))["job_id"]
    started, release = asyncio.Event(), asyncio.Event()
    answer = case.registry.provider.ainvoke.side_effect

    async def hold(messages):
        started.set()
        await release.wait()
        return await answer(messages)

    case.registry.provider.ainvoke.side_effect = hold
    pending = asyncio.create_task(run(case, job))
    try:
        await asyncio.wait_for(started.wait(), 10)
        await retire()
        manifest = operation(case, job).payload["class_zip"]
        assert not get_storage().exists(originals(case)[manifest["id"]].storage_key)
        assert get_storage().exists(manifest["members"]["0"]["key"])
        assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total
        assert not pending.done()
    finally:
        release.set()
        await pending
    assert case.calls == Counter([1]) and operation(case, job).status == "done"


@pytest.mark.asyncio
async def test_rollback_keeps_reservation_until_failed_object_delete_is_retried(monkeypatch):
    from backend.tests.test_source_cleanup import _reservation_worker, _drain

    case = teacher(monkeypatch)
    data, total = archive()
    storage = get_storage()
    keys = []

    def blocked(key):
        keys.append(key)
        raise OSError("interrupted delete")

    def stale(**kwargs):
        raise VersionConflict("stale")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "delete", blocked)
        patch.setattr(task_facade, "activate_workflow_operation_atomic", stale)
        assert (await submit(case, data)).status_code == 409
    assert len(keys) == 1 and storage.exists(keys[0]) and not originals(case)
    usage = tasks.get_source_storage_usage(case.user)
    assert usage["used_bytes"] == usage["reserved_bytes"] == usage["cleanup_pending_bytes"] == total
    with session_scope() as session:
        reservation = session.scalar(select(file_repository.SourceStorageReservationRecord).where(
            file_repository.SourceStorageReservationRecord.quota_owner_id == case.user.id))
        collector = session.get(workflows.WorkflowOperationRecord, reservation.operation_id)
        assert collector.payload["object_size_bytes"] == len(data)
        collector.expires_at = 0
    worker = _reservation_worker()
    try:
        assert await worker.poll_once()
        await _drain(worker)
    finally:
        await worker.shutdown()
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == 0 and not storage.exists(keys[0])


@pytest.mark.asyncio
async def test_grading_retains_members_even_when_temporary_delete_is_pending(monkeypatch):
    case = teacher(monkeypatch)
    data, total = archive()
    await run(case, (await submit(case, data))["job_id"])
    await grade_and_retain(case, monkeypatch)
    usage = tasks.get_source_storage_usage(case.user)
    assert usage["used_bytes"] == total and usage["temporary_zip_cleanup_bytes"] == len(data)
    await retire()
    assert all(get_storage().exists(f.storage_key) == (f.source_quota_bytes > 0) for f in originals(case).values())
    assert tasks.get_source_storage_usage(case.user)["temporary_zip_cleanup_bytes"] == 0
