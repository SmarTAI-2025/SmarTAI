"""Physical calls, displayed limits and actual waits for mixed provider responses."""
from types import SimpleNamespace

import httpx
import pytest

from backend.llm.providers import ProviderRequestError, VisionImage
from backend.llm.request_timeouts import response_timeout_scope
from backend.services.execution_control import run_controlled
from backend.tests.test_provider_response_deadlines import MESSAGES, provider_for, scheduler  # noqa: F401
from backend.tools import structured_llm as llm


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["text", "vision", "structured"])
@pytest.mark.parametrize("sequence,waits,limits", [
    ([(502, None), (503, None), (200, None)], [1, 1], [11, 11]),
    ([(502, None), (429, None), (429, None)], [1, 65], [11, 3]),
    ([(502, None), (403, "15")], [1], [11]),
    ([(502, None), (504, None), (504, None)], [1, 0], [11, 3]),
    ([(502, None), (503, "0"), (502, "20"), (200, None)], [1, 0, 20], [11, 4, 4]),
    ([(502, None)] * 4 + [(503, "15")], [1, 1, 1, 1], [11] * 4),
    ([(503, "7")] * 4, [7, 7, 7], [4, 4, 4]),
    ([(429, "0")] * 3 + [(200, None)], [0, 0, 0], [4, 4, 4]),
    ([(429, "12")] * 4, [12, 12, 12], [4, 4, 4]),
    ([(403, "9")], [], []),
])
async def test_recovery_tracks_current_failure_and_total_sends(monkeypatch, scheduler, method, sequence, waits, limits):
    clock = 100.
    scheduler.clock = lambda: clock
    sends, sleeping, progress = [], [], []

    async def sleep(seconds):
        nonlocal clock
        sleeping.append(seconds)
        clock += seconds + 0.001
        scheduler.wake.set()

    async def report(_provider, state, **details):
        if state == "retrying":
            progress.append((details["attempt"], details["max_attempts"]))

    async def invoke(_):
        status, hint = sequence[len(sends)]
        sends.append(clock)
        if status == 200:
            return SimpleNamespace(content="recovered")
        headers = {"retry-after": hint} if hint is not None else {}
        return httpx.Response(status, headers=headers, json={"error": {"message": "request failed"}})

    monkeypatch.setattr(llm._invoke_with_rate_retry.retry, "sleep", sleep)
    monkeypatch.setattr(llm._ainvoke_with_retry.retry, "sleep", sleep)
    monkeypatch.setattr("backend.progress.recognition_activity.report_provider_state", report)

    async with provider_for("relay_openai_chat_completions", invoke, monkeypatch) as provider:
        async def work():
            with response_timeout_scope(180, response_only=True) as scope, llm.llm_attempt_budget():
                if method == "vision":
                    call = llm.ainvoke_vision_with_rate_retry(provider, "Read", [VisionImage(b"fixture", "image/png")])
                elif method == "structured":
                    call = llm.ainvoke_with_retry(provider, MESSAGES)
                else:
                    call = llm.ainvoke_with_rate_retry(provider, MESSAGES)
                if sequence[-1][0] == 200:
                    assert (await call).content == "recovered"
                else:
                    with pytest.raises((llm.TransientLLMError, llm.PermanentLLMError, ProviderRequestError)):
                        await call
                assert scope.attempt_count == len(sequence)
                if len(sequence) > 3 and sequence[-1][0] == 200:
                    # A nested formatter cannot borrow extra gateway or hinted sends.
                    with pytest.raises(llm.StructuredOutputInvalidError):
                        await llm.ainvoke_with_retry(provider, MESSAGES)
        await run_controlled("mixed-retry", lambda: False, work(), operation_type="grading")

    assert len(sends) == len(sequence)
    assert sleeping == pytest.approx(waits, abs=0.01)
    assert progress == list(zip(range(2, len(waits) + 2), limits))


@pytest.mark.asyncio
async def test_shared_cooldown_does_not_grant_extra_gateway_attempts(monkeypatch, scheduler):
    sends, waits = [], []
    async def invoke(_):
        sends.append(1)
        return httpx.Response(503, json={"error": {"message": "unavailable"}})

    async def sleep(seconds):
        waits.append(seconds)
    monkeypatch.setattr(llm._invoke_with_rate_retry.retry, "sleep", sleep)
    async with provider_for("relay_openai_chat_completions", invoke, monkeypatch) as provider:
        monkeypatch.setattr(provider, "_shared_cooldown_remaining", lambda: 17.0)
        async def work():
            with response_timeout_scope(180, response_only=True):
                with pytest.raises(llm.MissingProviderResponse):
                    await llm.ainvoke_with_rate_retry(provider, MESSAGES)
        await run_controlled("shared-cooldown", lambda: False, work(), operation_type="grading")
    assert sends == [1, 1, 1] and waits == [17, 17]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.ReadTimeout])
@pytest.mark.parametrize("method", ["text", "vision", "structured"])
async def test_fourth_transport_attempt_completes_without_intervention(monkeypatch, scheduler, transport, method):
    attempts = []
    async def send(_):
        attempts.append(1)
        if len(attempts) < 4:
            raise transport("test network interruption")
        return SimpleNamespace(content="completed")
    async def sleep(_):
        pass
    monkeypatch.setattr(llm._invoke_with_rate_retry.retry, "sleep", sleep)
    monkeypatch.setattr(llm._ainvoke_with_retry.retry, "sleep", sleep)
    async with provider_for("relay_openai_chat_completions", send, monkeypatch) as provider:
        async def work():
            with response_timeout_scope(180, response_only=True):
                if method == "structured":
                    reply = await llm.ainvoke_with_retry(provider, MESSAGES)
                elif method == "vision":
                    reply = await llm.ainvoke_vision_with_rate_retry(provider, "Read", [VisionImage(b"sample", "image/png")])
                else:
                    reply = await llm.ainvoke_with_rate_retry(provider, MESSAGES)
                assert reply.content == "completed"
        await run_controlled("transport-recovery", lambda: False, work(), operation_type="grading")
    assert len(attempts) == 4
