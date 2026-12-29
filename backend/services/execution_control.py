"""Per-run cancellation and provider retry state, inherited by child coroutines.

Durable repositories remain authoritative. This small cache wakes local work
immediately and observes cancellation from other processes without model calls.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import logging
import time
from typing import Awaitable, Callable
from weakref import WeakKeyDictionary

from backend.llm.provider_errors import CONFIGURATION_FAILURE_LIMIT

_current: ContextVar[ExecutionControl | None] = ContextVar("execution_control", default=None)
_running: dict[str, ExecutionControl] = {}
logger = logging.getLogger(__name__)


def provider_key(provider) -> str:
    config = getattr(provider, "config", None)
    value = "\0".join(str(getattr(config, key, "")) for key in (
        "provider_type", "model", "base_url", "wire_protocol", "api_key",
    )) if config is not None else str(getattr(provider, "provider_id", id(provider)))
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass
class _RateWait:
    key: str
    progress: dict
    wake: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _RateCycle:
    gate: float
    until: float
    hinted: bool = False
    extra_used: bool = False


@dataclass
class _RateCycles:
    until: float = 0.0
    failures: int = 0
    extra_granted: bool = False
    extra_remaining: int = 0
    pending: Counter = field(default_factory=Counter)
    cycles: list[_RateCycle] = field(default_factory=list)
    latest_success: float = float("-inf")
    recovery_gate: float = float("inf")


@dataclass
class ExecutionControl:
    job_id: str
    is_cancelled: Callable[[], bool]
    task: asyncio.Task
    persist_progress: Callable[[dict], Awaitable[None]] | None = None
    response_timeout_seconds: float | None = None
    blocked: dict[str, str] = field(default_factory=dict)
    waits: WeakKeyDictionary[asyncio.Task, _RateWait] = field(default_factory=WeakKeyDictionary)
    active_calls: dict[str, dict[asyncio.Timeout, Callable[[], bool]]] = field(default_factory=dict)
    stopped: bool = False
    rate_cycles: dict[str, _RateCycles] = field(default_factory=dict)
    configuration_failures: dict[str, tuple[str, int]] = field(default_factory=dict)
    operation_type: str | None = None
    transport_limit_reached: bool = False
    lease_id: str | None = field(default=None, repr=False)

    def record_configuration_result(self, provider, code: str | None = None) -> None:
        """Three consecutive matching configuration refusals stop this run only.

        Called once at the provider boundary, not again by each retry wrapper.
        Success and unrelated failures break the streak. Already sent requests
        still finish; their late successes never revoke an established stop.
        """
        key = provider_key(provider)
        if code is None:
            self.configuration_failures.pop(key, None)
            return
        previous, count = self.configuration_failures.get(key, (None, 0))
        count = count + 1 if previous == code else 1
        self.configuration_failures[key] = (code, count)
        if count == CONFIGURATION_FAILURE_LIMIT:
            logger.warning("Stopping unsent model calls after consecutive configuration failures; code=%s count=%d", code, count)
            self.block(provider, code)

    def rate_started(self, provider, *, started_at: float) -> None:
        state = self.rate_cycles.setdefault(provider_key(provider), _RateCycles())
        state.pending[started_at] += 1

    def rate_limited(self, provider, *, started_at: float, until: float, hinted: bool = False) -> None:
        state = self.rate_cycles.setdefault(provider_key(provider), _RateCycles())
        if started_at >= state.until:
            state.recovery_gate = min(state.recovery_gate, until)
            state.cycles.append(_RateCycle(state.until, until, hinted=hinted))
        state.until = max(state.until, until)
        self._settle_cycles(provider, state)

    def rate_recovered(self, provider, *, started_at: float, adjusted: bool = False) -> None:
        state = self.rate_cycles.setdefault(provider_key(provider), _RateCycles())
        if started_at >= state.recovery_gate:
            state.latest_success = max(state.latest_success, started_at)
        if adjusted and not state.extra_granted:
            state.extra_granted = True
            state.extra_remaining = 2
        self._settle_cycles(provider, state)

    def rate_finished(self, provider, *, started_at: float) -> None:
        state = self.rate_cycles[provider_key(provider)]
        state.pending[started_at] -= 1
        if state.pending[started_at] <= 0:
            del state.pending[started_at]
        self._settle_cycles(provider, state)

    def _settle_cycles(self, provider, state: _RateCycles) -> None:
        # A response admitted after an earlier cooldown can arrive during the
        # next cooldown. Associate it with its admission cycle, not arrival time.
        recovered = next((i for i in range(len(state.cycles) - 1, -1, -1)
                          if state.latest_success >= state.cycles[i].gate), -1)
        if recovered >= 0:
            del state.cycles[:recovered + 1]
        state.failures = 0
        for cycle in state.cycles:
            # Never declare a whole cycle unsuccessful while its siblings run.
            if any(cycle.gate <= start < cycle.until for start in state.pending):
                break
            state.failures += 1
            if state.failures >= (4 if cycle.hinted else 3) and not cycle.extra_used:
                if state.extra_remaining:
                    state.extra_remaining -= 1
                    cycle.extra_used = True
                else:
                    self.block(provider, "provider_rate_limited")
                    break

    def stop(self) -> None:
        if not self.stopped:
            self.stopped = True
            self.task.cancel()

    async def check(self, provider) -> None:
        await self.finish_wait(provider)
        from backend.llm.request_timeouts import provider_local_step
        if self.stopped or await provider_local_step(asyncio.to_thread(self.is_cancelled)):
            raise asyncio.CancelledError()
        self.check_local(provider)

    def check_local(self, provider) -> None:
        """Reject a local stop or quota block without another database read."""
        if self.stopped or not owns_current_execution(self.job_id):
            raise asyncio.CancelledError()
        code = self.blocked.get(provider_key(provider))
        if code:
            from backend.llm.providers import ProviderRequestError
            error = ProviderRequestError(code)
            error.retryable = False
            raise error

    def block(self, provider, code: str) -> None:
        key = provider_key(provider)
        # A late in-flight 429 must preserve a more specific quota verdict.
        if key not in self.blocked or code != "provider_rate_limited":
            self.blocked[key] = code
        for wait in self.waits.values():
            if wait.key == key:
                wait.wake.set()
        for timer, in_flight in self.active_calls.get(key, {}).items():
            # Quota exhaustion and repeated rate limits stop unsent work.
            # An earlier timeout's unknown bill is not a current in-flight call.
            if not in_flight() and not timer.expired():
                timer.reschedule(asyncio.get_running_loop().time())

    @asynccontextmanager
    async def interruptible_call(self, provider, may_have_sent: Callable[[], bool], *,
                                 in_flight: Callable[[], bool]):
        """Interrupt only this model's calls, without cancelling the workflow task."""
        from backend.llm.providers import ProviderRequestError
        key = provider_key(provider)
        calls = self.active_calls.setdefault(key, {})
        timer = asyncio.timeout(None)
        try:
            async with timer:
                calls[timer] = in_flight
                yield
        except TimeoutError:
            if not timer.expired():
                raise
            error = ProviderRequestError(self.blocked[key])
            error.retryable = False
            error.submission_may_exist = may_have_sent()
            raise error from None
        finally:
            calls.pop(timer, None)
            if not calls:
                del self.active_calls[key]

    async def publish(self) -> None:
        if not owns_current_execution(self.job_id):
            return
        from backend.progress.tracker import get_reporter
        reporter = get_reporter(self.job_id)
        if reporter is not None:
            # Parallel calls can wait independently. Show the next retry per model.
            upcoming = {}
            for task, wait in self.waits.items():
                if task.done() or wait.key in self.blocked:
                    continue
                if wait.key not in upcoming or wait.progress["retry_at"] < upcoming[wait.key]["retry_at"]:
                    upcoming[wait.key] = wait.progress
            await reporter.set_model_waits(list(upcoming.values()))
            if self.persist_progress is not None:
                from backend.llm.request_timeouts import provider_local_step
                await provider_local_step(
                    self.persist_progress((await reporter.snapshot()).model_dump(mode="json")),
                    best_effort=True,
                )

    async def waiting(self, provider, attempt: int, limit: int, seconds: float) -> None:
        self.waits[asyncio.current_task()] = _RateWait(provider_key(provider), {
            "model": str(getattr(provider, "model", ""))[:120],
            "reason": "provider_rate_limited",
            "attempt": attempt, "max_attempts": limit,
            "retry_at": time.time() + seconds,
        })
        await self.publish()

    async def finish_wait(self, provider) -> bool:
        task = asyncio.current_task()
        wait = self.waits.get(task)
        if wait is None or wait.key != provider_key(provider):
            return False
        del self.waits[task]
        try:
            await self.publish()
        except Exception:
            logger.warning("Could not publish the end of a rate-limit wait")
        return True

    async def sleep_before_retry(self, seconds: float) -> None:
        wait = self.waits.get(asyncio.current_task())
        if wait is None:
            await asyncio.sleep(seconds)
        elif wait.key not in self.blocked:
            # A sibling exhausting this configuration wakes queued retries;
            # check() enforces the block before the next provider send.
            try:
                async with asyncio.timeout(seconds):
                    await wait.wake.wait()
            except TimeoutError:
                pass


def current_execution() -> ExecutionControl | None:
    return _current.get()


def owns_current_execution(job_id: str) -> bool:
    control = _current.get()
    return control is None or control.job_id != job_id or _running.get(job_id) is control


def local_claim_id(job_id: str) -> str | None:
    control = _running.get(job_id)
    return control.lease_id if control is not None else None


def cancel_replaced_local(job_id: str, previous: str | None) -> None:
    """After a successful claim, wake only the local owner seen before the DB await."""
    control = _running.get(job_id)
    if previous is None or control is None or control.lease_id != previous:
        return
    loop = control.task.get_loop()
    if loop is asyncio.get_running_loop():
        control.stop()
    elif not loop.is_closed():
        loop.call_soon_threadsafe(control.stop)


def cancel_local(job_id: str) -> None:
    control = _running.get(job_id)
    if control is not None:
        control.stop()


async def run_controlled(
    job_id: str, is_cancelled: Callable[[], bool], awaitable, *,
    persist_progress=None, response_timeout_seconds: float | None = None, operation_type: str | None = None,
    lease_id: str | None = None,
):
    control = ExecutionControl(
        job_id, is_cancelled, asyncio.current_task(), persist_progress,
        response_timeout_seconds=response_timeout_seconds, operation_type=operation_type, lease_id=lease_id,
    )
    token = _current.set(control)
    _running[job_id] = control

    async def watch():
        while True:
            await asyncio.sleep(1)
            if await asyncio.to_thread(is_cancelled):
                control.stop()
                return

    watcher = asyncio.create_task(watch())
    try:
        return await awaitable
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        if _running.get(job_id) is control:
            _running.pop(job_id, None)
        _current.reset(token)
