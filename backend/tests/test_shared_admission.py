"""Exercise persisted admission through the real text/vision request boundary."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from backend.api import experts
from backend.config import settings
from backend.db import provider_repository as repository
from backend.llm import providers
from backend.llm.concurrency import ModelScheduler, quota_key
from backend.llm.registry import _build_scoped_registry
from backend.tests.test_adaptive_admission import profile
from backend.tests.test_automatic_model_scheduling import FakeClock, FakeHost
from backend.tests.test_image_capability import saved


def test_platform_profile_has_one_winner_for_insert_and_update():
    fingerprint = "a" * 64
    for generation in (1, 2):
        barrier = Barrier(2)
        def save(interval):
            candidate = dict(profile(revision=0, generation=generation), interval_seconds=interval)
            barrier.wait(timeout=5)
            return repository.record_shared_adaptive_limits(fingerprint, candidate)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(save, (7, 13)))
        assert sorted(outcomes) == [False, True]
        states = repository.load_adaptive_states({"one": (None, fingerprint), "new": (None, "b" * 64)})
        winner = states["one"]["profile"]
        assert winner["interval_seconds"] == (7, 13)[outcomes.index(True)]
        assert winner["generation"] == generation and states["new"]["profile"] is None


@pytest.mark.asyncio
async def test_byok_image_probe_observes_saved_interval_even_in_a_fresh_scheduler(monkeypatch):
    provider_id, user = saved("probe-interval")
    stored = repository.get_provider_config(user.id, provider_id, master_key=settings.provider_encryption_key)
    assert repository.record_adaptive_limits(user.id, provider_id, profile(revision=stored.updated_at),
                                             expected_updated_at=stored.updated_at)
    registry = _build_scoped_registry(user)
    provider = registry.get(provider_id)
    key = quota_key(provider.config, providers.endpoint_key(provider.config))
    clock = FakeClock()
    scheduler = ModelScheduler(clock=clock, host_capacity=FakeHost(), memory_reader=lambda: None)
    monkeypatch.setattr(providers, "get_scheduler", lambda: scheduler)
    sdk_call = AsyncMock(return_value=AIMessage(content="ok"))
    monkeypatch.setattr(type(provider), "_get_client", AsyncMock(return_value=SimpleNamespace(ainvoke=sdk_call)))
    monkeypatch.setattr(experts, "make_image_challenge", lambda: (b"image", "ok"))
    scheduler.budget(key, 0).last_start = clock() - 2
    queued = asyncio.Event()
    acquire = scheduler.acquire
    async def observe(**kwargs):
        queued.set()
        return await acquire(**kwargs)
    monkeypatch.setattr(scheduler, "acquire", observe)
    task = asyncio.create_task(experts.verify_provider_image(provider_id, current=user, registry=registry))
    try:
        await asyncio.wait_for(queued.wait(), 2)
        assert scheduler.budgets[key].interval == 10
        clock.advance(7, scheduler)
        await asyncio.sleep(0)
        sdk_call.assert_not_awaited()
        clock.advance(1, scheduler)
        assert (await asyncio.wait_for(task, 2))["image_capability_status"] == "passed"
        sdk_call.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if scheduler._adaptive_refresh_task:
            await scheduler._adaptive_refresh_task


def test_leased_key_shares_admission_across_owners_and_separates_rotated_keys(monkeypatch):
    from backend.llm.registry import build_configured_provider
    from backend.tests.shared_pool_fixtures import seed_model
    config, route = seed_model(monkeypatch)
    def selected(owner, secret):
        return build_configured_provider(config.model_copy(update={"scheduling_owner": owner, "api_key": secret}),
                                         stored=None, shared_pool=True)
    first = selected("first", route.secret)
    second = selected("second", route.secret)
    rotated = selected("first", "different-test-key")
    assert first._adaptive_source == second._adaptive_source != rotated._adaptive_source
    assert quota_key(first.config, providers.endpoint_key(first.config)) == quota_key(second.config, providers.endpoint_key(second.config))
    assert route.secret not in str(first._adaptive_source)
