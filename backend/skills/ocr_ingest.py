"""OCR ingest skill: turn images/scanned pages into Markdown text.

This is intentionally separate from ``GradingSkill``. Grading skills operate
after problems and student answers have already been parsed; this skill sits
before ingest_agent and converts non-text uploads into text that the existing
pipeline can review and grade.
"""
from __future__ import annotations
from backend.llm.image_capability import can_attempt_images

from dataclasses import dataclass, field
from typing import Literal, Protocol

from backend.config import settings
from backend.llm.providers import BaseProvider, VisionImage
from backend.tools.baidu_unlimited_ocr import (
    PROVIDER_ID as BAIDU_UNLIMITED_OCR_PROVIDER_ID,
    BaiduUnlimitedOCRClient,
    BaiduUnlimitedOCRError,
)
from backend.tools.structured_llm import ainvoke_vision_with_rate_retry, format_math_and_quotes

OCRPurpose = Literal["problems", "submissions", "reference", "test_cases"]


@dataclass
class OCRImage:
    data: bytes
    media_type: str
    label: str | None = None


@dataclass
class OCRResult:
    text: str
    provider: str
    model: str | None = None
    duration_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    warnings: list[str] = field(default_factory=list)


class OCRIngestSkill(Protocol):
    async def recognize_images(
        self,
        images: list[OCRImage],
        purpose: OCRPurpose,
    ) -> OCRResult:
        ...


class DocumentOCRIngestSkill(Protocol):
    """Whole-document OCR contract for providers that preserve page layout."""

    async def recognize_document(
        self,
        file_data: bytes,
        file_name: str,
        purpose: OCRPurpose,
    ) -> OCRResult:
        ...


_PROMPTS: dict[OCRPurpose, str] = {
    "problems": """你是一个数理题目 OCR 转写器。请把图片中的题目内容转写为纯文本 Markdown。

要求：
1. 保留题号、题干、选项、已给条件、评分标准、附图说明。
2. 数学公式使用 LaTeX，并用 Markdown 数学定界符包裹：行内公式使用 `$...$`，独立公式使用 `$$...$$`；不要输出裸露的 `\\int`、`\\mu`、`\\times` 等命令。
3. 不要解题，不要补充图片中没有的信息。
4. 无法辨认的内容标记为 [unclear]。
5. 如果有多页，按页面顺序输出。""",
    "submissions": """你是一个手写数理作答 OCR 转写器。请把图片中的学生作答转写为纯文本 Markdown。

要求：
1. 保留学生姓名、学号、班级等身份信息。
2. 保留题号和小问编号，根据版面区分题目与作答，不转写题干、题目要求和分值。保留学生的选择、填空和全部作答步骤，包括学生在解答中重写的公式。
3. 数学公式使用 LaTeX，并用 Markdown 数学定界符包裹：行内公式使用 `$...$`，独立公式使用 `$$...$$`；不要输出裸露的 `\\int`、`\\mu`、`\\times` 等命令。
4. 不要批改，不要推断学生未写出的步骤。
5. 看不清的字、公式或数字标记为 [unclear]。
6. 尽量保留划改、箭头、补充说明等作答痕迹。
7. 根据视觉布局还原完整数学结构：必须区分上标、下标、分数、根号、积分号及其上下限、矩阵转置和范数；例如不要把 `x²` 转成 `x2`，不要把 `√(2as)` 拆成多行。
8. 视觉换行不等于语义换行。同一公式或同一句话请合并为一个连续 Markdown 段落；只有真正的步骤、段落或代码行才换行。
9. 编程作答使用带语言标识的 Markdown 代码块，恢复源码缩进与真实换行；不要输出可见的 `\\n` 字符。""",
    "reference": """你是一个数理参考答案 OCR 转写器。请把图片中的参考答案或解题过程转写为纯文本 Markdown。

要求：
1. 只转写图片中真实存在的参考答案、公式、推导和说明。
2. 数学公式使用 LaTeX，并用 Markdown 数学定界符包裹：行内公式使用 `$...$`，独立公式使用 `$$...$$`；不要输出裸露的 `\\int`、`\\mu`、`\\times` 等命令。
3. 不要生成新答案，不要补充图片中没有的信息。
4. 无法辨认的内容标记为 [unclear]。
5. 如果有多页，按页面顺序输出。""",
    "test_cases": """你是一个编程题测试点 OCR 转写器。请把图片中的测试点说明转写为纯文本 Markdown。

要求：
1. 保留输入、期望输出、样例编号、表格内容和备注。
2. 不要推断或生成图片中没有的测试点。
3. 代码、stdin/stdout 和 JSON 片段请放入 Markdown 代码块。
4. 无法辨认的内容标记为 [unclear]。
5. 如果有多页，按页面顺序输出。""",
}


def build_ocr_prompt(images: list[OCRImage], purpose: OCRPurpose) -> str:
    labels = [
        f"{idx + 1}. {image.label or f'image-{idx + 1}'}"
        for idx, image in enumerate(images)
    ]
    label_block = "\n".join(labels)
    return (
        _PROMPTS[purpose]
        + "\n\n输入图片顺序如下，请按这个顺序转写：\n"
        + label_block
        + "\n\n输出要求：只输出转写后的 Markdown 文本，不要解释你的 OCR 过程。"
    )


class LLMVisionOCRSkill:
    name = "LLMVisionOCRSkill"

    def __init__(self, provider: BaseProvider):
        if not can_attempt_images(provider):
            raise ValueError(f"{provider.provider_id} does not support vision OCR.")
        self.provider = provider

    async def recognize_images(
        self,
        images: list[OCRImage],
        purpose: OCRPurpose,
    ) -> OCRResult:
        if not images:
            return OCRResult(text="", provider=self.provider.provider_id)
        prompt = build_ocr_prompt(images, purpose)
        vision_images = [
            VisionImage(data=image.data, media_type=image.media_type, filename=image.label)
            for image in images
        ]
        response = await ainvoke_vision_with_rate_retry(self.provider, prompt, vision_images)
        return OCRResult(
            text=format_math_and_quotes((response.content or "").strip()),
            provider=response.provider,
            model=response.model,
            duration_ms=response.duration_ms,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            warnings=[],
        )


class BaiduUnlimitedOCRSkill:
    """OCR skill backed by an explicitly injected owner BYOK client.

    This class is intentionally not registered in ``ExpertRegistry`` and is
    not a default OCR selector.  A request-scoped factory must first resolve
    and decrypt the authenticated owner's OCR credentials, then inject the
    resulting client here.
    """

    name = "BaiduUnlimitedOCRSkill"

    _IMAGE_SUFFIX_BY_MEDIA_TYPE = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/bmp": ".bmp",
        "image/tiff": ".tiff",
    }

    def __init__(self, client: BaiduUnlimitedOCRClient):
        self.client = client

    async def recognize_document(
        self,
        file_data: bytes,
        file_name: str,
        purpose: OCRPurpose = "submissions",
    ) -> OCRResult:
        # Baidu's document parser has no prompt field; ``purpose`` remains in
        # the skill contract so agents can swap OCR implementations without
        # coupling themselves to provider-specific signatures.
        del purpose
        response = await self.client.recognize_document(file_data, file_name)
        return OCRResult(
            text=response.markdown.strip(),
            provider=BAIDU_UNLIMITED_OCR_PROVIDER_ID,
            # The official contract names a service, not a selectable model
            # identifier.  Do not manufacture one for product messaging.
            model=None,
            duration_ms=response.duration_ms,
            warnings=[],
        )

    async def recognize_images(
        self,
        images: list[OCRImage],
        purpose: OCRPurpose,
    ) -> OCRResult:
        if not images:
            return OCRResult(text="", provider=BAIDU_UNLIMITED_OCR_PROVIDER_ID)
        if len(images) != 1:
            # Do not silently fan out into multiple asynchronous/billable OCR
            # tasks.  Callers with a multi-page document should use the whole-
            # document method with the original bytes.
            raise BaiduUnlimitedOCRError("ocr_multiple_images_unsupported")
        image = images[0]
        media_type = (image.media_type or "").split(";", 1)[0].strip().lower()
        suffix = self._IMAGE_SUFFIX_BY_MEDIA_TYPE.get(media_type)
        if suffix is None:
            raise BaiduUnlimitedOCRError("ocr_unsupported_file")
        # Never forward ``image.label``: upload labels often contain a student
        # name or assignment identifier.  The tool also re-sanitizes this name
        # before it crosses the provider boundary.
        return await self.recognize_document(
            image.data,
            f"image{suffix}",
            purpose,
        )


class MathpixOCRSkill:
    """Placeholder for a future paid/high-precision OCR path."""

    name = "MathpixOCRSkill"

    @property
    def available(self) -> bool:
        return bool(settings.mathpix_app_id and settings.mathpix_app_key)

    async def recognize_images(
        self,
        images: list[OCRImage],
        purpose: OCRPurpose,
    ) -> OCRResult:
        raise NotImplementedError("Mathpix OCR is not implemented yet.")
