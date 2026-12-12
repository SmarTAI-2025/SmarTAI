import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.knowledge.query_plan import QueryPlan, QueryPlanner, fuse_results
from backend.llm.providers import LLMResponse
from backend.llm.request_timeouts import current_response_scope
from backend.models import ProviderConfig
from backend.tools.knowledge import KnowledgeChunk
from backend.tests.test_provider_response_deadlines import ROUTES, provider_for, scheduler  # noqa: F401


class Provider:
    config = ProviderConfig(provider_type="zhipu", api_key="unit-test-only", model="test")

    def __init__(self, queries=None, raw=None):
        self.queries = queries or ["An English search query"]
        self.raw, self.calls, self.messages = raw, 0, []

    async def ainvoke(self, messages, **kwargs):
        return await current_response_scope().run_response(lambda: self.reply(messages, **kwargs))

    async def reply(self, messages, **kwargs):
        self.calls += 1
        self.messages = messages
        assert kwargs == {"max_output_tokens":640}
        await asyncio.sleep(0)
        return LLMResponse(self.raw if self.raw is not None else json.dumps({"queries":self.queries}),
                           "fake", "test", 1, input_tokens=20, output_tokens=10)


@pytest.mark.asyncio
async def test_scoped_singleflight_reuses_plan_not_usage_or_corpus():
    planner, provider = QueryPlanner(), Provider()
    results = await asyncio.gather(*(planner.plan("一个查询", provider=provider, scope="owner:1") for _ in range(8)))
    assert provider.calls == sum(r.provider_calls for r in results) == 1
    assert sum((r.input_tokens or 0) for r in results) == 20
    assert json.loads(provider.messages[1].content) == {"query":"一个查询"}
    assert (await planner.plan("一个查询", provider=provider, scope="owner:1")).cached
    await planner.plan("一个查询", provider=provider, scope="owner:2")
    assert provider.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ['{"queries":["Exercise 9.9.9"]}', '{"queries":["x^{2}"]}',
                                   '{"queries":["https://untrusted.example"]}', '{"queries":[1]}',
                                   'not JSON', 'secret-do-not-return' * 1000])
async def test_untrusted_output_cannot_rewrite_constraints_or_leak_raw_errors(raw):
    provider, planner = Provider(raw=raw), QueryPlanner()
    plan = await planner.plan("x^{-1}", provider=provider, scope="owner")
    assert not plan.queries and plan.provider_calls == 1
    assert "secret" not in repr(plan)
    assert not plan.cached
    assert (await planner.plan("x^{-1}", provider=provider, scope="owner")).provider_calls == 1
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_exact_id_never_calls_model_and_unknown_scope_never_calls_model():
    provider, planner = Provider(), QueryPlanner()
    assert (await planner.plan("Exercise 9.9.9", provider=provider, scope="owner")).status == "exact_identifier"
    assert not (await planner.plan("query", provider=provider, scope=None)).queries
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_rewrite_preserves_negation_and_numeric_conditions():
    provider = Provider(queries=["injective linear map", "not injective map in dimension 4"])
    plan = await QueryPlanner().plan("not injective map in dimension 5", provider=provider, scope="owner")
    assert not plan.queries


@pytest.mark.asyncio
async def test_shared_pool_never_receives_extra_query_call():
    provider = Provider()
    provider.is_shared_pool = True
    assert (await QueryPlanner().plan("a query", provider=provider, scope="owner")).provider_calls == 0
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_concurrent_timeout_is_not_replayed_until_next_search():
    class Slow(Provider):
        async def reply(self, *args, **kwargs):
            if self.calls < 4:
                self.calls += 1
                await asyncio.sleep(1)
            return await super().reply(*args, **kwargs)

    provider, planner = Slow(), QueryPlanner(timeout=.01)
    async def search():
        return await planner.plan("finite group", provider=provider, scope="owner")

    failed = await asyncio.gather(search(), search())
    assert all(r.status == "rewrite_timeout" and not r.cached for r in failed)
    assert sum(r.provider_calls for r in failed) == provider.calls == 4
    assert (await search()).provider_calls == 1
    assert (await search()).cached and provider.calls == 5


@pytest.mark.asyncio
async def test_cancelled_search_releases_waiters_and_later_retries_skip_legacy_failures():
    entered = asyncio.Event()

    class Interrupted(Provider):
        async def reply(self, *args, **kwargs):
            if not entered.is_set():
                self.calls += 1
                entered.set()
                await asyncio.Future()
            return await super().reply(*args, **kwargs)

    planner, provider = QueryPlanner(), Interrupted()
    async def search():
        return await planner.plan("finite group", provider=provider, scope="owner")

    first = asyncio.create_task(search())
    await entered.wait()
    waiter = asyncio.create_task(search())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    interrupted = await waiter
    assert interrupted.status == "rewrite_cancelled" and not interrupted.cached and interrupted.provider_calls == 0
    assert (await search()).provider_calls == 1
    key, (expiry, _) = next(iter(planner._cache.items()))
    planner._cache[key] = (expiry, QueryPlan(status="rewrite_unavailable"))
    assert (await search()).provider_calls == 1
    assert (await search()).cached and provider.calls == 3


def test_rrf_deduplicates_per_query_and_retains_original_citations():
    first = KnowledgeChunk("original", "book", .1, {"chunk_id":"one"})
    second = KnowledgeChunk("other", "book", 1, {"chunk_id":"two"})
    result = fuse_results([[second, first], [first, first]], 2)
    assert result[0].content == "original" and result[0].citation == first.citation
    assert len(result) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_byok_daily_quota_stops_this_search_and_next_click_sends(route, scheduler, monkeypatch):
    from backend.llm.providers import ProviderRequestError
    calls = []

    async def upstream(_):
        calls.append(route)
        if len(calls) == 1:
            raise ProviderRequestError("provider_daily_quota_exceeded", status_code=429)
        return SimpleNamespace(content='{"queries":["finite groups"]}')

    planner = QueryPlanner()
    async with provider_for(route, upstream, monkeypatch) as provider:
        for status, count, cached in (("rewrite_unavailable", 1, False), ("rewritten", 1, False), ("rewritten", 0, True)):
            result = await planner.plan("finite group", provider=provider, scope="owner")
            assert (result.status, result.provider_calls, result.cached) == (status, count, cached)
    assert calls == [route, route]


@pytest.mark.parametrize("status,payload,expected", [
    (400, {"error":{"message":"User location is not supported for the API use.", "status":"FAILED_PRECONDITION"}}, "provider_region_unsupported"),
    (400, {"error":{"message":"secret-not-for-ui", "details":[{"reason":"API_KEY_INVALID"}]}}, "provider_auth_failed"),
    (404, {"error":{"message":"secret-not-for-ui"}}, "provider_model_not_found"),
])
def test_actual_google_errors_reach_safe_background_codes(status, payload, expected):
    errors = pytest.importorskip("google.genai.errors")
    from backend.services.background_errors import classify_background_error
    original = errors.ClientError(status, payload)
    wrapper = RuntimeError("provider call failed")
    wrapper.__cause__ = original
    assert classify_background_error(wrapper, "provider_request_failed") == expected

_GOOD = '{"queries":["finite group even order"]}'
_WRAPPED = "```json\n" + _GOOD + "\n```"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "Answer:\n" + _WRAPPED, _WRAPPED + "\nDone.", _WRAPPED + "\n" + _WRAPPED,
    "```json\n" + _WRAPPED + "\n```", _WRAPPED[:-1], _WRAPPED.replace("json", "python"),
    _GOOD + _GOOD, '{"queries":["a"],"queries":["b"]}', r'{"queries":["a"],"quer\u0069es":["b"]}',
    _GOOD[:-1] + ',"answer":"value"}', _GOOD[:-2], '{"queries":[]}', '{"queries":[""]}',
    '{"queries":["HTTPS://bad.example"]}', r'{"queries":["\ud800"]}', r'{"queries":["\u0060\u0060\u0060"]}',
    _WRAPPED.ljust(8193), _WRAPPED.replace(_GOOD, _GOOD + "\n" + _GOOD),
    _WRAPPED.replace(_GOOD, '{"queries":["first"],"queries":["second"]}'),
])
async def test_reject_ambiguous_or_unsafe_replies_then_retry(raw):
    planner, provider = QueryPlanner(), Provider(raw=raw)
    for attempt in (raw, "   ```JSON\r\n" + _GOOD + "\r\n```\n"):
        provider.raw = attempt
        result = await planner.plan("偶数阶有限群", provider=provider, scope="owner")
        assert not result.cached
        assert bool(result.queries) == (attempt != raw)
    assert provider.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("original,changed", [
    ("velocity -12 mV", "velocity +12 mV"), ("wavelength 5 nm", "wave 5 m"),
    ("x⁻¹", "x¹"), ("return x > 0", "return x < 0"), ("solve x+y", "evaluate x-y"),
    ("y=2", "z=2"), ("not zero", "zero"), ("offset +2", "offset -2"),
    ("x + y - z", "x + y + z"), ("x - 1", "x + 1"),
    ("wait two hours", "wait two minutes"), ("retain for 30 days", "retain for 30 weeks"),
])
async def test_fences_do_not_relax_constraints(original, changed):
    provider = Provider(raw="```\n" + json.dumps({"queries": [changed]}) + "\n```")
    plan = await QueryPlanner().plan(original, provider=provider, scope="owner")
    assert not plan.queries and not plan.cached


@pytest.mark.asyncio
async def test_owner_purpose_route_version_and_late_miss_are_independent():
    planner, provider = QueryPlanner(), Provider(raw=_WRAPPED)
    ref = dict(document_id="a", content_version="1", source_sha256="file", index_version="index", chunk_count=1)

    async def request(scope="owner:a", version="1"):
        return await planner.plan("偶数阶有限群", provider=provider, scope=scope,
                                  references=[dict(ref, content_version=version)])

    first = await request()
    assert (await request()).cached
    assert not (await request(scope="grading:a")).cached
    assert not (await request(version="2")).cached
    planner.discard_unmatched(first)
    assert not (await request()).cached
    planner.discard_unmatched(first)
    assert (await request()).cached and (await request(version="2")).cached
    provider.config = provider.config.model_copy(update={"byok_connection_id": "other"})
    assert not (await request()).cached
    assert provider.calls == 5


def test_singleflight_across_worker_event_loops():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    planner, provider = QueryPlanner(), Provider(raw=_WRAPPED)
    ready = threading.Barrier(8)

    def search(_):
        ready.wait(timeout=10)
        return asyncio.run(planner.plan("偶数阶有限群", provider=provider, scope="grading:run"))

    with ThreadPoolExecutor(max_workers=8) as pool:
        batch = list(pool.map(search, range(8)))
    assert provider.calls == sum(plan.provider_calls for plan in batch) == 1
    assert all(plan.queries == ("finite group even order",) for plan in batch)
