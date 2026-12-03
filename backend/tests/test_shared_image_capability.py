"""Shared probes use synthetic pixels/providers and the real owner quota guard."""
import time

import pytest

from backend.db.shared_image_repository import shared_image_evidence, set_shared_image_evidence
from backend.llm.registry import _build_scoped_registry
from backend.models import ProviderConfig, User
from backend.tests.test_shared_vision_quota import client, shared_registry


@pytest.mark.parametrize("change", [
    {"model": "changed"}, {"api_key": "changed-key"}, {"base_url": "https://relay.example.com/v1"},
    {"wire_protocol": "anthropic_messages", "base_url": "https://relay.example.com"},
])
def test_shared_config_edit_and_revert_never_revives_previous_proof(client, change):
    config = ProviderConfig(provider_type="openai", model="original", api_key="fake")
    original = shared_image_evidence("teacher", config, create=True)
    assert set_shared_image_evidence("teacher", original, status="passed", checked_at=time.time(), reason="image_probe_answer_correct")
    changed = shared_image_evidence("teacher", config.model_copy(update=change))
    assert changed.status == "unverified" and changed.checked_at is None
    reverted = shared_image_evidence("teacher", config)
    assert reverted.status == "unverified" and reverted.updated_at != original.updated_at
    assert not set_shared_image_evidence("teacher", original, status="passed", checked_at=time.time(), reason="old")


@pytest.mark.parametrize("status", ["passed", "unsupported"])
def test_shared_listing_uses_the_real_adapters_owner_scoped_image_evidence(shared_registry, monkeypatch, status):
    from backend.llm.providers import build_provider
    monkeypatch.setattr("backend.llm.registry.build_provider", build_provider)
    config = shared_registry.pick_default().config
    snapshot = shared_image_evidence("teacher", config, create=True)
    assert set_shared_image_evidence("teacher", snapshot, status=status, checked_at=time.time(), reason="test")
    registry = _build_scoped_registry(User(id="teacher", username="teacher"))
    assert registry.pick_default().config.image_capability_status == status
    assert registry.list_configs()[0]["image_capability_status"] == status


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
async def test_crop_rejection_does_not_disable_later_primary_read(shared, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from backend.llm.providers import ProviderRequestError, VisionImage
    from backend.llm.registry import _GuardedSharedProvider
    from backend.tests.test_shared_vision_quota import FakeProvider

    base = FakeProvider()
    base._image_rejection_recorder = Mock()
    provider = _GuardedSharedProvider(base, "teacher") if shared else base
    invoke = AsyncMock(side_effect=[ProviderRequestError("provider_vision_not_supported", status_code=400), "accepted"])
    monkeypatch.setattr(provider, "ainvoke", invoke)
    crop = VisionImage(b"synthetic", "image/png", supplemental=True)
    with pytest.raises(ProviderRequestError, match="^provider_request_rejected$"):
        await provider.ainvoke_vision("read crop", [crop])
    assert base.can_attempt_vision
    base._image_rejection_recorder.assert_not_called()
    assert await provider.ainvoke_vision("read whole page", [VisionImage(b"synthetic", "image/png")]) == "accepted"
    assert invoke.await_count == 2
