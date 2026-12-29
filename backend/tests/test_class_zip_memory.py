"""Class ZIP admission must not turn a memory sample into a row of failed files."""
import asyncio
import gc
import io
import threading
from types import SimpleNamespace
import zipfile

import pytest

from backend.llm import concurrency
from backend.services import class_zip_capacity, submission_source_pipeline as pipeline
from backend.services.submission_archive_ownership import archive_code_paths
from backend.services.submission_work_budget import SubmissionWorkBudget, _current
from backend.tests.test_archive_content_detection import PDF
from backend.tests.test_media_evidence_worker import encoded_image
from backend.tools import class_zip_memory as memory, file_processing as files
from backend.tools.pdf_evidence import ImagePrepareRequest, read_image_evidence

MIB = memory.MIB


@pytest.fixture
def host(monkeypatch):
    sample = SimpleNamespace(available=730, total=1906, quiet=True)
    monkeypatch.setattr(concurrency, "read_memory", lambda: (sample.available * MIB, sample.total * MIB))
    monkeypatch.setattr(concurrency, "memory_pressure_clear", lambda: sample.quiet)
    monkeypatch.setattr(files, "SUBMISSION_ARCHIVE_MAX_EXPANDED_BYTES", 100)
    token = memory.LARGE_CLASS_ZIP.set(True)
    try:
        yield sample
    finally:
        memory.LARGE_CLASS_ZIP.reset(token)


def archive(entries):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as pack:
        for name, payload in entries:
            pack.writestr(name, payload)
    return data.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("dip", [767, 730, 640, 550])
async def test_every_member_is_actually_read_after_a_dip(host, monkeypatch, dip):
    host.available = 900
    body = archive((f"{n}.pdf", PDF) for n in range(125))
    stored, attempted = [], []

    async def save_container(**kwargs):
        return SimpleNamespace(id="container")

    async def save(raw, order_index, **kwargs):
        stored.append((order_index, raw.content))
        return str(order_index), str(order_index)

    async def recognize(raw, file_id):
        attempted.append(int(file_id))
        if len(attempted) == 3:
            host.available = dip
        if file_id == "5":
            raise RuntimeError("pdf_processing_unavailable")
        return SimpleNamespace(text="read", recognition=None)

    monkeypatch.setattr(pipeline, "_persist_archive_container", save_container)
    monkeypatch.setattr(pipeline, "_persist_and_register", save)
    result = await asyncio.wait_for(pipeline.prepare_submission_sources(
        content=body, filename="class.zip", content_type="application/zip",
        owner_id="owner", task_id="task", job_id="job", job_attempt=1, ocr_skill=None,
        recognition_reader=recognize, large_zip_pdfs=True, source_concurrency=4,
    ), 10)
    assert sorted(stored) == [(n, PDF) for n in range(125)]
    assert sorted(attempted) == list(range(125))
    assert [s.source_id for s in result if s.pre_error_code] == ["5"]
    assert result[5].pre_error_code == "pdf_processing_unavailable" and result[5].retryable


@pytest.mark.asyncio
async def test_large_zip_overlaps_pdf_model_wait_only_after_render(host, monkeypatch):
    from contextlib import asynccontextmanager

    from backend.services import question_sources, task_facade
    from backend.tests.test_class_zip_lifecycle import teacher, submit, operation, run, state
    from backend.tests.test_recognition_executor import pdf
    from backend.tests.test_recognition_recheck import Engine
    from backend.tests.test_recognition_response_deadlines import AdmittedEngine

    monkeypatch.setattr(task_facade, "SUBMISSION_UPLOAD_MAX_BYTES", 100)
    case = teacher(monkeypatch)
    answers = [f"StudentCode{i}. 1. A synthetic answer for this class." for i in (1, 2)]
    engines = []
    both_sent = asyncio.Barrier(2)

    class WaitingEngine(Engine):
        async def recognize(self, request):
            await both_sent.wait()
            return await super().recognize(request)

    @asynccontextmanager
    async def engine(**kwargs):
        model = WaitingEngine(initial=[answers[len(engines)]], decision="keep_visual")
        engines.append(model)
        yield AdmittedEngine(model)

    monkeypatch.setattr(question_sources, "recognition_engine", engine)
    body = archive((f"S{i}_Student{i}.pdf", pdf(1, text=text)) for i, text in enumerate(answers, 1))
    job = (await submit(case, body))["job_id"]
    assert operation(case, job).payload["large_class_zip"]
    await asyncio.wait_for(run(case, job), 20)
    assert [len(e.reads) for e in engines] == [1, 1]
    assert case.calls == {1: 1, 2: 1}
    assert state(case)["submission_source_summary"]["parsed"] == 2


@pytest.mark.asyncio
async def test_pdf_overlap_requires_successful_render_and_quiet_headroom(host):
    from backend.services.submission_page_window import rendering_page

    readers = class_zip_capacity.ClassZipReaders()

    async def enter(pdf):
        async with readers.slot(pdf=pdf):
            return readers.active

    async def blocked(pdf=True):
        task = asyncio.create_task(enter(pdf))
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async with readers.slot(pdf=True):
        with pytest.raises(ValueError):
            async with rendering_page():
                raise ValueError("invalid page")
        await blocked()
        async with rendering_page():
            await blocked()
        await blocked(pdf=False)
        host.quiet = False
        await blocked()
        host.quiet = True
        host.available = 677
        await blocked()
        host.available = 678
        assert await asyncio.wait_for(enter(True), 1) == 2
        async with readers.slot(pdf=True):
            async with rendering_page():
                pass
            host.available = 741
            await blocked()
            host.available = 742
            async with readers.slot(pdf=True):
                async with rendering_page():
                    pass
                host.available = 900
                await blocked()
    assert readers.active == 0 and not readers.preparing and memory.PDF_RENDERED.get() is None


@pytest.mark.asyncio
async def test_mixed_members_preserve_type_bytes_and_ownership(host):
    host.available = 550
    image = encoded_image()
    code = b"def answer():\n    return 42\n"
    items = [("S1/Q1.py", code), ("S2/Q1.md", b"```python\n" + code + b"```"),
             ("S3/scan.PNG", image), ("S4/scan.pdf", PDF)]
    members = files.extract_raw_files_from_archive(archive(items), "class.zip",
        large_zip_pdfs=True, defer_class_pdfs=True)
    paths = await archive_code_paths(members, {"q1": {"type": "programming"}})
    assert paths == {"S1/Q1.py", "S2/Q1.md"}
    assert members[1].content and all(members[n].content is None for n in (0, 2, 3))
    actual = [m.load_pdf() if m.load_pdf else m for m in members]
    assert [(m.filename, m.content) for m in actual] == items
    assert [m.content_type for m in actual[2:]] == ["image/png", "application/pdf"]

    # A non-programming task can spool the container and release its bytes
    # before starting any member, including a Markdown attachment.
    host.available = 400
    deferred = files.extract_raw_files_from_archive(archive(items), "class.zip",
        large_zip_pdfs=True, defer_class_pdfs=True, defer_class_text=True)
    assert all(m.content is None for m in deferred)
    host.available = 550
    assert [(m.filename, m.load_pdf().content) for m in deferred] == items


def test_anonymous_spool_lifetime_and_io_fallback(host, monkeypatch, tmp_path):
    stream = memory.tempfile.TemporaryFile(dir=tmp_path)
    monkeypatch.setattr(memory, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(memory.tempfile, "TemporaryFile", lambda **kw: stream)
    pack = archive([("first.pdf", PDF), ("second.pdf", PDF)])
    reader = memory.deferred_reader(pack)
    assert reader.fp is stream and reader.read("first.pdf") == PDF
    del reader
    gc.collect()
    assert stream.closed

    def disk_full(**kw):
        raise OSError("no temporary space")

    monkeypatch.setattr(memory.tempfile, "TemporaryFile", disk_full)
    with memory.deferred_reader(pack) as reader:
        assert reader.read("second.pdf") == PDF


@pytest.mark.asyncio
async def test_wait_rechecks_pressure_and_does_not_leak_a_half_permit(host):
    slots = threading.BoundedSemaphore(2)
    host.quiet = False
    assert not memory.single_reader_available()
    assert memory.worker_plan(image=False) is None
    host.quiet = True
    host.available = 549
    wait = asyncio.create_task(memory.acquire_worker(slots, wait=True, image=True))
    await asyncio.sleep(0)
    assert not wait.done() and slots.acquire(False)
    host.available = 550
    assert await memory.acquire_worker(slots, wait=False) is None
    assert slots.acquire(False)
    slots.release()
    slots.release()
    assert await asyncio.wait_for(wait, 2) == (2, ("--image-workspace", "--class-zip"))
    assert not slots.acquire(False)
    slots.release()
    slots.release()
    assert memory.worker_plan(image=False) == (2, ("--class-zip",))
    host.available, host.quiet = 768, False
    assert memory.worker_plan(image=True) == (2, ("--image-workspace", "--class-zip"))
    host.total = 4096
    assert memory.worker_plan(image=False) is None
    host.available = 1600
    assert memory.worker_plan(image=False) == (1, ("--class-zip",))


@pytest.mark.asyncio
async def test_low_memory_cancellation_and_deadline_release_readers_and_slots(host):
    from backend.domain.errors import RecognitionError

    host.available = 480
    readers = class_zip_capacity.ClassZipReaders()
    slots = threading.BoundedSemaphore(2)

    async def read():
        async with readers.slot():
            return True

    task = asyncio.create_task(read())
    await asyncio.sleep(0)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert readers.active == 0
    budget = SubmissionWorkBudget("job")
    token = _current.set(budget)
    try:
        task = asyncio.create_task(memory.acquire_worker(slots, wait=True))
        await asyncio.sleep(0)
        budget.expire()
        with pytest.raises(RecognitionError):
            await asyncio.wait_for(task, 2)
    finally:
        _current.reset(token)
    assert slots.acquire(False) and slots.acquire(False)
    host.available = 730
    assert await asyncio.wait_for(read(), 2)


@pytest.mark.asyncio
async def test_real_image_worker_releases_both_permits_after_success_or_error(host, monkeypatch):
    from backend.domain.errors import PdfEvidenceError

    host.available = 550
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(files, "_PDF_EXTRACTION_SLOTS", slots)
    request = ImagePrepareRequest(content_type="image/png")
    with pytest.raises(PdfEvidenceError):
        await read_image_evidence(b"invalid", request)
    result = await read_image_evidence(encoded_image(), request)
    assert result.width == 12 and slots.acquire(False) and slots.acquire(False)
    assert not slots.acquire(False)


@pytest.mark.asyncio
async def test_low_memory_docx_is_exclusive_only_while_borrowing_headroom(host, monkeypatch):
    from backend.tests.test_docx_background_admission import word_document

    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(files, "_PDF_EXTRACTION_SLOTS", slots)
    launch = asyncio.create_subprocess_exec
    observed = []

    async def record(*args, **kwargs):
        free = slots.acquire(False)
        if free:
            slots.release()
        observed.append((free, "--class-zip" in args))
        return await launch(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    body = word_document("Synthetic answer")
    for host.available in (550, 768):
        assert await files._extract_docx_text(body) == "Synthetic answer"
    assert observed == [(False, True), (True, False)]
    assert slots.acquire(False) and slots.acquire(False) and not slots.acquire(False)


def test_stored_zip_exception_is_limited_to_reserved_recognition(host):
    from backend.domain.errors import DomainError

    host.available = 550
    assert not memory.single_reader_available(memory.IMAGE_BYTES + 1)
    class_zip_capacity.check_stored_read(150 * MIB)
    with pytest.raises(DomainError):
        class_zip_capacity.check_stored_read(150 * MIB, new_upload=True)
    host.quiet = False
    with pytest.raises(DomainError):
        class_zip_capacity.check_stored_read(150 * MIB)


@pytest.mark.asyncio
async def test_continuous_pressure_has_one_limit_across_native_and_reader_waits(host, monkeypatch):
    from backend.domain.errors import RecognitionError

    host.available = 549
    monkeypatch.setattr(memory, "MEMORY_WAIT_SECONDS", 0.01)
    slots = threading.BoundedSemaphore(2)
    async with class_zip_capacity.recognition_slot(SimpleNamespace()):
        with pytest.raises(RecognitionError, match="submission_memory_busy"):
            await asyncio.wait_for(memory.acquire_worker(slots, wait=True), 2)
        assert slots.acquire(False) and slots.acquire(False)
        readers = class_zip_capacity.ClassZipReaders()
        # The reader should not spend the same waiting allowance all over again.
        async with asyncio.timeout(0.5):
            with pytest.raises(RecognitionError, match="submission_memory_busy"):
                async with readers.slot():
                    pytest.fail("launched without memory")
    assert memory.MEMORY_WAIT.get() is None
    assert not class_zip_capacity.recognition_slot_busy()


@pytest.mark.asyncio
async def test_reader_resumes_after_transient_pressure(host):
    host.available = 530
    readers = class_zip_capacity.ClassZipReaders()

    async def read():
        async with readers.slot():
            return readers.active

    waiting = asyncio.create_task(read())
    await asyncio.sleep(0)
    assert not waiting.done()
    host.available = 700
    assert await asyncio.wait_for(waiting, 2) == 1
    assert not readers.paused and readers.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["container", "reader", "after_success", "after_invalid"])
async def test_unstarted_members_stay_pending_and_retry_really_reads_them(host, monkeypatch, where):
    from backend.services import class_zip_sources, task_facade
    from backend.tests.test_class_zip_lifecycle import teacher, submit, operation, run, retry, state

    monkeypatch.setattr(task_facade, "SUBMISSION_UPLOAD_MAX_BYTES", 100)
    monkeypatch.setattr(memory, "MEMORY_WAIT_SECONDS", 0.01)
    case = teacher(monkeypatch)
    body = archive((f"S{i}_Student{i}.txt", b"" if where == "after_invalid" and i == 1
                    else f"StudentCode{i}. 1. This is a synthetic test answer.".encode()) for i in range(1, 7))
    job = (await submit(case, body))["job_id"]
    assert operation(case, job).payload["large_class_zip"]
    original = pipeline._persist_and_register
    registered = []

    async def register(**kwargs):
        result = await original(**kwargs)
        registered.append(kwargs["order_index"])
        if where.startswith("after_") and len(registered) == 1:
            host.available = 480
        return result

    monkeypatch.setattr(pipeline, "_persist_and_register", register)
    if where == "container":
        monkeypatch.setattr(class_zip_capacity, "SUBMISSION_UPLOAD_MAX_BYTES", 100)
        host.available = 480
    if where == "reader":
        prepare = class_zip_sources.prepare_members

        def dip_after_preparation(*args):
            result = prepare(*args)
            host.available = 480
            return result

        monkeypatch.setattr(class_zip_sources, "prepare_members", dip_after_preparation)

    await asyncio.wait_for(run(case, job), 5)
    assert operation(case, job).error_code == "submission_memory_busy"
    summary = state(case)["submission_source_summary"]
    assert summary["uploaded"] == 6 and summary["pending"] == (5 if where.startswith("after_") else 6)
    assert summary["parsed"] == int(where == "after_success")
    assert summary["failed"] == int(where == "after_invalid")
    assert len(registered) == 6 - summary["pending"]
    assert not class_zip_capacity.recognition_slot_busy()
    assert not operation(case, job).payload["class_zip"].get("complete")
    host.available = 900
    if where == "reader":
        monkeypatch.setattr(class_zip_sources, "prepare_members", prepare)
    second = await retry(case, job)
    await run(case, second)
    assert sorted(registered) == list(range(6))
    assert case.calls == {i: 1 for i in range(1 if where != "after_invalid" else 2, 7)}
    assert state(case)["submission_source_summary"]["pending"] == 0


@pytest.mark.asyncio
async def test_memory_stop_keeps_unread_count_when_two_attempted_files_have_different_errors(host, monkeypatch):
    import pymupdf
    from backend.services import task_facade
    from backend.tests.test_class_zip_lifecycle import teacher, submit, operation, run, retry, state

    monkeypatch.setattr(task_facade, "SUBMISSION_UPLOAD_MAX_BYTES", 100)
    monkeypatch.setattr(memory, "MEMORY_WAIT_SECONDS", 0.01)
    case = teacher(monkeypatch)
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((60, 60), "StudentCode2. 1. This is a synthetic example answer.")
        body = archive([("S1_Student1.txt", b""), ("S2_Student2.pdf", pdf.tobytes()),
                        ("S3_Student3.txt", b"StudentCode3. 1. This is a synthetic example answer.")])
    job = (await submit(case, body))["job_id"]
    read = files._read_archive_member

    def dip_before_worker(stream, maximum):
        if stream.name.endswith(".pdf"):
            host.available = 480
        return read(stream, maximum)

    monkeypatch.setattr(files, "_read_archive_member", dip_before_worker)
    await run(case, job)
    assert operation(case, job).error_code == "submission_memory_busy"
    stopped = task_facade.task_state(task_id=case.task, owner_id=case.user.id)
    assert stopped["submission_source_summary"]["pending"] == 1
    assert [s["reason_code"] for s in stopped["submission_sources"]] == [
        "submission_source_empty", "submission_memory_busy"]
    assert stopped["error"] == state(case)["error"] == "submission_memory_busy"
    assert not case.calls

    host.available = 730
    monkeypatch.setattr(files, "_read_archive_member", read)
    await run(case, await retry(case, job))
    assert case.calls == {2: 1, 3: 1}
    summary = state(case)["submission_source_summary"]
    assert (summary["parsed"], summary["failed"], summary["pending"]) == (2, 1, 0)
