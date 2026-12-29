"""Admission behavior with deterministic clocks and no network/model spend."""

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage

from backend.llm.concurrency import (
    HARD_LIMIT, MEMORY_PER_CALL, ModelScheduler, initial_concurrency, memory_pressure_clear,
    quota_key, review_save_priority, target_concurrency,
)
from backend.llm.providers import (
    BaseProvider, GeminiProvider, ProviderRequestError, SafeRelayProvider, ZhipuProvider,
)
from backend.models import ProviderConfig


class FakeClock:
    now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds, scheduler):
        self.now += seconds
        scheduler.wake.set()


class FakeHostLease:
    def __init__(self, host):
        self.host, self.released = host, False

    def release(self):
        if not self.released:
            self.released = True
            self.host.active -= 1


class FakeHost:
    def __init__(self, capacity=1000):
        self.capacity = capacity
        self.active = self.peak = 0
        self.failure = False

    def try_acquire(self, limit):
        if self.failure:
            raise RuntimeError("synthetic host failure")
        if self.active >= min(self.capacity, limit):
            return None
        self.active += 1
        self.peak = max(self.peak, self.active)
        return FakeHostLease(self)

    def try_acquire_idle(self):
        return self.try_acquire(1)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def host():
    return FakeHost()


@pytest.fixture
def scheduler(clock, host):
    return ModelScheduler(clock=clock, host_capacity=host, memory_reader=lambda: None)


@pytest.fixture(autouse=True)
def isolated_endpoint_breakers():
    from backend.llm import providers
    providers._ENDPOINT_BREAKERS.clear()
    yield
    providers._ENDPOINT_BREAKERS.clear()


def call(key="model", *, rpm=0, owner="teacher-a", memory=MEMORY_PER_CALL, ready=None):
    return dict(key=key, rpm=rpm, owner=owner, endpoint=key,
                endpoint_limit=50, memory=memory, ready=ready)


async def turns(count=30):
    for _ in range(count):
        await asyncio.sleep(0)


async def cleanup(tasks):
    for task in tasks:
        if task.done() and not task.cancelled() and task.exception() is None:
            task.result().release()
        elif not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await turns()


@pytest.mark.parametrize(("rpm", "expected"), [(0, 50), (1, 2), (5, 10), (10, 20), (30, 50), (10000, 50)])
def test_initial_formula_and_hard_ceiling(rpm, expected):
    assert initial_concurrency(rpm) == expected
    assert target_concurrency(1, 1) == 1
    assert target_concurrency(10, 61) == 11


class RecordingProvider(BaseProvider):
    provider_type = "openai"

    def __init__(self, config, clock, starts):
        super().__init__(config)
        self.clock, self.starts = clock, starts

    def _build_client_sync(self):
        async def invoke(messages, **_kwargs):
            self.starts.append(self.clock())
            return SimpleNamespace(content="ok")
        return SimpleNamespace(ainvoke=invoke)


@pytest.mark.asyncio
async def test_ocr_and_text_requests_share_byok_admission_without_fixed_two_call_gate(scheduler, clock, monkeypatch):
    from backend.agents.recognition_agent import RecognitionAgent
    from backend.recognition.models import RecognitionPolicyV1
    from backend.recognition.runtime import RecognitionCapacity
    from backend.skills.recognition_reader import LLMRecognitionEngine
    from backend.tests.test_recognition_agent import pdf, request
    from backend.tools.pdf_evidence import PdfIndexRequest, PdfPagesRequest, PdfRenderRequest, pdf_layout_options, read_pdf_evidence

    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    release, started = asyncio.Event(), asyncio.Event()
    starts = []
    class WaitingProvider(RecordingProvider):
        def _build_client_sync(self):
            async def invoke(messages, **kwargs):
                starts.append(messages)
                if len(starts) == 5:
                    started.set()
                await release.wait()
                return SimpleNamespace(content="Literal source words.")
            return SimpleNamespace(ainvoke=invoke)
    provider = WaitingProvider(ProviderConfig(provider_type="openai", model="shared-ocr",
        api_key="fake-key", rpm=0, scheduling_owner="same-teacher"), clock, starts)
    engine = LLMRecognitionEngine(provider, route_id="selected", fingerprint="frozen")
    capacity = RecognitionCapacity()
    data = pdf([None])
    req = request(data, policy=RecognitionPolicyV1(enable_repair=False))
    # Prepare real evidence once, before measuring model concurrency. Repeating
    # index/detail/render for four OCR reads tests the separate CPU worker gate,
    # not whether OCR and text share BYOK admission.
    evidence = {}
    for command in (
        PdfIndexRequest(**pdf_layout_options(req.purpose)),
        PdfPagesRequest(pages=[1], **pdf_layout_options(req.purpose)),
        PdfRenderRequest(page_number=1),
    ):
        evidence[command.model_dump_json()] = await read_pdf_evidence(data, command)

    async def prepared_pdf(source_bytes, command, **kwargs):
        assert source_bytes == data
        return evidence[command.model_dump_json()].model_copy(deep=True)

    monkeypatch.setattr("backend.agents.recognition_agent.read_pdf_evidence", prepared_pdf)
    monkeypatch.setattr("backend.recognition.executor.read_pdf_evidence", prepared_pdf)
    jobs = [asyncio.create_task(RecognitionAgent(engine, capacity=capacity).read(
        req, data, authorized_owner_id="owner")) for _ in range(4)]
    jobs.append(asyncio.create_task(provider.ainvoke([HumanMessage(content="Extract or grade.")])))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert scheduler.active == 5 and len(scheduler.budgets) == 1
        release.set()
        await asyncio.gather(*jobs)
        assert scheduler.active == 0
    finally:
        release.set()
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.asyncio
async def test_separate_task_provider_instances_share_actual_rpm(scheduler, clock, monkeypatch):
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    starts = []
    first = RecordingProvider(ProviderConfig(
        provider_type="openai", model="shared", api_key="fake-secret", rpm=1,
        scheduling_owner="teacher-a",
    ), clock, starts)
    second = RecordingProvider(first.config.model_copy(update={
        "scheduling_owner": "teacher-b",
    }), clock, starts)
    messages = [HumanMessage(content="test")]
    await first.ainvoke(messages)
    pending = asyncio.create_task(second.ainvoke(messages))
    try:
        await turns()
        assert starts == [100.0]
        assert not pending.done()
        clock.advance(59, scheduler)
        await turns()
        assert not pending.done()
        clock.advance(1, scheduler)
        await asyncio.wait_for(pending, timeout=1)
        assert starts == [100.0, 160.0]
        assert scheduler.active == 0
        # Changing owner does not bypass a credential/model quota; changing
        # credential or model does get an independent supplier budget.
        key = quota_key(first.config, "endpoint")
        assert key == quota_key(second.config, "endpoint")
        assert key != quota_key(first.config.model_copy(update={"api_key": "other"}), "endpoint")
        assert key != quota_key(first.config.model_copy(update={"model": "other"}), "endpoint")
        assert "fake-secret" not in key
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("mode", ["native", "relay", "proxy"])
@pytest.mark.asyncio
async def test_slow_client_preparation_cannot_age_quota_and_create_send_burst(
    scheduler, clock, monkeypatch, mode,
):
    import httpx
    from anyio import to_thread

    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    prepared = asyncio.Event()
    starts = []
    config = ProviderConfig(
        provider_type="gemini" if mode == "proxy" else "openai",
        model=f"cold-{mode}", api_key="fake-cold", rpm=2,
        base_url="https://relay.example.com/v1" if mode == "relay" else None,
    )

    async def invoke(messages, **kwargs):
        starts.append(clock())
        return SimpleNamespace(content="ok")

    async def post(*args, **kwargs):
        starts.append(clock())
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        })

    async def prepare():
        await prepared.wait()
        return SimpleNamespace(ainvoke=invoke, post=post)

    if mode == "native":
        provider = RecordingProvider(config, clock, starts)
        monkeypatch.setattr(provider, "_get_client", prepare)
    elif mode == "relay":
        provider = SafeRelayProvider(config)
        monkeypatch.setattr(provider, "_relay_client", prepare)
    else:
        provider = GeminiProvider(config)
        monkeypatch.setattr(GeminiProvider, "_needs_proxy_mode", property(lambda self: True))

        async def close():
            pass

        async def run_sync(function, *args, **kwargs):
            if function.__name__ == "_build_client_sync":
                await prepared.wait()
                return SimpleNamespace(ainvoke=invoke, aclose=close)
            return function(*args)

        monkeypatch.setattr(to_thread, "run_sync", run_sync)

    tasks = [asyncio.create_task(provider.ainvoke([HumanMessage(content="cold start")])) for _ in range(2)]
    try:
        await turns()
        clock.advance(90, scheduler)
        await turns()
        assert starts == []
        assert scheduler.active == 0
        assert not any(budget.starts for budget in scheduler.budgets.values())
        prepared.set()
        await turns(100)
        assert starts == [190.0]
        clock.advance(29, scheduler)
        await turns()
        assert starts == [190.0]
        clock.advance(1, scheduler)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
        assert starts == [190.0, 220.0]
        assert scheduler.active == 0
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_resource_wait_does_not_spend_or_age_rpm_reservations(scheduler, host, clock):
    host.capacity = 0
    tasks = [asyncio.create_task(scheduler.acquire(**call(rpm=2))) for _ in range(2)]
    try:
        await turns()
        clock.advance(90, scheduler)
        await turns()
        assert not any(task.done() for task in tasks)
        assert not scheduler.budgets["model"].starts
        host.capacity = 50
        scheduler.wake.set()
        await turns()
        assert sum(task.done() for task in tasks) == 1
        assert list(scheduler.budgets["model"].starts) == [190.0]
        clock.advance(29, scheduler)
        await turns()
        assert sum(task.done() for task in tasks) == 1
        clock.advance(1, scheduler)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
        assert list(scheduler.budgets["model"].starts) == [190.0, 220.0]
    finally:
        await cleanup(tasks)


@pytest.mark.asyncio
async def test_all_models_and_users_share_fifty_call_ceiling(scheduler, host):
    tasks = [asyncio.create_task(scheduler.acquire(**call(
        f"model-{index}", owner=f"teacher-{index % 3}",
    ))) for index in range(60)]
    try:
        await turns(200)
        assert sum(task.done() for task in tasks) == HARD_LIMIT
        assert scheduler.active == host.active == host.peak == 50
        admitted = [task for task in tasks if task.done()]
        for task in admitted[:10]:
            task.result().release()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
        assert scheduler.active == host.active == 50
        assert host.peak == 50
    finally:
        await cleanup(tasks)
    assert scheduler.active == scheduler.memory_active == host.active == 0


@pytest.mark.asyncio
async def test_fifo_across_teachers_does_not_move_a_late_owner_ahead(scheduler, host):
    host.capacity = 0
    first = [asyncio.create_task(scheduler.acquire(**call(
        f"model-{index}", owner="teacher-many-models",
    ))) for index in range(20)]
    second = asyncio.create_task(scheduler.acquire(**call("other", owner="teacher-one-model")))
    tasks = [*first, second]
    try:
        await turns()
        host.capacity = 2
        scheduler.wake.set()
        await turns(100)
        assert not second.done()
        assert first[0].done() and first[1].done()
        assert sum(task.done() for task in first) == 2
    finally:
        await cleanup(tasks)


@pytest.mark.asyncio
async def test_review_saves_take_next_eligible_slot_in_arrival_order(scheduler, host):
    host.capacity = 1
    active = await scheduler.acquire(**call("busy"))
    ready = False
    first_batch = asyncio.create_task(scheduler.acquire(**call()))
    await turns()
    with review_save_priority():
        first_save = asyncio.create_task(scheduler.acquire(**call("blocked", ready=lambda: ready)))
        second_save = asyncio.create_task(scheduler.acquire(**call(owner="other-teacher")))
        third_save = asyncio.create_task(scheduler.acquire(**call()))
    last_batch = asyncio.create_task(scheduler.acquire(**call()))
    tasks = [first_batch, first_save, second_save, third_save, last_batch]
    try:
        await turns()
        assert not any(t.done() for t in tasks)
        active.release()
        for expected in (second_save, third_save, first_batch, first_save, last_batch):
            await turns()
            assert expected.done()
            if expected is first_batch:
                ready = True
            expected.result().release()
        assert host.peak == 1
    finally:
        active.release()
        await cleanup(tasks)


@pytest.mark.asyncio
async def test_proxy_client_preparation_prioritizes_saves_and_recovers_cancelled_grant():
    from backend.llm.concurrency import _ProxyClientSlots
    slots = _ProxyClientSlots(1)
    received = []

    async def enter(name):
        async with slots:
            received.append(name)

    async with slots:
        ordinary = asyncio.create_task(enter("ordinary"))
        with review_save_priority():
            cancelled = asyncio.create_task(enter("cancelled"))
            save = asyncio.create_task(enter("save"))
        await turns()
    cancelled.cancel()  # The first save has a grant but has not resumed.
    await asyncio.gather(cancelled, return_exceptions=True)
    await asyncio.wait_for(asyncio.gather(ordinary, save), 1)
    assert received == ["save", "ordinary"] and slots._value == 1


@pytest.mark.parametrize(("occupied", "capacity"), [(0, 1), (49, 50)])
@pytest.mark.asyncio
async def test_backlogged_teachers_keep_arrival_order_when_slots_free_one_at_a_time(
    scheduler, host, occupied, capacity,
):
    held = [await scheduler.acquire(**call("held", owner="holder")) for _ in range(occupied)]
    host.capacity = occupied
    tasks = []
    owners = {}
    for owner in ("teacher-a", "teacher-b"):
        for index in range(4):
            task = asyncio.create_task(scheduler.acquire(**call(f"{owner}-{index}", owner=owner)))
            tasks.append(task)
            owners[task] = owner
    try:
        await turns()
        host.capacity = capacity
        scheduler.wake.set()
        seen, served = set(), []
        for _ in range(8):
            await turns(50)
            fresh = [task for task in tasks if task.done() and task not in seen]
            assert len(fresh) == 1
            seen.add(fresh[0])
            served.append(owners[fresh[0]])
            fresh[0].result().release()
        assert served == ["teacher-a"] * 4 + ["teacher-b"] * 4
    finally:
        await cleanup(tasks)
        for lease in held:
            lease.release()


@pytest.mark.asyncio
async def test_quota_blocked_model_does_not_block_other_ready_work(scheduler):
    lease = await scheduler.acquire(**call("blocked", rpm=1))
    lease.release()
    blocked = asyncio.create_task(scheduler.acquire(**call("blocked", rpm=1)))
    ready = asyncio.create_task(scheduler.acquire(**call("healthy")))
    other = asyncio.create_task(scheduler.acquire(**call("other", owner="teacher-b")))
    try:
        await asyncio.wait_for(asyncio.gather(ready, other), timeout=1)
        assert not blocked.done()
    finally:
        await cleanup([blocked, ready, other])


@pytest.mark.asyncio
async def test_mixed_saved_rpm_is_conservative_until_old_requests_drain(scheduler, clock):
    old_lease = await scheduler.acquire(**call(rpm=2))
    pending = asyncio.create_task(scheduler.acquire(**call(rpm=10, owner="teacher-b")))
    try:
        await turns()
        clock.advance(6, scheduler)
        await turns()
        assert not pending.done()
        assert scheduler.budgets["model"].rpm == 2
        clock.advance(24, scheduler)
        new_lease = await asyncio.wait_for(pending, timeout=1)
        assert scheduler.budgets["model"].rpm == 2
        old_lease.release()
        assert scheduler.budgets["model"].rpm == 10
        assert scheduler.limit("model", 10) == 20
        new_lease.release()
    finally:
        old_lease.release()
        await cleanup([pending])


@pytest.mark.asyncio
async def test_waiting_cancellation_and_lease_body_failure_refund_resources(scheduler, host):
    host.capacity = 1
    running = await scheduler.acquire(**call("running"))
    pending = asyncio.create_task(scheduler.acquire(**call("cancelled", rpm=10)))
    await turns()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert scheduler.budgets["cancelled"].requests[10] == 0
    assert not scheduler.pending
    running.release()
    with pytest.raises(RuntimeError, match="body failure"):
        async with scheduler.lease(**call("error", rpm=10)):
            raise RuntimeError("body failure")
    assert scheduler.active == scheduler.memory_active == host.active == 0
    assert scheduler.budgets["error"].requests[10] == 0
    assert scheduler.endpoints["error"] == 0


@pytest.mark.parametrize("failure", ["eligibility", "host"])
@pytest.mark.asyncio
async def test_dispatch_failure_rejects_every_waiter_and_can_recover(scheduler, host, failure):
    def broken_ready():
        raise RuntimeError("synthetic eligibility failure")
    host.failure = failure == "host"
    tasks = [asyncio.create_task(scheduler.acquire(**call(
        f"error-{index}", rpm=10,
        ready=broken_ready if failure == "eligibility" else None,
    ))) for index in range(3)]
    responses = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=1)
    assert all(isinstance(response, RuntimeError) for response in responses)
    assert not scheduler.pending
    assert scheduler.active == scheduler.memory_active == host.active == 0
    assert all(budget.requests[10] == 0 for budget in scheduler.budgets.values())
    host.failure = False
    recovered = await asyncio.wait_for(scheduler.acquire(**call("recovered")), timeout=1)
    recovered.release()


@pytest.mark.asyncio
async def test_memory_sampling_is_cached_and_keeps_peak_reservations(clock, host):
    samples = []
    def memory_reader():
        samples.append(clock())
        return 768 * 1024**2, 2048 * 1024**2
    scheduler = ModelScheduler(clock=clock, host_capacity=host, memory_reader=memory_reader)
    tasks = [asyncio.create_task(scheduler.acquire(**call(f"model-{i}"))) for i in range(9)]
    try:
        await turns(100)
        assert sum(task.done() for task in tasks) == 8
        assert len(samples) == 1
        clock.advance(4, scheduler)
        await turns()
        assert len(samples) == 1
        clock.advance(1, scheduler)
        await turns()
        assert len(samples) == 2
        assert sum(task.done() for task in tasks) == 8
        next(task for task in tasks if task.done()).result().release()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
        assert host.active == 8
    finally:
        await cleanup(tasks)


def test_lower_reserve_requires_quiet_psi_and_unlimited_visible_cgroups(tmp_path):
    proc, root = tmp_path / "proc", tmp_path / "cgroup"
    (proc / "self").mkdir(parents=True)
    (proc / "self/cgroup").write_text("0::/slice/service\n")
    (proc / "pressure").mkdir()
    psi = proc / "pressure/memory"
    psi.write_text("some avg10=0.00 avg60=0.00 avg300=0.02 total=53\n")
    (root / "slice/service").mkdir(parents=True)
    (root / "cgroup.controllers").write_text("cpu io memory\n")
    for group in (root / "slice", root / "slice/service"):
        for name in ("memory.high", "memory.max"):
            (group / name).write_text("max\n")
    assert memory_pressure_clear(proc, root)
    # In a hybrid hierarchy memory may belong to v1. An apparently
    # unlimited v2 root then says nothing about the actual memory limit.
    (proc / "self/cgroup").write_text("4:memory:/limited\n0::/\n")
    (root / "cgroup.controllers").write_text("cpu io\n")
    assert not memory_pressure_clear(proc, root)
    (proc / "self/cgroup").write_text("0::/slice/service\n")
    (root / "cgroup.controllers").write_text("cpu io memory\n")
    for group in (root, root / "slice", root / "slice/service"):
        for name in ("memory.high", "memory.max"):
            (group / name).write_text("300000000")
            assert not memory_pressure_clear(proc, root)
            (group / name).write_text("max")
    for pressure in ("some avg10=0.22 avg60=0.00", "some avg10=0.00 avg60=0.04", "some avg10=0"):
        psi.write_text(pressure)
        assert not memory_pressure_clear(proc, root)
    psi.unlink()
    assert not memory_pressure_clear(proc, root)


@pytest.mark.asyncio
async def test_small_host_shares_one_lower_reserve_slot_across_workers(tmp_path, clock):
    from backend.llm.host_capacity import HostCapacity

    hosts = [HostCapacity(tmp_path / "permits") for _ in range(2)]
    schedulers = [ModelScheduler(clock=clock, host_capacity=host, pressure_clear=lambda: True,
                                 memory_reader=lambda: (450 * 1024**2, 1906 * 1024**2)) for host in hosts]
    tasks = [asyncio.create_task(s.acquire(**call(f"model-{i}", memory=40 * 1024**2)))
             for i, s in enumerate(schedulers)]
    try:
        await turns(50)
        assert sum(t.done() for t in tasks) == 1
        first = next(i for i, t in enumerate(tasks) if t.done())
        lease = tasks[first].result()
        assert sum(s.memory_active for s in schedulers) == 40 * 1024**2
        lease.release()
        schedulers[1 - first].wake.set()
        next_lease = await asyncio.wait_for(tasks[1 - first], 1)
        next_lease.release()
        assert all(s.memory_active == s.active == 0 for s in schedulers)
    finally:
        await cleanup(tasks)
        for host in hosts:
            host.close()


@pytest.mark.asyncio
async def test_low_reserve_does_not_overlap_ordinary_work_in_either_order(tmp_path, clock):
    from backend.llm.host_capacity import HostCapacity

    mib = 1024**2
    available = [650]
    hosts = [HostCapacity(tmp_path / "permits") for _ in range(2)]
    normal, low = [ModelScheduler(clock=clock, host_capacity=host, pressure_clear=lambda: True,
                                  memory_reader=lambda: (available[0] * mib, 1906 * mib)) for host in hosts]
    tasks = []
    try:
        async with normal.lease(**call("first")):
            # The second ordinary request holds a nonzero slot and may still allocate its buffers.
            ordinary = await normal.acquire(**call("ordinary", memory=64 * mib))
        try:
            available[0] = 450
            pending = asyncio.create_task(low.acquire(**call("low", memory=40 * mib)))
            tasks.append(pending)
            await turns()
            assert not pending.done()
            assert not low.budgets["low"].starts
        finally:
            ordinary.release()
        low.wake.set()
        exclusive = await asyncio.wait_for(pending, 2)
        try:
            # The other worker still has a healthy cached sample.
            follower = asyncio.create_task(normal.acquire(**call("follower")))
            tasks.append(follower)
            await turns()
            assert not follower.done()
            assert not normal.budgets["follower"].starts
        finally:
            exclusive.release()
        normal.wake.set()
        (await asyncio.wait_for(follower, 2)).release()
    finally:
        await cleanup(tasks)
        for host in hosts:
            host.close()


@pytest.mark.parametrize("total,available,cost,quiet,expected", [
    (1906, 450, 40, True, 1), (1906, 423, 40, True, 0),
    (1906, 450, 40, False, 0), (1906, 480, 65, True, 0),
    (1024, 450, 40, True, 0), (3072, 750, 32, True, 0),
    (1906, 552, 40, False, HARD_LIMIT), (2048, 440, 40, True, 0),
])
def test_small_host_reserve_boundaries(clock, host, total, available, cost, quiet, expected):
    scheduler = ModelScheduler(clock=clock, host_capacity=host, pressure_clear=lambda: quiet,
                               memory_reader=lambda: (available * 1024**2, total * 1024**2))
    assert scheduler._memory_slot_limit(cost * 1024**2, clock()) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("after_lock,still_quiet", [(380, True), (450, False)])
async def test_fresh_memory_check_releases_slot_before_rate_admission(clock, host, after_lock, still_quiet):
    samples = iter([450, after_lock])
    pressures = iter([True, still_quiet])
    scheduler = ModelScheduler(clock=clock, host_capacity=host, pressure_clear=lambda: next(pressures),
                               memory_reader=lambda: (next(samples) * 1024**2, 1906 * 1024**2),
                               memory_reclaimer=lambda: False)
    task = asyncio.create_task(scheduler.acquire(**call(memory=40 * 1024**2)))
    try:
        await turns()
        assert not task.done() and not scheduler.budgets["model"].starts
        assert host.active == scheduler.active == scheduler.memory_active == 0
    finally:
        await cleanup([task])


@pytest.mark.asyncio
async def test_materialized_memory_is_not_subtracted_twice(clock, host):
    available = [1024 * 1024**2]
    scheduler = ModelScheduler(clock=clock, host_capacity=host,
                               memory_reader=lambda: (available[0], 2048 * 1024**2))
    leases = [await scheduler.acquire(**call(f"model-{i}")) for i in range(8)]
    try:
        # The OS now reports the eight 32MiB allocations. Nine calls still fit
        # the original 512MiB peak budget; subtracting all active cost again
        # would incorrectly reject the ninth one.
        available[0] = 768 * 1024**2
        clock.advance(5, scheduler)
        ninth = await asyncio.wait_for(scheduler.acquire(**call("ninth")), timeout=1)
        leases.append(ninth)
        assert scheduler.active == 9
    finally:
        for lease in leases:
            lease.release()


@pytest.mark.asyncio
async def test_refreshed_low_memory_reserves_each_new_start_within_cached_sample(clock, host):
    available = [1024 * 1024**2]
    scheduler = ModelScheduler(clock=clock, host_capacity=host,
                               memory_reader=lambda: (available[0], 2048 * 1024**2))
    old = [await scheduler.acquire(**call(f"old-{i}")) for i in range(8)]
    tasks = []
    try:
        # Other application work consumes memory while model calls run. The
        # fresh sample has just 96MiB above the reserve: three new calls fit,
        # even though the original idle peak budget has room for eight.
        available[0] = 608 * 1024**2
        clock.advance(5, scheduler)
        tasks = [asyncio.create_task(scheduler.acquire(**call(f"new-{i}"))) for i in range(4)]
        await turns(100)
        assert sum(task.done() for task in tasks) == 3
        assert host.active == 11
        old[0].release()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
        assert host.active == 11
    finally:
        for lease in old:
            lease.release()
        await cleanup(tasks)


def test_success_duration_updates_target_but_overload_cannot_raise_it(scheduler):
    initial = scheduler.limit("model", 10)
    scheduler.record_success("model", 10, 600, allow_growth=False)
    assert scheduler.limit("model", 10) == initial
    scheduler.record_success("model", 10, 60, allow_growth=False)
    assert scheduler.limit("model", 10) < initial
    scheduler.record_success("model", 10, 300)
    assert initial < scheduler.limit("model", 10) <= HARD_LIMIT


@pytest.mark.asyncio
async def test_recent_endpoint_overload_suppresses_success_duration_growth(scheduler, clock, monkeypatch):
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    monkeypatch.setattr("backend.llm.providers.time.monotonic", clock)
    provider = RecordingProvider(ProviderConfig(
        provider_type="openai", model="recent-overload", api_key="fake-overload", rpm=10,
    ), clock, [])
    breaker = provider._endpoint_breaker()
    initial = provider.effective_concurrency
    breaker.record_failure()
    breaker.record_success()
    provider._record_duration(600_000)
    assert provider.effective_concurrency == initial
    clock.advance(61, scheduler)
    provider._record_duration(600_000)
    assert initial < provider.effective_concurrency <= HARD_LIMIT


def test_concurrency_overload_burst_reduces_once_and_recovers_gradually(scheduler, clock):
    assert scheduler.limit("busy", 10) == 20
    for _ in range(30):
        scheduler.record_overload("busy", 10)
    assert scheduler.limit("busy", 10) == 10
    assert scheduler.budgets["busy"].blocked_until == 105.0
    assert scheduler.limit("unrelated", 10) == 20

    clock.advance(5, scheduler)
    scheduler.record_overload("busy", 10)
    assert scheduler.limit("busy", 10) == 5
    scheduler.record_success("busy", 10, 600)
    assert scheduler.limit("busy", 10) == 5
    clock.advance(59, scheduler)
    scheduler.record_success("busy", 10, 120)
    assert scheduler.limit("busy", 10) == 5
    clock.advance(1, scheduler)
    scheduler.record_success("busy", 10, 120)
    assert scheduler.limit("busy", 10) == 6
    scheduler.record_success("busy", 10, 120)
    assert scheduler.limit("busy", 10) == 6
    clock.advance(30, scheduler)
    scheduler.record_success("busy", 10, 120)
    assert scheduler.limit("busy", 10) == 7


@pytest.mark.asyncio
async def test_concurrency_cooldown_is_shared_by_quota_but_not_unrelated_users(scheduler, clock):
    scheduler.record_overload("same-credential", 0, retry_after=12)
    tasks = [asyncio.create_task(scheduler.acquire(**call(
        "same-credential", owner=owner,
    ))) for owner in ("teacher-a", "teacher-b")]
    unrelated = await asyncio.wait_for(scheduler.acquire(**call(
        "different-credential", owner="teacher-c",
    )), timeout=1)
    try:
        await turns()
        assert not any(task.done() for task in tasks)
        assert scheduler.limit("same-credential", 0) == 25
        assert scheduler.limit("different-credential", 0) == 50
        clock.advance(11, scheduler)
        await turns()
        assert not any(task.done() for task in tasks)
        clock.advance(1, scheduler)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
    finally:
        unrelated.release()
        await cleanup(tasks)


@pytest.mark.parametrize("mode", ["native", "relay"])
@pytest.mark.parametrize("code", ["1305", "1302"])
@pytest.mark.asyncio
async def test_only_explicit_zhipu_concurrency_response_lowers_automatic_ceiling(
    scheduler, clock, monkeypatch, mode, code,
):
    import httpx
    from openai import RateLimitError
    from backend.llm.providers import endpoint_key

    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    config = ProviderConfig(
        provider_type="zhipu", model=f"test-{mode}-{code}", api_key="fake-zhipu", rpm=10,
        base_url="https://relay.example.com/v1" if mode == "relay" else None,
    )
    body = {"error": {"code": code, "message": "private upstream body"}}

    if mode == "native":
        provider = ZhipuProvider(config)

        async def invoke(*args, **kwargs):
            raise RateLimitError("rate limited", response=httpx.Response(
                429, headers={"retry-after": "12"},
                request=httpx.Request("POST", "https://open.bigmodel.cn"),
            ), body=body)

        async def client():
            return SimpleNamespace(ainvoke=invoke)
        monkeypatch.setattr(provider, "_get_client", client)
    else:
        provider = SafeRelayProvider(config)

        async def post(*args, **kwargs):
            return httpx.Response(429, headers={"retry-after": "12"}, json=body)

        async def client():
            return SimpleNamespace(post=post)
        monkeypatch.setattr(provider, "_relay_client", client)

    with pytest.raises((RateLimitError, ProviderRequestError)) as caught:
        await provider.ainvoke([HumanMessage(content="test")])
    budget = scheduler.budgets[quota_key(config, endpoint_key(config))]
    if code == "1305":
        assert isinstance(caught.value, ProviderRequestError)
        assert caught.value.code == "provider_overloaded"
        assert caught.value.retry_after == 12.0
        assert budget.limit == 10
    else:
        assert budget.limit == 20
    assert budget.blocked_until == 112.0  # Header requested 12 seconds from t=100.
    assert not provider._endpoint_breaker()._failures
    assert scheduler.active == scheduler.memory_active == 0


@pytest.mark.asyncio
async def test_low_memory_queue_can_outlast_response_limit_without_sending_or_spending_quota(clock, host, monkeypatch):
    from backend.config import settings
    scheduler = ModelScheduler(clock=clock, host_capacity=host,
                               memory_reader=lambda: (400 * 1024**2, 1906 * 1024**2))
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    monkeypatch.setattr(settings, "llm_timeout", 600)
    loop = asyncio.get_running_loop()
    real_time, offset = loop.time, 0
    monkeypatch.setattr(loop, "time", lambda: real_time() + offset)
    starts = []
    provider = RecordingProvider(ProviderConfig(provider_type="openai", model="queued", api_key="fake"), clock, starts)
    task = asyncio.create_task(provider.ainvoke([HumanMessage(content="test")]))
    try:
        await turns()
        assert scheduler.pending
        offset = 601  # Advance the real asyncio timer too, not only scheduler time.
        clock.advance(601, scheduler)
        await turns()
        assert not task.done() and starts == []
        assert not any(budget.starts for budget in scheduler.budgets.values())
        assert scheduler.active == scheduler.memory_active == host.active == 0
        assert not provider._endpoint_breaker()._failures
        # The original queued call proceeds when memory recovers; no manual retry.
        scheduler.memory_reader = lambda: (768 * 1024**2, 1906 * 1024**2)
        clock.advance(5, scheduler)  # Refresh the scheduler's cached memory sample.
        assert (await asyncio.wait_for(task, 1)).content == "ok"
        assert len(starts) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not scheduler.pending and not scheduler.queue
    assert scheduler.active == scheduler.memory_active == host.active == 0


@pytest.mark.asyncio
async def test_native_call_total_deadline_releases_capacity_despite_upstream_keepalives(scheduler, clock, host, monkeypatch):
    from backend.config import settings
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    monkeypatch.setattr(settings, "llm_timeout", 0.03)
    reads = []
    cancelled = asyncio.Event()
    async def invoke(*args, **kwargs):
        try:
            while True:
                reads.append("keepalive")
                await asyncio.sleep(0.003)
        finally:
            cancelled.set()
    provider = RecordingProvider(ProviderConfig(provider_type="openai", model="stream", api_key="fake"), clock, [])
    provider._client = SimpleNamespace(ainvoke=invoke)
    with pytest.raises(ProviderRequestError, match="provider_timeout"):
        await provider.ainvoke([HumanMessage(content="test")])
    assert len(reads) >= 2 and cancelled.is_set()
    assert scheduler.active == scheduler.memory_active == host.active == 0


@pytest.mark.asyncio
async def test_external_cancellation_remains_cancellation(scheduler, clock, monkeypatch):
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    scheduler.host_capacity.capacity = 0
    provider = RecordingProvider(ProviderConfig(provider_type="openai", model="cancel", api_key="fake"), clock, [])
    task = asyncio.create_task(provider.ainvoke([HumanMessage(content="test")]))
    await turns()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await turns()
    assert not scheduler.pending and not scheduler.queue


@pytest.mark.asyncio
@pytest.mark.parametrize("grading", [False, True])
async def test_admission_wait_does_not_consume_network_timeout(scheduler, clock, host, monkeypatch, grading):
    import httpx
    from backend.config import settings
    from backend.services.execution_control import run_controlled
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    response_timeout = 30
    monkeypatch.setattr(settings, "llm_timeout", response_timeout)
    # Advance the real event loop's timers without wall-clock sleeps. Generous
    # margins keep machine load out of the assertion, while the simulated queue
    # plus response still exceeds the original admission deadline.
    loop = asyncio.get_running_loop()
    real_time, elapsed = loop.time, 0
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    deadlines = []
    real_timeout = asyncio.timeout
    def timeout(delay):
        deadline = real_timeout(delay)
        deadlines.append(deadline)
        return deadline
    monkeypatch.setattr(asyncio, "timeout", timeout)
    queued, responding, finish_response = asyncio.Event(), asyncio.Event(), asyncio.Event()
    try_acquire = host.try_acquire
    def acquire(limit):
        queued.set()
        return try_acquire(limit)
    monkeypatch.setattr(host, "try_acquire", acquire)
    host.capacity = 0
    async def invoke(*args, **kwargs):
        responding.set()
        await finish_response.wait()
        return SimpleNamespace(content="ok")
    if grading:
        provider = SafeRelayProvider(ProviderConfig(provider_type="openai", model="paced", api_key="fake",
                                                    base_url="https://relay.example.com/v1"))
        async def post(*args, **kwargs):
            await invoke()
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            })
        async def client():
            return SimpleNamespace(post=post)
        monkeypatch.setattr(provider, "_relay_client", client)
    else:
        provider = RecordingProvider(ProviderConfig(provider_type="openai", model="paced", api_key="fake"), clock, [])
        provider._client = SimpleNamespace(ainvoke=invoke)
    request = provider.ainvoke([HumanMessage(content="test")])
    if grading:
        request = run_controlled("grading-queue", lambda: False, request,
                                 response_timeout_seconds=response_timeout)
    task = asyncio.create_task(request)
    try:
        await asyncio.wait_for(queued.wait(), timeout=5)
        assert scheduler.pending and host.active == 0 and not responding.is_set()
        elapsed += 601
        clock.advance(601, scheduler)
        await turns()
        assert not task.done() and not responding.is_set()
        host.capacity = 1
        scheduler.wake.set()
        await asyncio.wait_for(responding.wait(), timeout=5)
        # Only the admitted response has a clock, even after a >600s wait.
        deadline = next(d for d in deadlines if d.when() and
                        response_timeout - 5 < d.when() - loop.time() <= response_timeout)
        assert response_timeout - 5 < deadline.when() - loop.time() <= response_timeout
        elapsed += 20
        clock.advance(20, scheduler)
        await turns()
        assert loop.time() < deadline.when() and not task.done()
        finish_response.set()
        assert (await asyncio.wait_for(task, timeout=5)).content == "ok"
        assert scheduler.active == scheduler.memory_active == host.active == 0
    finally:
        finish_response.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)




@pytest.mark.asyncio
async def test_slow_grading_relay_uses_its_own_budget_without_changing_other_workflows(scheduler, monkeypatch):
    import httpx
    from backend.config import settings
    from backend.services.execution_control import current_execution, run_controlled
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    monkeypatch.setattr(settings, "llm_timeout", 1)
    provider = SafeRelayProvider(ProviderConfig(
        provider_type="zhipu", model="slow", api_key="fake",
        base_url="https://relay.example.com/v1",
    ))
    options = {}

    async def post(*args, **kwargs):
        content = kwargs["json"]["messages"][0]["content"]
        options[content] = kwargs.get("timeout")
        if content == "grading":
            # Scaled 150-second first response: exceeds the old 120-second
            # read budget but is allowed by the grading-specific budget.
            assert kwargs["timeout"].read == 0.3
            await asyncio.sleep(0.15)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        })

    async def client():
        return SimpleNamespace(post=post)

    monkeypatch.setattr(provider, "_relay_client", client)
    grading, other = await asyncio.gather(
        run_controlled("slow-grading", lambda: False,
            provider.ainvoke([HumanMessage(content="grading")]), response_timeout_seconds=0.3),
        run_controlled("other-workflow", lambda: False,
            provider.ainvoke([HumanMessage(content="other")])),
    )
    assert grading.content == other.content == "ok"
    assert options["other"] is None  # Cached non-grading client keeps its original timeout.
    assert current_execution() is None
    assert scheduler.active == 0


@pytest.mark.asyncio
async def test_grading_relay_complete_response_deadline_stops_keepalives(scheduler, host, monkeypatch):
    from backend.config import settings
    from backend.services.execution_control import run_controlled
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    monkeypatch.setattr(settings, "llm_timeout", 1)
    config = ProviderConfig(provider_type="openai", model="stream", api_key="fake",
                            base_url="https://relay.example.com/v1")
    reads = []
    closed = asyncio.Event()

    async def invoke(*args, **kwargs):
        try:
            while True:
                reads.append("keepalive")
                await asyncio.sleep(0.003)
        finally:
            closed.set()

    provider = SafeRelayProvider(config)
    async def client():
        return SimpleNamespace(post=invoke)
    monkeypatch.setattr(provider, "_relay_client", client)
    with pytest.raises(ProviderRequestError, match="provider_timeout"):
        await asyncio.wait_for(run_controlled("deadline", lambda: False,
            provider.ainvoke([HumanMessage(content="test")]), response_timeout_seconds=0.05), timeout=0.5)
    assert len(reads) >= 2 and closed.is_set()
    assert scheduler.active == scheduler.memory_active == host.active == 0


@pytest.mark.asyncio
async def test_official_provider_keeps_existing_timeout_during_grading(scheduler, clock, monkeypatch):
    from backend.config import settings
    from backend.services.execution_control import run_controlled
    monkeypatch.setattr("backend.llm.providers.get_scheduler", lambda: scheduler)
    monkeypatch.setattr(settings, "llm_timeout", 0.3)
    provider = RecordingProvider(ProviderConfig(provider_type="openai", model="official", api_key="fake"), clock, [])
    async def invoke(*args, **kwargs):
        await asyncio.sleep(0.06)
        return SimpleNamespace(content="ok")
    provider._client = SimpleNamespace(ainvoke=invoke)
    result = await run_controlled("official-grading", lambda: False,
        provider.ainvoke([HumanMessage(content="test")]), response_timeout_seconds=0.03)
    assert result.content == "ok"
    assert scheduler.active == 0


@pytest.mark.asyncio
async def test_cooling_call_keeps_original_place_across_owners(scheduler, clock, host):
    host.capacity = 0
    scheduler.budget("cooling", 0).blocked_until = clock.now + 65
    old = asyncio.create_task(scheduler.acquire(**call("cooling", owner="a")))
    passing = asyncio.create_task(scheduler.acquire(**call("healthy", owner="b")))
    later = asyncio.create_task(scheduler.acquire(**call("healthy-2", owner="c")))
    tasks = [old, passing, later]
    try:
        await turns()
        host.capacity = 1
        scheduler.wake.set()
        await turns(50)
        assert passing.done() and not old.done() and not later.done()
        clock.advance(65, scheduler)
        passing.result().release()
        await turns(50)
        assert old.done() and not later.done()
        old.result().release()
        await turns(50)
        assert later.done()
    finally:
        await cleanup(tasks)


@pytest.mark.asyncio
async def test_retry_retains_ticket_but_next_logical_call_and_child_get_new_tickets(scheduler, host):
    from backend.llm.concurrency import admission_order
    host.capacity = 1
    retry_ready, requeue = asyncio.Event(), asyncio.Event()
    sent = []
    async def original():
        with admission_order():
            lease = await scheduler.acquire(**call("original", owner="a"))
            sent.append("first")
            retry_ready.set()
            await requeue.wait()
            lease.release()
            again = await scheduler.acquire(**call("original", owner="a"))
            sent.append("retry")
            again.release()
        lease = await scheduler.acquire(**call("new-logical", owner="a"))
        sent.append("new-logical")
        lease.release()
    async def newer():
        lease = await scheduler.acquire(**call("newer", owner="b"))
        sent.append("newer")
        lease.release()
    first = asyncio.create_task(original())
    await retry_ready.wait()
    other = asyncio.create_task(newer())
    await turns()
    requeue.set()
    await asyncio.wait_for(asyncio.gather(first, other), 2)
    assert sent == ["first", "retry", "newer", "new-logical"]

    host.capacity = 0
    with admission_order():
        one = asyncio.create_task(scheduler.acquire(**call("one")))
        two = asyncio.create_task(scheduler.acquire(**call("two")))
    await turns()
    assert scheduler.queue[0].order < scheduler.queue[1].order
    await cleanup([one, two])
