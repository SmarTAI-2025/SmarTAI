"""An image rejection applies only to the request that received it."""
from unittest.mock import AsyncMock

import pytest

from backend.llm.providers import ProviderRequestError, VisionImage
from backend.llm.registry import _GuardedSharedProvider
from backend.tests.test_shared_vision_quota import FakeProvider


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("supplemental,code", [(True, "provider_request_rejected"), (False, "provider_vision_not_supported")])
async def test_rejected_image_does_not_disable_later_read(shared, supplemental, code, monkeypatch):
    base = FakeProvider()
    provider = _GuardedSharedProvider(base, "teacher") if shared else base
    invoke = AsyncMock(side_effect=[ProviderRequestError("provider_vision_not_supported", status_code=400), "accepted"])
    monkeypatch.setattr(provider, "ainvoke", invoke)
    image = VisionImage(b"synthetic", "image/png", supplemental=supplemental)
    with pytest.raises(ProviderRequestError, match=code):
        await provider.ainvoke_vision("read", [image])
    assert base.can_attempt_vision
    assert await provider.ainvoke_vision("read whole page", [VisionImage(b"synthetic", "image/png")]) == "accepted"
    assert invoke.await_count == 2
