"""Provider-bound response deadlines; every SDK/HTTP call is a local fake."""
import asyncio
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace

import httpx
import httpx2
import pytest
from anthropic import APIConnectionError, APITimeoutError, AsyncAnthropic
from langchain_core.messages import HumanMessage
from tenacity import wait_fixed

from backend.llm import providers, request_timeouts
from backend.llm.concurrency import ModelScheduler
from backend.llm.providers import AnthropicProvider, GeminiProvider, OpenAIProvider, ProviderRequestError, SafeRelayProvider
from backend.llm.request_timeouts import current_response_scope, current_response_timeout_seconds, response_timeout_scope
from backend.models import ProviderConfig
from backend.services.execution_control import current_execution, run_controlled
from backend.tests.test_automatic_model_scheduling import FakeHost
from backend.tools import structured_llm


ROUTES = ["openai", "anthropic", "gemini", "gemini_proxy",
          "relay_openai_chat_completions", "relay_anthropic_messages", "relay_gemini_generate_content"]
MESSAGES = [HumanMessage(content="inspected source")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_code", ["provider_rate_limited", "provider_daily_quota_exceeded",
                                       "provider_quota_exceeded", "provider_zero_quota"])
async def test_rate_stop_preserves_pending_response_but_interrupts_capacity_queue(monkeypatch, scheduler, stop_code):
    from backend.config import settings
    monkeypatch.setattr(settings, "max_concurrent_llm_per_endpoint", 1)
    sent, queued, complete = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sends = []
    async def invoke(_):
        sends.append(1)
        sent.set()
        await complete.wait()
        return SimpleNamespace(content="retained result")

    acquire = scheduler.acquire
    async def observe_queue(**kwargs):
        if sent.is_set():
            queued.set()
        return await acquire(**kwargs)
    monkeypatch.setattr(scheduler, "acquire", observe_queue)

    async with provider_for("openai", invoke, monkeypatch) as provider:
        async def call(expect_sent):
            with response_timeout_scope(300, response_only=True) as state:
                if expect_sent:
                    result = await structured_llm.ainvoke_with_rate_retry(provider, MESSAGES)
                    assert not state.submission_may_exist
                    return result.content
                with pytest.raises(ProviderRequestError, match=stop_code) as error:
                    await structured_llm.ainvoke_with_rate_retry(provider, MESSAGES)
                assert error.value.retryable is False
                assert error.value.submission_may_exist == state.submission_may_exist
                return state.submission_may_exist
        async def job():
            responding = asyncio.create_task(call(True))
            await sent.wait()
            in_queue = asyncio.create_task(call(False))
            try:
                await queued.wait()
                current_execution().block(provider, stop_code)
                assert await asyncio.wait_for(in_queue, 1) is False
                assert not responding.done()
                complete.set()
                assert await responding == "retained result"
            finally:
                for task in (responding, in_queue):
                    task.cancel()
                await asyncio.gather(responding, in_queue, return_exceptions=True)
        await asyncio.wait_for(run_controlled("interrupt-calls", lambda: False, job()), 5)
    assert sends == [1] and scheduler.active == 0


@pytest.fixture
def scheduler(monkeypatch):
    value = ModelScheduler(host_capacity=FakeHost(), memory_reader=lambda: None)
    monkeypatch.setattr(providers, "get_scheduler", lambda: value)
    monkeypatch.setattr(providers, "_ENDPOINT_BREAKERS", {})
    return value


@asynccontextmanager
async def provider_for(route, invoke, monkeypatch):
    """Exercise real provider dispatch and protocol code with fake transports."""
    async def sdk(messages, **kwargs):
        return await invoke(kwargs)

    async def close():
        pass

    if route.startswith("relay_"):
        protocol = route.removeprefix("relay_")

        async def handle(request):
            result = await invoke(request.extensions["timeout"])
            if isinstance(result, httpx.Response):
                return result
            if protocol == "openai_chat_completions":
                payload = {"choices": [{"message": {"content": result.content}, "finish_reason": "stop"}]}
            elif protocol == "anthropic_messages":
                payload = {"content": [{"type": "text", "text": result.content}], "stop_reason": "end_turn"}
            else:
                payload = {"candidates": [{"content": {"parts": [{"text": result.content}]}, "finishReason": "STOP"}]}
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), timeout=120) as client:
            provider = SafeRelayProvider(ProviderConfig(
                provider_type="deepseek", model="fixture", api_key="fake",
                base_url="https://relay.example/v1", wire_protocol=protocol,
            ))
            provider._safe_async_client = client
            yield provider
    else:
        kind = "gemini" if route == "gemini_proxy" else route
        cls = {"openai": OpenAIProvider, "anthropic": AnthropicProvider, "gemini": GeminiProvider}[kind]
        provider = cls(ProviderConfig(provider_type=kind, model="fixture", api_key="fake"))
        client = SimpleNamespace(ainvoke=sdk, aclose=close)
        if kind == "gemini":
            monkeypatch.setattr(GeminiProvider, "_needs_proxy_mode", property(lambda self: route == "gemini_proxy"))
        if route == "gemini_proxy":
            # Use the real AnyIO thread boundary only for local client creation.
            monkeypatch.setattr(provider, "_build_client_sync", lambda: client)
        else:
            provider._client = client
        yield provider


async def turns():
    for _ in range(30):
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_queue_and_guard_do_not_spend_complete_response_time(route, scheduler, monkeypatch):
    scheduler.host_capacity.capacity = 0
    events, states = [], []
    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    guard_entered, release_guard = asyncio.Event(), asyncio.Event()
    if route == "gemini_proxy":
        # This test controls admission/authorization time, not OS thread timing.
        # Other provider tests keep the real AnyIO construction boundary.
        async def build_inline(build):
            return build()
        monkeypatch.setattr("anyio.to_thread.run_sync", build_inline)

    async def guard():
        events.append("guard")
        guard_entered.set()
        await release_guard.wait()

    async def invoke(options):
        events.append("request")
        assert options["read" if route.startswith("relay_") else "timeout"] == 0.04
        return SimpleNamespace(content="read")

    async with provider_for(route, invoke, monkeypatch) as provider:
        async def work():
            with response_timeout_scope(0.04, response_only=True, local_wait_seconds=0.5,
                                        before_send=guard, on_send=lambda: events.append("reserve")) as state:
                states.append(state)
                return await provider.ainvoke(MESSAGES)

        task = asyncio.create_task(work())
        try:
            await turns()
            assert scheduler.pending
            now += 0.06  # Queue wait exceeds the response limit, without wall-time jitter.
            await turns()
            assert events == [] and not task.done()
            scheduler.host_capacity.capacity = 50
            scheduler.wake.set()
            await turns()
            assert guard_entered.is_set()
            now += 0.06  # Authorization also exceeds the response limit.
            await turns()
            assert events == ["guard"] and not task.done()
            release_guard.set()
            await turns()
            assert task.done()
            result = task.result()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert result.content == "read"
    assert events == ["guard", "reserve", "request"]
    assert states[0].attempt_count == 1 and not states[0].submission_may_exist
    assert states[0].local_wait_remaining > 0.3
    assert scheduler.active == scheduler.host_capacity.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_long_admission_wait_never_authorizes_until_capacity_is_available(route, scheduler, monkeypatch):
    scheduler.host_capacity.capacity = 0
    events = []
    loop = asyncio.get_running_loop()
    real_time, offset = loop.time, 0
    monkeypatch.setattr(loop, "time", lambda: real_time() + offset)

    async def guard():
        events.append("guard")

    async def invoke(options):
        events.append("request")
        return SimpleNamespace(content="complete")

    async with provider_for(route, invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True, local_wait_seconds=600,
                                    before_send=guard, on_send=lambda: events.append("reserve")) as state:
            task = asyncio.create_task(provider.ainvoke(MESSAGES))
            try:
                async with asyncio.timeout(2):
                    while not scheduler.pending:
                        await asyncio.sleep(0.001)
                remaining = state.local_wait_remaining
                offset = 601
                await turns()
                assert not task.done() and events == []
                assert not state.ever_started and not state.submission_may_exist
                assert state.local_wait_remaining == remaining
                scheduler.host_capacity.capacity = 50
                scheduler.wake.set()
                assert (await asyncio.wait_for(task, 1)).content == "complete"
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert events == ["guard", "reserve", "request"]
    assert state.attempt_count == 1 and not state.submission_may_exist
    assert scheduler.active == scheduler.host_capacity.active == 0
    assert not scheduler.pending and not scheduler.queue


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_full_response_deadline_stops_active_chunks_with_three_retries(route, scheduler, monkeypatch):
    calls, chunks = [], []
    closed = asyncio.Event()

    async def invoke(options):
        calls.append(options)
        try:
            while True:
                chunks.append("keepalive")
                await asyncio.sleep(0.002)
        finally:
            closed.set()

    async with provider_for(route, invoke, monkeypatch) as provider:
        with response_timeout_scope(0.04, response_only=True) as state:
            with pytest.raises(structured_llm.ResponseTimeoutError, match="provider_timeout"):
                await asyncio.wait_for(structured_llm.ainvoke_with_rate_retry(provider, MESSAGES), 1)
    assert len(calls) == 4 and len(chunks) >= 2 and closed.is_set()
    assert state.ever_started and state.submission_may_exist and not state.last_attempt_rejected
    assert current_response_scope() is None and current_response_timeout_seconds() is None
    assert scheduler.active == scheduler.host_capacity.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["openai", "anthropic", "gemini", "relay_openai_chat_completions"])
async def test_429_attempts_get_new_response_limits_with_one_authorization(route, scheduler, monkeypatch):
    monkeypatch.setattr(structured_llm._invoke_with_rate_retry.retry, "wait", wait_fixed(0.25))
    from backend.tests.test_automatic_model_scheduling import FakeClock
    clock = FakeClock()
    monkeypatch.setattr(scheduler, "clock", clock)
    async def advance_shared_wait(seconds):
        await asyncio.sleep(seconds)
        clock.advance(67, scheduler)
    monkeypatch.setattr(structured_llm._invoke_with_rate_retry.retry, "sleep", advance_shared_wait)
    events = []

    async def guard():
        events.append("guard")

    async def invoke(options):
        events.append("request")
        await asyncio.sleep(0.01)
        if events.count("request") < 3:
            raise ProviderRequestError("provider_rate_limited", status_code=429)
        return SimpleNamespace(content="done")

    async with provider_for(route, invoke, monkeypatch) as provider:
        with response_timeout_scope(0.2, response_only=True, local_wait_seconds=0.2,
                                    before_send=guard, on_send=lambda: events.append("reserve")) as state:
            result = await structured_llm.ainvoke_with_rate_retry(provider, MESSAGES)
    assert result.content == "done" and state.attempt_count == 3
    assert events.count("guard") == events.count("reserve") == 1
    assert state.local_wait_remaining > 0.15  # Neither response nor retry sleep is local admission.
    assert not state.submission_may_exist and not state.last_attempt_rejected


@pytest.mark.asyncio
async def test_cancel_queued_retry_after_429_is_known_rejection_not_unknown(scheduler, monkeypatch):
    monkeypatch.setattr(structured_llm._invoke_with_rate_retry.retry, "wait", wait_fixed(0))
    calls, reservations = [], []

    async def invoke(options):
        calls.append(options)
        scheduler.host_capacity.capacity = 0
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    async with provider_for("relay_openai_chat_completions", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True, local_wait_seconds=0.04,
                                    on_send=lambda: reservations.append(1)) as state:
            task = asyncio.create_task(structured_llm.ainvoke_with_rate_retry(provider, MESSAGES))
            try:
                async with asyncio.timeout(2):
                    while not calls or not scheduler.pending:
                        await asyncio.sleep(0.001)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert len(calls) == len(reservations) == state.attempt_count == 1
    assert state.ever_started and state.last_attempt_rejected and not state.submission_may_exist
    assert not scheduler.pending and scheduler.host_capacity.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "uncertain"), [
    (httpx.ConnectTimeout, False), (httpx.ConnectError, False), (httpx.PoolTimeout, False),
    (httpx.ReadTimeout, True), (httpx.WriteTimeout, True), (httpx.ReadError, True),
])
async def test_transport_evidence_preserves_submission_certainty(failure, uncertain, scheduler, monkeypatch):
    async def invoke(options):
        error = failure("synthetic failure")
        # A previous attempt's exception context cannot prove this request was rejected.
        error.__context__ = ProviderRequestError("provider_rate_limited", status_code=429)
        raise error

    async with provider_for("relay_openai_chat_completions", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True) as state:
            with pytest.raises(ProviderRequestError):
                await provider.ainvoke(MESSAGES)
    assert state.submission_may_exist is uncertain
    assert state.last_attempt_rejected is (not uncertain)


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "sdk_error", "uncertain"), [
    (httpx2.ConnectTimeout, APITimeoutError, False),
    (httpx2.ConnectError, APIConnectionError, False),
    (httpx2.PoolTimeout, APITimeoutError, False),
    (httpx2.ReadTimeout, APITimeoutError, True),
    (httpx2.WriteTimeout, APITimeoutError, True),
    (httpx2.ReadError, APIConnectionError, True),
])
async def test_anthropic_sdk_transport_causes_preserve_submission_certainty(
    failure, sdk_error, uncertain, scheduler, monkeypatch,
):
    calls = []

    async def handle(request):
        calls.append(request)
        assert request.extensions["timeout"] == {"connect": 300, "read": 300, "write": 300, "pool": 300}
        raise failure("synthetic transport failure", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as transport:
        async with AsyncAnthropic(api_key="fake", max_retries=0, http_client=transport) as sdk:
            async def invoke(options):
                return await sdk.messages.create(
                    model="fixture", max_tokens=8, messages=[{"role": "user", "content": "source"}],
                    timeout=options["timeout"],
                )

            async with provider_for("anthropic", invoke, monkeypatch) as provider:
                with response_timeout_scope(300, response_only=True) as state:
                    with pytest.raises(sdk_error) as caught:
                        await provider.ainvoke(MESSAGES)

    assert isinstance(caught.value.__cause__, failure)
    assert len(calls) == state.attempt_count == 1
    assert state.submission_may_exist is uncertain
    assert state.last_attempt_rejected is (not uncertain)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "uncertain"), [(400, False), (429, False), (408, True),
                                                 (500, True), (502, True), (503, True), (504, True)])
async def test_http_error_is_checked_before_clearing_unknown(status, uncertain, scheduler, monkeypatch):
    async def invoke(options):
        return httpx.Response(status, json={"error": {"message": "synthetic response"}})

    async with provider_for("relay_openai_chat_completions", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True) as state:
            with pytest.raises(ProviderRequestError):
                await provider.ainvoke(MESSAGES)
    assert state.submission_may_exist is uncertain
    assert state.last_attempt_rejected is (not uncertain)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["openai", "gemini_proxy", "relay_openai_chat_completions"])
async def test_invalid_complete_response_keeps_original_pending_protection(route, scheduler, monkeypatch):
    async def invoke(options):
        return httpx.Response(200, json={"invalid": True}) if route.startswith("relay_") else SimpleNamespace(content=object())

    async with provider_for(route, invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True) as state:
            with pytest.raises(ProviderRequestError, match="provider_response_invalid"):
                await provider.ainvoke(MESSAGES)
    assert state.submission_may_exist and not state.last_attempt_rejected


@pytest.mark.asyncio
async def test_unknown_attempt_cannot_be_reauthorized(scheduler, monkeypatch):
    events = []

    async def invoke(options):
        events.append("request")
        raise httpx.ReadTimeout("uncertain")

    async with provider_for("openai", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True, on_send=lambda: events.append("reserve")) as state:
            with pytest.raises(httpx.ReadTimeout):
                await provider.ainvoke(MESSAGES)
            with pytest.raises(ProviderRequestError, match="provider_submit_uncertain"):
                await provider.ainvoke(MESSAGES)
    assert events == ["reserve", "request"] and state.attempt_count == 1
    assert state.submission_may_exist


@pytest.mark.asyncio
async def test_guard_failure_never_reserves_or_starts_request(scheduler, monkeypatch):
    events = []

    async def guard():
        events.append("guard")
        raise RuntimeError("checkpoint write failed")

    async def invoke(options):
        events.append("request")

    async with provider_for("openai", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True, before_send=guard,
                                    on_send=lambda: events.append("reserve")) as state:
            with pytest.raises(RuntimeError, match="checkpoint write failed"):
                await provider.ainvoke(MESSAGES)
    assert events == ["guard"] and not state.ever_started
    assert not state.submission_may_exist


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["prepare"])
async def test_local_provider_preparation_is_still_bounded_before_pending(point, scheduler, monkeypatch):
    events = []

    async def blocked(*args, **kwargs):
        await asyncio.Event().wait()

    async def invoke(options):
        events.append("request")

    async with provider_for("openai", invoke, monkeypatch) as provider:
        if point == "prepare":
            monkeypatch.setattr(provider, "_get_client", blocked)
        else:
            monkeypatch.setattr(provider._endpoint_breaker(), "before_call", blocked)
        with response_timeout_scope(300, response_only=True, local_wait_seconds=0.03,
                                    on_send=lambda: events.append("reserve")) as state:
            with pytest.raises(ProviderRequestError, match="provider_capacity_unavailable"):
                await provider.ainvoke(MESSAGES)
    assert events == [] and not state.ever_started


@pytest.mark.asyncio
async def test_proxy_slot_wait_has_no_local_deadline_and_can_be_cancelled(scheduler, monkeypatch):
    entered = asyncio.Event()
    class BlockedSlots:
        async def __aenter__(self):
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args):
            pytest.fail("A slot was never acquired")

    scheduler.proxy_slots = BlockedSlots()
    loop = asyncio.get_running_loop()
    real_time, offset = loop.time, 0
    monkeypatch.setattr(loop, "time", lambda: real_time() + offset)

    async def invoke(options):
        pytest.fail("A queued request must not reach the provider")

    async with provider_for("gemini_proxy", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True, local_wait_seconds=600) as state:
            task = asyncio.create_task(provider.ainvoke(MESSAGES))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                offset = 601
                await turns()
                assert not task.done() and state.local_wait_remaining == 600
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert not state.ever_started and not state.submission_may_exist
    assert not scheduler.pending and scheduler.host_capacity.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("response_only", [False, True])
async def test_workflow_deadline_still_cancels_queued_request(scheduler, monkeypatch, response_only):
    from backend.domain.errors import DomainError
    from backend.services import workflow_deadlines as limits

    scheduler.host_capacity.capacity = 0
    deadlines, budgets = [], []
    original_timeout = asyncio.timeout
    def capture(seconds):
        deadline = original_timeout(seconds)
        if seconds is not None and limits.GRADING_WALL_SECONDS - 100 < seconds <= limits.GRADING_WALL_SECONDS:
            deadlines.append(deadline)
        return deadline
    monkeypatch.setattr(asyncio, "timeout", capture)

    async def invoke(options):
        pytest.fail("The workflow stopped before admission")

    async with provider_for("openai", invoke, monkeypatch) as provider:
        async def work():
            async with limits.processing_budget("queued-workflow", kind="grading") as budget:
                budgets.append(budget)
                with response_timeout_scope(300, response_only=response_only):
                    await provider.ainvoke(MESSAGES)
        task = asyncio.create_task(work())
        try:
            async with original_timeout(2):
                while not scheduler.pending:
                    await asyncio.sleep(0.001)
            assert budgets[0].active == 0
            assert len(deadlines) == 1
            deadlines[0].reschedule(asyncio.get_running_loop().time())
            with pytest.raises(DomainError, match="grading_wall_time_limit_reached"):
                await asyncio.wait_for(task, 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert budgets[0].exhausted.is_set()
    assert not scheduler.pending and not scheduler.queue
    assert scheduler.active == scheduler.host_capacity.active == 0


@pytest.mark.asyncio
async def test_local_gates_share_one_wait_allowance():
    with response_timeout_scope(300, response_only=True, local_wait_seconds=0.06) as state:
        await state.wait_local(asyncio.sleep(0.04))
        assert state.local_wait_remaining < 0.03
        with pytest.raises(ProviderRequestError, match="provider_capacity_unavailable"):
            await state.wait_local(asyncio.Event().wait())
        assert state.local_wait_remaining == 0
        assert not state.ever_started


@pytest.mark.asyncio
async def test_progress_runs_before_guard_and_completion_is_preserved(scheduler, monkeypatch):
    events = []
    monkeypatch.setattr(request_timeouts, "_LOCAL_STEP_SECONDS", 0.02)

    async def progress(provider, state, **details):
        events.append(state)
        if state in {"responding", "processing"}:
            await asyncio.Event().wait()

    monkeypatch.setattr("backend.progress.recognition_activity.report_provider_state", progress)

    async def guard():
        events.append("guard")

    async def invoke(options):
        events.append("request")
        return SimpleNamespace(content="complete")

    async with provider_for("openai", invoke, monkeypatch) as provider:
        with response_timeout_scope(0.01, response_only=True, before_send=guard,
                                    on_send=lambda: events.append("reserve")) as state:
            result = await provider.ainvoke(MESSAGES)
    assert result.content == "complete" and not state.submission_may_exist
    assert events == ["queued", "responding", "guard", "reserve", "request", "processing"]


@pytest.mark.asyncio
async def test_external_cancel_after_complete_response_does_not_become_unknown(scheduler, monkeypatch):
    processing = asyncio.Event()
    states = []

    async def progress(provider, state, **details):
        if state == "processing":
            processing.set()
            await asyncio.Event().wait()

    monkeypatch.setattr("backend.progress.recognition_activity.report_provider_state", progress)

    async def invoke(options):
        return SimpleNamespace(content="complete")

    async with provider_for("openai", invoke, monkeypatch) as provider:
        async def work():
            with response_timeout_scope(300, response_only=True) as state:
                states.append(state)
                return await provider.ainvoke(MESSAGES)

        task = asyncio.create_task(work())
        await asyncio.wait_for(processing.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert states[0].ever_started and not states[0].submission_may_exist
    assert scheduler.active == scheduler.host_capacity.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("response_only", [False, True])
async def test_concurrent_scopes_never_mutate_shared_relay_client(response_only, scheduler, monkeypatch):
    seen, release, started = {}, asyncio.Event(), asyncio.Event()

    async def handle(request):
        import json
        label = json.loads(request.content)["messages"][0]["content"]
        seen[label] = request.extensions["timeout"].copy()
        if label == "ocr":
            started.set()
            await release.wait()
        return httpx.Response(200, json={"choices": [{"message": {"content": "complete"}, "finish_reason": "stop"}]})

    original = httpx.Timeout(60, connect=15)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), timeout=original) as client:
        provider = SafeRelayProvider(ProviderConfig(provider_type="deepseek", model="fixture", api_key="fake",
                                                    base_url="https://relay.example/v1"))
        provider._safe_async_client = client

        async def work():
            with response_timeout_scope(300, response_only=response_only):
                return await provider.ainvoke([HumanMessage(content="ocr")])

        task = asyncio.create_task(work())
        try:
            await asyncio.wait_for(started.wait(), 1)
            await provider.ainvoke([HumanMessage(content="old")])
        finally:
            release.set()
            await task
        assert client.timeout == original
    assert seen["ocr"] == {"connect": 15, "read": 300, "write": 300, "pool": 300}
    assert seen["old"] == original.as_dict()


@pytest.mark.asyncio
async def test_legacy_native_scope_keeps_existing_sdk_behavior(scheduler, monkeypatch):
    seen = []

    async def invoke(options):
        seen.append(options)
        await asyncio.sleep(0.03)
        return SimpleNamespace(content="old")

    async with provider_for("openai", invoke, monkeypatch) as provider:
        with response_timeout_scope(0.01):
            result = await provider.ainvoke(MESSAGES)
    assert result.content == "old" and "timeout" not in seen[0]
    assert current_response_scope() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["hang", "error"])
@pytest.mark.parametrize("response_only", [False, True])
async def test_required_cancel_check_is_local_bounded_and_never_swallowed(outcome, response_only, scheduler, monkeypatch):
    monkeypatch.setattr(request_timeouts, "_LOCAL_STEP_SECONDS", 0.02)
    calls = []

    def is_cancelled():
        return False

    to_thread = asyncio.to_thread

    async def blocked_read(function, *args, **kwargs):
        if function is is_cancelled:
            if outcome == "error":
                raise RuntimeError("synthetic required check failure")
            await asyncio.Event().wait()
        return await to_thread(function, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", blocked_read)

    async def invoke(options):
        calls.append(options)
        raise ProviderRequestError("provider_rate_limited", status_code=429)

    async with provider_for("openai", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=response_only) as state:
            expected = ProviderRequestError if outcome == "hang" else RuntimeError
            message = "provider_capacity_unavailable" if outcome == "hang" else "synthetic required check failure"
            with pytest.raises(expected, match=message):
                await asyncio.wait_for(run_controlled(
                    "required-check", is_cancelled,
                    structured_llm.ainvoke_with_rate_retry(provider, MESSAGES),
                ), 1)
    assert not calls
    if state is not None:
        assert not state.submission_may_exist
        assert state.attempt_count == 0
        assert not state.last_attempt_rejected


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "timeout", "cancel"])
async def test_new_gemini_proxy_closes_fresh_client_on_all_outcomes(outcome, scheduler, monkeypatch):
    started, closed = asyncio.Event(), asyncio.Event()
    states = []

    async def invoke(options):
        started.set()
        if outcome != "success":
            await asyncio.Event().wait()
        return SimpleNamespace(content="complete")

    async def close():
        closed.set()

    async with provider_for("gemini_proxy", invoke, monkeypatch) as provider:
        provider._build_client_sync().aclose = close

        async def work():
            with response_timeout_scope(0.03 if outcome == "timeout" else 300, response_only=True) as state:
                states.append(state)
                return await provider.ainvoke(MESSAGES)

        task = asyncio.create_task(work())
        if outcome == "cancel":
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "timeout":
            with pytest.raises(ProviderRequestError, match="provider_timeout"):
                await task
        else:
            assert (await task).content == "complete"
    await asyncio.wait_for(closed.wait(), 2)
    await turns()
    assert closed.is_set()
    assert states[0].submission_may_exist is (outcome != "success")
    assert scheduler.active == scheduler.host_capacity.active == 0
    assert scheduler.proxy_slots._value == 50


@pytest.mark.asyncio
async def test_gemini_returns_response_before_close_and_retains_cleanup_slot(scheduler, monkeypatch):
    close_started, release_close, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    states = []

    async def invoke(options):
        return SimpleNamespace(content="complete")

    async def close():
        close_started.set()
        await release_close.wait()
        closed.set()

    async with provider_for("gemini_proxy", invoke, monkeypatch) as provider:
        provider._build_client_sync().aclose = close

        async def work():
            with response_timeout_scope(300, response_only=True) as state:
                states.append(state)
                return await provider.ainvoke(MESSAGES)

        task = asyncio.create_task(work())
        try:
            await asyncio.wait_for(close_started.wait(), 1)
            assert (await task).content == "complete"
            assert scheduler.proxy_slots._value == 49
            assert not states[0].submission_may_exist
        finally:
            release_close.set()
            await asyncio.wait_for(closed.wait(), 1)
            await turns()
    assert scheduler.active == scheduler.host_capacity.active == 0
    assert scheduler.proxy_slots._value == 50


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["hang", "error"])
async def test_new_gemini_close_failure_does_not_discard_response(failure, scheduler, monkeypatch):
    monkeypatch.setattr(GeminiProvider, "_CLIENT_CLOSE_SECONDS", 0.02)
    closed = asyncio.Event()

    async def invoke(options):
        return SimpleNamespace(content="complete")

    async def close():
        try:
            if failure == "hang":
                await asyncio.Event().wait()
            raise RuntimeError("synthetic cleanup failure")
        finally:
            closed.set()

    async with provider_for("gemini_proxy", invoke, monkeypatch) as provider:
        provider._build_client_sync().aclose = close
        with response_timeout_scope(300, response_only=True) as state:
            result = await provider.ainvoke(MESSAGES)
    assert result.content == "complete" and not state.submission_may_exist
    await asyncio.wait_for(closed.wait(), 2)
    assert closed.is_set()


@pytest.mark.asyncio
async def test_unscoped_gemini_proxy_uses_cancellable_sdk_and_closes_client(scheduler, monkeypatch):
    calls = []

    async def invoke(options):
        calls.append(options)
        return SimpleNamespace(content="complete")

    async def close():
        calls.append("closed")

    def forbidden(*args, **kwargs):
        pytest.fail("ordinary proxy call used an uncancellable sync request")

    async with provider_for("gemini_proxy", invoke, monkeypatch) as provider:
        client = provider._build_client_sync()
        client.invoke, client.aclose = forbidden, close
        with response_timeout_scope(300):
            result = await provider.ainvoke(MESSAGES)
    await turns()
    assert result.content == "complete" and calls == [{}, "closed"]
    assert scheduler.active == scheduler.host_capacity.active == 0


@pytest.mark.asyncio
async def test_timeout_with_old_429_context_uses_only_timeout_retry(scheduler, monkeypatch):
    calls = []
    sleeps = []
    async def sleep(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(structured_llm._invoke_with_rate_retry.retry, "sleep", sleep)

    async def invoke(options):
        calls.append(options)
        error = httpx.ReadTimeout("new request has unknown result")
        error.__context__ = structured_llm.RateLimitError("provider_rate_limited")
        raise error

    async with provider_for("openai", invoke, monkeypatch) as provider:
        with response_timeout_scope(300, response_only=True) as state:
            with pytest.raises(structured_llm.ResponseTimeoutError):
                await structured_llm.ainvoke_with_rate_retry(provider, MESSAGES)
    assert len(calls) == state.attempt_count == 4 and sleeps == [0, 0, 0]
    assert state.submission_may_exist and not state.last_attempt_rejected


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_by", ["host_memory", "endpoint_concurrency"])
async def test_question_phase_charges_provider_retry_after_long_local_queue(monkeypatch, scheduler, blocked_by):
    from backend.config import settings
    from backend.llm.concurrency import MEMORY_PER_CALL, quota_key
    from backend.services.workflow_deadlines import processing_budget, run_owned_work

    loop = asyncio.get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)
    scheduler.clock = loop.time
    total_kib, available_kib = 3988992, 224692  # Pre-reclaim sample from the 4 GiB R26 guest.
    monkeypatch.setattr(scheduler, "memory_reader", lambda: (available_kib * 1024, total_kib * 1024))
    monkeypatch.setattr(scheduler, "memory_reclaimer", lambda: False)
    monkeypatch.setattr(settings, "max_concurrent_llm_per_endpoint", 1)
    sends = []

    async def invoke(_):
        sends.append(now)
        if len(sends) == 1:
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        return SimpleNamespace(content="retained result")

    async def retry_wait(seconds):
        nonlocal now
        assert seconds == pytest.approx(65, rel=0, abs=1e-8)
        now += seconds
        scheduler.wake.set()

    monkeypatch.setattr(structured_llm._invoke_with_rate_retry.retry, "sleep", retry_wait)
    async with provider_for("relay_openai_chat_completions", invoke, monkeypatch) as provider:
        holder = None
        if blocked_by == "endpoint_concurrency":
            available_kib = 1800000
            endpoint = providers.endpoint_key(provider.config)
            holder = await scheduler.acquire(key=quota_key(provider.config, endpoint), owner="other-task",
                endpoint=endpoint, endpoint_limit=1, rpm=0, memory=MEMORY_PER_CALL)

        async def work():
            nonlocal now
            async with processing_budget("question", kind="question_preparation") as phase:
                async def recognize():
                    with response_timeout_scope(180, response_only=True):
                        return await structured_llm.ainvoke_with_rate_retry(provider, MESSAGES)
                result = await run_owned_work(recognize())
                now += 300  # Subsequent question preparation and saving.
                return result.content, phase.elapsed

        task = asyncio.create_task(work())
        try:
            await turns()
            assert scheduler.queue and not sends
            # In the memory case the last five seconds span the next sample.
            now += 1564.5 if blocked_by == "host_memory" else 1569.5
            scheduler.wake.set()
            await turns()
            assert scheduler.queue and not sends
            if holder is not None:
                holder.release()
                holder = None
            else:
                available_kib = 1224128  # First observed R26 sample that permits a small request.
                now += 5  # Refresh the scheduler's host-memory sample.
            scheduler.wake.set()
            result, spent = await task
            assert result == "retained result"
            assert len(sends) == 2
            assert sends[1] - sends[0] == pytest.approx(65, rel=0, abs=1e-8)
            assert spent == pytest.approx(365, abs=.01)
        finally:
            if holder is not None:
                holder.release()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
