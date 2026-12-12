"""No provider calls, machine memory pressure, paid requests or external stores."""
import asyncio
import gc
import io
import weakref
from contextvars import ContextVar
from types import SimpleNamespace as NS

import pytest

from backend.knowledge import index
from backend.llm.concurrency import ModelScheduler, workload_finished
from backend.llm.host_capacity import HostCapacity
from backend.services import submission_page_window as pages
from backend.services import submission_source_pipeline as pipeline
from backend.services.source_files import _open_for_inspection
from backend.services.submission_work_budget import SubmissionWorkBudget, _current
from backend.storage.base import StorageUnavailable
from backend.storage.object import S3Storage
from backend.tests.test_automatic_model_scheduling import FakeClock, FakeHost, call, cleanup, turns

MIB = 1024**2


@pytest.mark.asyncio
async def test_handoff_reclaims_at_590_then_rereads_before_new_batch(monkeypatch):
    clock, host = FakeClock(), FakeHost()
    available, attempts = [850], []

    def reclaim():
        attempts.append(clock())
        available[0] += 48
        return True

    scheduler = ModelScheduler(clock=clock, host_capacity=host, pressure_clear=lambda: False,
                               memory_reader=lambda: (available[0] * MIB, 1906 * MIB),
                               memory_reclaimer=reclaim)
    monkeypatch.setattr(asyncio.get_running_loop(), "_smartai_model_scheduler", scheduler, raising=False)
    first = await scheduler.acquire(**call())
    available[0] = 590
    workload_finished()
    assert not attempts  # Another call still holds its full reservation.
    first.release()
    workload_finished()
    assert attempts == [100] and scheduler.memory_sample[0] == 638 * MIB
    available[0] = 590  # A concurrent upload spent the recovered space.
    tasks = [asyncio.create_task(scheduler.acquire(**call(memory=34 * MIB))) for _ in range(3)]
    try:
        await turns()
        assert scheduler.active == 2 and attempts == [100]
        assert scheduler.queue[0].blockers == {"memory"}
        tasks[0].result().release()
        await turns()
        assert tasks[2].result().blockers == {"memory"}
    finally:
        await cleanup(tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("after_drain, expected", [(450, 1), (380, 0), (850, 3)])
async def test_queue_resamples_once_when_a_busy_low_sample_becomes_idle(after_drain, expected):
    clock, host = FakeClock(), FakeHost()
    available, reads = [700], []

    def read():
        reads.append(available[0])
        return available[0] * MIB, 1906 * MIB

    scheduler = ModelScheduler(clock=clock, host_capacity=host, memory_reader=read,
                               pressure_clear=lambda: True, memory_reclaimer=lambda: False)
    first = await scheduler.acquire(**call(memory=40 * MIB))
    available[0] = 450
    clock.advance(5, scheduler)
    tasks = [asyncio.create_task(scheduler.acquire(**call(memory=40 * MIB))) for _ in range(3)]
    try:
        await turns()
        assert scheduler.active == 1 and not any(t.done() for t in tasks)
        available[0] = after_drain
        first.release()
        await turns()
        assert scheduler.active == host.active == expected
        assert len(reads) == (4 if expected == 1 else 3)  # One extra check for exclusive mode.
        assert len(scheduler.budgets["model"].starts) == 1 + expected
    finally:
        first.release()
        await cleanup(tasks)


@pytest.mark.asyncio
async def test_early_reclaim_only_spends_verified_headroom():
    available = [590]
    def reclaim():
        available[0] += 48
        return True
    scheduler = ModelScheduler(clock=FakeClock(), host_capacity=FakeHost(), memory_reclaimer=reclaim,
                               memory_reader=lambda: (available[0] * MIB, 1906 * MIB))
    tasks = [asyncio.create_task(scheduler.acquire(**call(memory=34 * MIB))) for _ in range(4)]
    try:
        await turns()
        assert scheduler.active == 3
        assert scheduler.memory_peak_budget == 126 * MIB
    finally:
        await cleanup(tasks)


def test_short_job_handoff_can_trim_without_repeating_gc(monkeypatch):
    clock, available, events = FakeClock(), [590], []
    def trim():
        events.append("trim")
        available[0] += 45
        return True
    monkeypatch.setattr("backend.llm.concurrency.trim_idle_pages", trim)
    scheduler = ModelScheduler(clock=clock, host_capacity=FakeHost(), pressure_clear=lambda: False,
                               memory_reader=lambda: (available[0] * MIB, 1906 * MIB),
                               memory_reclaimer=lambda: events.append("gc") or True)
    scheduler._memory_slot_limit(34 * MIB, clock())
    clock.now += 8
    scheduler.after_workload()
    scheduler.after_workload()
    assert events == ["gc", "trim"]
    assert scheduler.memory_sample[0] == 635 * MIB
    assert scheduler.memory_peak_budget == 123 * MIB


@pytest.mark.asyncio
async def test_shared_provider_reports_only_observed_admission_categories(monkeypatch, caplog):
    from backend.llm.shared_request_timing import SharedRequestTiming
    from backend.models import ProviderConfig
    from backend.tests.test_automatic_model_scheduling import RecordingProvider

    clock = FakeClock()
    scheduler = ModelScheduler(clock=clock, host_capacity=FakeHost(), memory_reader=lambda: (590 * MIB, 1906 * MIB),
                               memory_reclaimer=lambda: False)
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    provider = RecordingProvider(ProviderConfig(provider_type="openai", model="offline-admission",
                                 api_key="never-log-this", scheduling_owner="private-owner", rpm=0), clock, [])
    provider._shared_request_timing = SharedRequestTiming("offline-charge")
    caplog.set_level("INFO", logger="backend.llm.providers")
    first = await scheduler.acquire(**call(memory=60 * MIB))
    async def send():
        async with provider._call_capacity([NS(content="private-prompt")]):
            pass
    task = asyncio.create_task(send())
    try:
        await turns()
        assert scheduler.queue[0].blockers == {"memory"}
    finally:
        first.release()
        await asyncio.wait_for(task, 2)
    logs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("shared_admission ")]
    assert logs == ["shared_admission charge_id=offline-charge gates=memory estimated_kib=32768"]


@pytest.mark.asyncio
async def test_grant_drops_readiness_callback_without_waiting_for_gc():
    scheduler = ModelScheduler(clock=FakeClock(), host_capacity=FakeHost(), memory_reader=lambda: None)
    def ready():
        return True
    ref = weakref.ref(ready)
    lease = await scheduler.acquire(**call(ready=ready))
    del ready
    await turns()
    try:
        assert ref() is None
    finally:
        lease.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("risk", ["none", "pressure", "dip", "other_worker", "late_drop", "stale"])
async def test_busy_increase_needs_sustained_headroom_and_host_recheck(tmp_path, risk):
    clock, state = FakeClock(), NS(available=590, quiet=True)
    host = HostCapacity(tmp_path / "slots")
    other = HostCapacity(host.directory)
    external = None

    def read():
        result = state.available * MIB, 1906 * MIB
        if risk == "late_drop" and clock() == 115:
            state.available = 577  # Third good reading, bad final pre-send reading.
        return result

    scheduler = ModelScheduler(clock=clock, host_capacity=host, memory_reader=read,
                               pressure_clear=lambda: state.quiet, memory_reclaimer=lambda: False)
    tasks = [asyncio.create_task(scheduler.acquire(**call(memory=34 * MIB))) for _ in range(5)]
    try:
        await turns(25)
        assert scheduler.active == 2
        if risk == "other_worker":
            external = other.try_acquire()
            assert external is not None
        for step in range(3):
            state.available = 610 if risk == "dip" and step == 1 else 850
            state.quiet = not (risk == "pressure" and step == 1)
            clock.advance(11 if risk == "stale" and step == 2 else 5, scheduler)
            await turns(15)
            if step < 2:
                assert scheduler.active == 2
        expected = 3 if risk == "none" else 2
        assert scheduler.active == len(scheduler.budgets["model"].starts) == expected
        assert scheduler.memory_active == expected * 34 * MIB
        assert scheduler.memory_peak_budget == 78 * MIB
        if risk == "none":
            for _ in range(3):
                clock.advance(5, scheduler)
                await turns(10)
            assert scheduler.active == 4
            state.quiet = False
            clock.advance(5, scheduler)
            await turns(10)
            tasks[0].result().release()
            await turns(10)
            assert scheduler.active == 3 and not tasks[-1].done()
    finally:
        if external:
            external.release()
        await cleanup(tasks)
        assert scheduler.active == scheduler.memory_active == 0
        with other.try_acquire_idle() as exclusive:
            assert exclusive is not None
        host.close()
        other.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_cost, next_cost", [(33, 35), (224, 32)])
async def test_recovered_lane_handles_size_changes_without_bursting(tmp_path, initial_cost, next_cost):
    clock, available = FakeClock(), [590]
    host = HostCapacity(tmp_path / "slots")
    scheduler = ModelScheduler(clock=clock, host_capacity=host,
                               memory_reader=lambda: (available[0] * MIB, 1906 * MIB),
                               pressure_clear=lambda: True, memory_reclaimer=lambda: False)
    tasks = [asyncio.create_task(scheduler.acquire(**call(memory=cost * MIB)))
             for cost in (34, 34, initial_cost, next_cost, next_cost, next_cost)]
    try:
        await turns()
        assert scheduler.active == 2
        available[0] = 850
        for _ in range(3):
            clock.advance(5, scheduler)
            await turns()
        assert scheduler.active == 3 and tasks[2].done()
        tasks[2].result().release()
        await turns()
        # Allow the next image to be a little larger. A much smaller one
        # cannot turn a single recovered lane into a burst of new starts.
        assert scheduler.active == 3 and tasks[3].done()
        assert not any(t.done() for t in tasks[4:])
        assert scheduler.memory_active == (68 + next_cost) * MIB
        assert len(scheduler.budgets["model"].starts) == 4
    finally:
        await cleanup(tasks)
        host.close()


@pytest.mark.asyncio
async def test_saturated_endpoint_keeps_verified_lane_but_rechecks_before_reuse(tmp_path):
    clock, available = FakeClock(), [590]
    host = HostCapacity(tmp_path / "slots")
    scheduler = ModelScheduler(clock=clock, host_capacity=host,
                               memory_reader=lambda: (available[0] * MIB, 1906 * MIB),
                               pressure_clear=lambda: True, memory_reclaimer=lambda: False)
    tasks = [asyncio.create_task(scheduler.acquire(**dict(call(memory=34 * MIB), endpoint_limit=3)))
             for _ in range(5)]
    try:
        await turns()
        available[0] = 850
        for _ in range(3):
            clock.advance(5, scheduler)
            await turns()
        assert scheduler.active == 3
        # The endpoint is full, so no memory sample is needed until it drains.
        clock.advance(25, scheduler)
        tasks[0].result().release()
        await turns()
        assert scheduler.active == 3 and tasks[3].done()
        available[0] = 570
        tasks[1].result().release()
        await turns()
        assert scheduler.active == 2 and not tasks[4].done()
    finally:
        await cleanup(tasks)
        host.close()


@pytest.mark.asyncio
async def test_pump_and_refresh_do_not_keep_request_bindings(monkeypatch):
    scheduler = ModelScheduler(clock=FakeClock(), host_capacity=FakeHost(), memory_reader=lambda: None)
    class Payload:
        pass
    var = ContextVar("evidence", default=None)
    value = Payload()
    ref = weakref.ref(value)
    token = var.set(value)
    scheduler._adaptive_sources["test"] = (None, "test")
    observed = []

    async def refresh():
        observed.append(var.get())
    monkeypatch.setattr(scheduler, "refresh_adaptive", refresh)
    try:
        async with scheduler.lease(**call()):
            assert var.get() is value
    finally:
        var.reset(token)
    del value
    await turns()
    gc.collect()
    assert observed == [None] and scheduler.pump.done() and ref() is None


@pytest.mark.asyncio
async def test_image_window_adapts_and_does_not_lose_capacity_on_cancel(monkeypatch):
    monkeypatch.setattr(pages, "read_memory", lambda: (590 * MIB, 1906 * MIB))
    scheduler = NS(active=2, queue=[])
    monkeypatch.setattr(asyncio.get_running_loop(), "_smartai_model_scheduler", scheduler, raising=False)
    budget = SubmissionWorkBudget("batch", operation_type="submission_recognition")
    token = _current.set(budget)
    stop = asyncio.Event()
    entered = []

    async def read(i):
        async with pages.preparing_page():
            entered.append(i)
            await stop.wait()

    tasks = [asyncio.create_task(read(i)) for i in range(24)]
    try:
        await turns()
        window = budget.page_window
        assert len(entered) == window.active == 4
        tasks[0].cancel()
        tasks[4].cancel()  # A simultaneous release can skip this cancelled turn.
        await turns()
        assert entered[-1] == 5
        scheduler.active = 5
        tasks[1].cancel()
        await turns()
        assert window.active == 10
        monkeypatch.setattr(pages, "read_memory", lambda: (760 * MIB, 1906 * MIB))
        window.sample_at = -float("inf")
        tasks[2].cancel()
        await turns()
        assert window.active == 20
        scheduler.queue = [NS(memory=60 * MIB) for _ in range(8)]
        assert window.limit() == 7
        budget.expire()
        await turns()
        assert not window.waiting
    finally:
        stop.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        _current.reset(token)
    assert not any(isinstance(result, ValueError) for result in results)
    assert window.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("available, first_result", [(735, "ok"), (735, "cancel"), (735, "error"), (950, "ok")])
async def test_only_first_low_memory_render_is_serialized(monkeypatch, available, first_result):
    monkeypatch.setattr(pages, "read_memory", lambda: (available * MIB, 1906 * MIB))
    budget = SubmissionWorkBudget("batch", operation_type="submission_recognition")
    token = _current.set(budget)
    entered, events, responses = [], [asyncio.Event() for _ in range(4)], asyncio.Event()

    async def page(i):
        async with pages.preparing_page():
            async with pages.rendering_page():
                entered.append(i)
                await events[i].wait()
                if not i and first_result == "error":
                    raise ValueError("synthetic render failure")
            await responses.wait()

    tasks = [asyncio.create_task(page(i)) for i in range(4)]
    try:
        await turns()
        assert entered == ([0] if available == 735 else [0, 1, 2, 3])
        if first_result == "cancel":
            tasks[0].cancel()
        else:
            events[0].set()
        await turns()
        if first_result != "ok":
            assert entered == [0, 1]
            events[1].set()
            await turns()
        # Neither a model response nor the end of a page should be needed.
        assert entered == [0, 1, 2, 3]
        assert not any(t.done() for t in tasks[1:])
    finally:
        for event in events:
            event.set()
        responses.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        _current.reset(token)
    assert results[1:] == [None] * 3
    assert isinstance(results[0], {"cancel": asyncio.CancelledError, "error": ValueError, "ok": type(None)}[first_result])
    assert not budget.page_window.first_render.locked() and budget.page_window.active == 0


@pytest.mark.asyncio
async def test_eager_archive_released_before_waiting_for_a_model(monkeypatch):
    from backend.services.submission_work_budget import submission_work_budget

    class Archive(bytearray):
        pass
    original = Archive(b"archive")
    ref = weakref.ref(original)
    observed = []
    async def store(**kwargs):
        return NS(id="container")
    async def register(**kwargs):
        return "source", "stored"
    def unpack(content, *args, **kwargs):
        assert content is ref()
        return [pipeline.RawUploadSource(filename="one.txt", content=b"text", content_type="text/plain")]
    async def read(raw, *_):
        await turns()
        gc.collect()
        observed.append((ref() is None, raw.content))
        return NS(text="done", recognition={})
    monkeypatch.setattr(pipeline, "validate_submission_upload", lambda *args, **kwargs: None)
    monkeypatch.setattr(pipeline, "_persist_archive_container", store)
    monkeypatch.setattr(pipeline, "_persist_and_register", register)
    monkeypatch.setattr(pipeline, "extract_raw_files_from_archive", unpack)
    work = submission_work_budget(pipeline.prepare_submission_sources)(
        content=original, filename="test.zip", content_type="application/zip", owner_id="owner",
        task_id="task", job_id="job", job_attempt=1, ocr_skill=None, recognition_reader=read)
    del original
    token = _current.set(SubmissionWorkBudget("job", operation_type="submission_recognition"))
    try:
        result = await work
        assert result[0].text == "done" and observed == [(True, b"text")]
    finally:
        _current.reset(token)


@pytest.mark.asyncio
async def test_pipeline_releases_streamed_text_and_keeps_order(monkeypatch):
    async def persist(**kwargs):
        return "source", "original"
    async def read(*_):
        return NS(text="complete", recognition={"pages": [1]})
    seen = []
    async def publish(source):
        assert source.text == "complete" and source.recognition == {"pages": [1]}
        seen.append(weakref.ref(source))
    monkeypatch.setattr(pipeline, "_persist_and_register", persist)
    sources = await pipeline.prepare_submission_sources(
        content=b"test", filename="test.txt", content_type="text/plain",
        owner_id="owner", task_id="task", job_id="job", job_attempt=1,
        ocr_skill=None, recognition_reader=read, on_source_ready=publish, retain_payloads=False)
    await turns()
    gc.collect()
    assert seen[0]() is None
    assert [(s.source_id, s.text, s.recognition) for s in sources] == [("source", None, None)]


@pytest.mark.parametrize("status,length,content_range,expected", [
    (206, 4096, "bytes 0-4095/20971520", 20971520), (206, 17, "bytes 0-16/17", 17),
    (200, 20971520, None, 20971520), (206, 4096, None, None),
    (206, 4096, "bytes 1-4096/12345", None), (206, 4096, "bytes 0-4095/20", None),
    (206, 50, "bytes 0-49/50000", None),
])
def test_preview_reads_only_bounded_prefix_and_closes_body(status, length, content_range, expected):
    class Body(io.BytesIO):
        def read(self, size=-1):
            assert size == 4096
            return super().read(size)
    body = Body(b"x" * min(length, 4096))
    def get_object(**kwargs):
        assert kwargs["Range"] == "bytes=0-4095"
        return dict(Body=body, ContentLength=length, ContentRange=content_range,
                    ResponseMetadata={"HTTPStatusCode": status})
    storage = S3Storage.__new__(S3Storage)
    storage.bucket, storage.client = "bucket", NS(get_object=get_object)
    args = dict(storage=storage, stored=NS(storage_key="key", id="file", size_bytes=length), task_id="job")
    if expected is None:
        with pytest.raises(StorageUnavailable):
            _open_for_inspection(**args)
    else:
        assert _open_for_inspection(**args) == (b"x" * min(length, 4096), expected)
    assert body.closed


@pytest.mark.parametrize("size", [0, 20 * MIB])
def test_empty_preview_avoids_invalid_ranges_and_bounds_replacements(size):
    body = io.BytesIO(b"x" * min(size, 1))
    def get_object(**kwargs):
        assert "Range" not in kwargs
        return dict(Body=body, ContentLength=size, ResponseMetadata={"HTTPStatusCode": 200})
    storage = S3Storage.__new__(S3Storage)
    storage.bucket, storage.client = "bucket", NS(get_object=get_object)
    assert storage.inspect_prefix("key", 1, expect_empty=True) == (b"x" if size else b"", size)
    assert body.closed


def test_idle_index_expiration_preserves_active_readers_and_new_entries(monkeypatch):
    cache = index.KnowledgeIndexCache(ttl_seconds=10)
    now = [100]
    monkeypatch.setattr(index, "time", NS(monotonic=lambda: now[0]))
    monkeypatch.setattr(index, "load_index", lambda _: NS(size_bytes=123))
    active = cache.get("first", [])
    now[0] += 6
    fresh = cache.get("second", [])
    now[0] += 4
    cache.expire()
    assert cache.bytes == 123 and active.size_bytes == 123
    assert cache.get("second", []) is fresh
    now[0] += 6
    cache.expire()
    assert cache.bytes == 0 and not cache._items


@pytest.mark.asyncio
async def test_periodic_index_cleanup_without_another_lookup(monkeypatch):
    from backend.services import question_sources
    cache = index.KnowledgeIndexCache(ttl_seconds=0)
    monkeypatch.setattr(index, "INDEX_CACHE", cache)
    monkeypatch.setattr(index, "load_index", lambda _: NS(size_bytes=100))
    cache.get("test", [])
    assert cache.bytes == 100
    async def one_tick(delay):
        assert delay == 30
        if not cache.bytes:
            raise asyncio.CancelledError
    monkeypatch.setattr(question_sources.asyncio, "sleep", one_tick)
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(3):
            await question_sources.expire_recognition_cache()
    assert cache.bytes == 0
