"""Full-size teacher uploads. Set SMARTAI_RUN_CLASS_ZIP_CAPACITY=1 for this slower test.

Real ZIP / PDF processing, storage, queue, heartbeat and retries. Only the
provider and the host memory readings are simulated. This is not an RSS test.
"""
import asyncio
from collections import Counter
import json
import os
import random
import re
from types import SimpleNamespace
import zipfile

from fastapi import UploadFile
import pytest
from starlette.datastructures import Headers

from backend.api import tasks
from backend.db import workflow_repository
from backend.llm import concurrency
from backend.services import task_facade
from backend.services.workflow_worker import WorkflowWorker
from backend.tests.test_submission_incremental import _registry
from backend.tests.test_task_background_workflows import _BackgroundTasks, _seed_task
from backend.tools import file_processing

MIB = 1024**2


def _class_archive(path, count):
    import pymupdf

    noise = random.Random(475).randbytes(15 * MIB)
    expanded = 0
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as pack:
        for i in range(count):
            # The 14-file case approaches both byte ceilings. The 125-file
            # case exercises repeated admission after the memory dip.
            size = (15 if i < 13 else 5) * MIB - 64 if count == 14 else 1_086_800
            random_size = size if count == 125 or i < 9 else 14 * MIB if i == 9 else 0
            padding = noise[:random_size].ljust(size, b" ")
            with pymupdf.open() as doc:
                doc.new_page().insert_text((60, 60), f"StudentCode{i}. Question 1. This is my sample answer.")
                ref = doc.get_new_xref()
                doc.update_object(ref, "<< >>")
                doc.update_stream(ref, padding, compress=False)
                excess = len(doc.tobytes()) - size
                doc.update_stream(ref, padding[:-excess], compress=False)
                data = doc.tobytes()
            pack.writestr(f"S{i}_Student{i}.pdf", data)
            expanded += len(data)
    assert (145 if count == 14 else 125) * MIB < path.stat().st_size <= 150 * MIB
    assert (199 if count == 14 else 125) * MIB < expanded <= 200 * MIB


async def _run_job():
    # Directly calling the handler loses the lease on a long batch.
    worker = WorkflowWorker(handlers={"submission_recognition": task_facade.run_durable_submission_recognition},
                            claim_batch_size=1, max_in_flight=1)
    try:
        assert await worker.poll_once() == 1
        async with asyncio.timeout(480):
            while worker.in_flight_count:
                await asyncio.sleep(0.1)
    finally:
        await worker.shutdown()


@pytest.mark.skipif(os.environ.get("SMARTAI_RUN_CLASS_ZIP_CAPACITY") != "1",
                    reason="explicit full-size class ZIP benchmark")
@pytest.mark.asyncio
@pytest.mark.parametrize("count", [14, 125])
async def test_teacher_upload_at_capacity_and_failed_only_retry(tmp_path, monkeypatch, count):
    available = 910
    monkeypatch.setattr(concurrency, "read_memory", lambda: (available * MIB, 1906 * MIB))
    monkeypatch.setattr(concurrency, "memory_pressure_clear", lambda: True)
    owner, task = _seed_task(with_question=True)
    calls, reads = Counter(), Counter()

    async def answer(messages):
        nonlocal available
        available = 550
        index = int(re.search(r"StudentCode([0-9]+)", str(messages[-1].content)).group(1))
        calls[index] += 1
        return SimpleNamespace(content=json.dumps({
            "stu_id": f"S{index}", "stu_name": f"Student{index}",
            "stu_ans": [{"q_id": "q1", "number": "1", "type": "concept", "content": "Synthetic answer", "flag": []}],
        }))

    registry = _registry(monkeypatch, answer)
    path = tmp_path / "class.zip"
    _class_archive(path, count)
    with path.open("rb") as stream:
        result = await tasks.parse_submissions_endpoint(
            task_id=task, background_tasks=_BackgroundTasks(),
            file=UploadFile(stream, filename="class.zip", size=path.stat().st_size,
                            headers=Headers({"content-type": "application/zip"})),
            roster_file=None, identity_mode="filename", recognition_provider_id=None, replace_confirmed=False,
            current=SimpleNamespace(id=owner, auth_scope="user"), registry=registry)
    job = result["job_id"]
    assert workflow_repository.get_operation(job, owner_id=owner).payload["large_class_zip"]
    read = file_processing._read_archive_member

    def read_member(stream, maximum):
        reads[stream.name] += 1
        if count == 125 and stream.name == "S3_Student3.pdf" and reads[stream.name] == 1:
            raise RuntimeError("submission_archive_processing_unavailable")
        return read(stream, maximum)

    monkeypatch.setattr(file_processing, "_read_archive_member", read_member)
    await _run_job()
    expected = Counter(f"S{i}_Student{i}.pdf" for i in range(count))
    assert reads == expected
    if count == 125:
        state = task_facade.get_task(task_id=task, owner_id=owner)
        assert state["submission_source_summary"]["parsed"] == 124
        assert calls == Counter(i for i in range(count) if i != 3)
        await tasks.retry_submission_recognition_endpoint(
            task_id=task, job_id=job, background_tasks=_BackgroundTasks(),
            request=tasks.RetrySubmissionRecognitionRequest(expected_workflow_revision=state["workflow_revision"]),
            current=SimpleNamespace(id=owner), registry=registry)
        await _run_job()
        expected["S3_Student3.pdf"] += 1
        assert reads == expected
    final = task_facade.get_task(task_id=task, owner_id=owner)
    assert final["submission_source_summary"]["parsed"] == count
    assert calls == Counter(range(count))
