"""Shared admission through real wrappers/recognition; only synthetic models."""
import asyncio
from types import SimpleNamespace

import pytest

from backend.llm import registry as registry_module
from backend.llm.providers import BaseProvider, LLMResponse, VisionImage
from backend.models import ProviderConfig
from backend.tests.test_admin_business_config import client, save


class FakeProvider(BaseProvider):
    provider_type = "openai"
    supports_vision = True

    def __init__(self, config=None):
        super().__init__(config or ProviderConfig(provider_type="openai", model="synthetic", api_key="fake"))
        self.calls = []
        self.sdk_attempts = 0
        self.outcome = "ok"

    def _build_client_sync(self):
        pytest.fail("Synthetic provider must never construct a real SDK client")

    async def ainvoke(self, messages, *, max_output_tokens=None):
        self.calls.append((messages, max_output_tokens))
        self.sdk_attempts += 3 if self.outcome == "internal_retry" else 1
        await asyncio.sleep(0)
        if self.outcome == "failed":
            raise RuntimeError("synthetic failure")
        if self.outcome == "cancelled":
            raise asyncio.CancelledError()
        return LLMResponse(content="1. x = -2", provider=self.provider_id, model=self.model, duration_ms=1)


IMAGES = [VisionImage(b"synthetic-image", "image/png", "source.png")]


@pytest.fixture
def shared_registry(client, monkeypatch):
    from backend.tests.shared_pool_fixtures import seed_model
    seed_model(monkeypatch)
    return registry_module._build_scoped_registry(SimpleNamespace(id="teacher"))
