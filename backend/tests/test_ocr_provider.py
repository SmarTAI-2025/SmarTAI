from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from backend.llm.providers import BaseProvider, LLMResponse, VisionImage, ProviderRequestError
from backend.llm.registry import ExpertRegistry
from backend.models import ProviderConfig
from backend.skills.ocr_ingest import LLMVisionOCRSkill, OCRImage


class CapturingVisionProvider(BaseProvider):
    provider_type = "openai"
    supports_vision = True

    def __init__(self):
        super().__init__(ProviderConfig(provider_type="openai", api_key="test", model="gpt-4o"))
        self.messages = None
        self.response_content = "ok"

    def _build_client_sync(self):
        raise AssertionError("ainvoke_vision test should not build a real client")

    async def ainvoke(self, messages):
        self.messages = messages
        return LLMResponse(
            content=self.response_content,
            provider=self.provider_id,
            model=self.model,
            duration_ms=1.0,
            input_tokens=12,
            output_tokens=3,
        )


class TextOnlyProvider(BaseProvider):
    provider_type = "zhipu"
    supports_vision = False

    def __init__(self):
        super().__init__(ProviderConfig(provider_type="zhipu", api_key="test", model="glm-4.5-air", image_capability_status="unsupported"))

    def _build_client_sync(self):
        raise AssertionError("not used")


@pytest.mark.asyncio
async def test_base_provider_ainvoke_vision_builds_data_url_blocks():
    provider = CapturingVisionProvider()

    response = await provider.ainvoke_vision(
        "transcribe",
        [VisionImage(data=b"abc", media_type="image/png", filename="page.png")],
    )

    assert response.content == "ok"
    message = provider.messages[0]
    assert message.content[0] == {"type": "text", "text": "transcribe"}
    assert message.content[1]["type"] == "image_url"
    assert message.content[1]["image_url"]["url"] == "data:image/png;base64,YWJj"


@pytest.mark.asyncio
async def test_text_only_provider_rejects_vision():
    provider = TextOnlyProvider()

    with pytest.raises(ProviderRequestError, match="provider_vision_not_supported"):
        await provider.ainvoke_vision(
            "transcribe",
            [VisionImage(data=b"abc", media_type="image/png", filename="page.png")],
        )


def test_registry_pick_vision_never_replaces_stage_selected_provider():
    registry = ExpertRegistry()
    registry._providers.clear()
    registry._configs.clear()

    vision = MagicMock()
    vision.provider_id = "openai:gpt-4o"
    vision.supports_vision = True
    text = MagicMock()
    text.provider_id = "zhipu:glm"
    text.supports_vision = False

    registry._providers[vision.provider_id] = vision
    registry._configs[vision.provider_id] = ProviderConfig(provider_type="openai", api_key="k", model="gpt-4o")
    registry._providers[text.provider_id] = text
    registry._configs[text.provider_id] = ProviderConfig(provider_type="zhipu", api_key="k", model="glm-4.5-air")

    assert registry.pick_vision(vision) is vision
    assert registry.pick_vision(text) is None
    assert registry.pick_vision() is vision


@pytest.mark.asyncio
async def test_ocr_skill_preserves_provider_response_metadata():
    skill = LLMVisionOCRSkill(CapturingVisionProvider())

    result = await skill.recognize_images(
        [OCRImage(data=b"abc", media_type="image/png", label="page.png")],
        "problems",
    )

    assert result.text == "ok"
    assert result.provider == "openai:gpt-4o"
    assert result.model == "gpt-4o"
    assert result.duration_ms == 1.0
    assert result.input_tokens == 12
    assert result.output_tokens == 3


@pytest.mark.asyncio
async def test_ocr_skill_requests_and_normalizes_markdown_math():
    provider = CapturingVisionProvider()
    provider.response_content = "Evaluate\n\\int_{0}^{1} x e^{x^2} dx."
    skill = LLMVisionOCRSkill(provider)

    result = await skill.recognize_images(
        [OCRImage(data=b"abc", media_type="image/png", label="page.png")],
        "problems",
    )

    assert "$...$" in provider.messages[0].content[0]["text"]
    assert result.text == "Evaluate\n$\\int_{0}^{1} x e^{x^2} dx$."


@pytest.mark.asyncio
async def test_submission_ocr_prompt_preserves_math_layout_and_code_lines():
    provider = CapturingVisionProvider()
    skill = LLMVisionOCRSkill(provider)

    await skill.recognize_images(
        [OCRImage(data=b"abc", media_type="image/png", label="submission.png")],
        "submissions",
    )

    prompt = provider.messages[0].content[0]["text"]
    assert "保留题号和小问编号" in prompt
    assert "不转写题干" in prompt
    assert "学生在解答中重写的公式" in prompt
    assert "上标、下标、分数、根号、积分号" in prompt
    assert "不要把 `x²` 转成 `x2`" in prompt
    assert "代码块" in prompt
    assert "可见的 `\\n`" in prompt
