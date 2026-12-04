"""Single source of truth for supported model-provider network metadata."""
from __future__ import annotations

from dataclasses import asdict, dataclass


WIRE_PROTOCOLS = (
    "openai_chat_completions",
    "anthropic_messages",
    "gemini_generate_content",
)


@dataclass(frozen=True)
class ProviderCatalogEntry:
    provider_type: str
    display_name: str
    default_base_url: str
    wire_protocol: str
    custom_base_url_supported: bool
    docs_url: str
    console_url: str
    usage_url: str
    default_model: str

    def public_dict(self) -> dict[str, str | bool]:
        return asdict(self)


PROVIDER_CATALOG: tuple[ProviderCatalogEntry, ...] = (
    ProviderCatalogEntry(
        "gemini",
        "Google Gemini",
        "https://generativelanguage.googleapis.com",
        "gemini_generate_content",
        True,
        "https://ai.google.dev/gemini-api/docs",
        "https://aistudio.google.com/app/apikey",
        "https://aistudio.google.com/usage",
        "gemini-3.5-flash-lite",
    ),
    ProviderCatalogEntry(
        "openai",
        "OpenAI",
        "https://api.openai.com/v1",
        "openai_chat_completions",
        True,
        "https://developers.openai.com/api/docs",
        "https://platform.openai.com/api-keys",
        "https://platform.openai.com/usage",
        "gpt-6-luna",
    ),
    ProviderCatalogEntry(
        "anthropic",
        "Anthropic Claude",
        "https://api.anthropic.com",
        "anthropic_messages",
        True,
        "https://platform.claude.com/docs/en/intro",
        "https://platform.claude.com/settings/keys",
        "https://platform.claude.com/usage",
        "claude-sonnet-5-5",
    ),
    ProviderCatalogEntry(
        "xai",
        "xAI Grok",
        "https://api.x.ai/v1",
        "openai_chat_completions",
        True,
        "https://docs.grok.com/developers/quickstart",
        "https://console.x.ai/team/default/api-keys",
        "https://console.x.ai/team/default/usage",
        "grok-4.7",
    ),
    ProviderCatalogEntry(
        "deepseek",
        "DeepSeek",
        "https://api.deepseek.com/v1",
        "openai_chat_completions",
        True,
        "https://api-docs.deepseek.com/",
        "https://platform.deepseek.com/api_keys",
        "https://platform.deepseek.com/usage",
        "deepseek-flash",
    ),
    ProviderCatalogEntry(
        "zhipu",
        "Zhipu AI",
        "https://open.bigmodel.cn/api/paas/v4",
        "openai_chat_completions",
        True,
        "https://docs.bigmodel.cn/",
        "https://bigmodel.cn/usercenter/proj-mgmt/apikeys",
        "https://open.bigmodel.cn/console/overview",
        "glm-5.3-flash",
    ),
    ProviderCatalogEntry(
        "moonshot",
        "Moonshot (Kimi)",
        "https://api.moonshot.cn/v1",
        "openai_chat_completions",
        True,
        "https://platform.kimi.com/docs/get-api-key",
        "https://platform.kimi.com/console/api-keys",
        "https://platform.kimi.com/console/account",
        "kimi-k3",
    ),
    ProviderCatalogEntry(
        "qwen",
        "Qwen (通义千问)",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "openai_chat_completions",
        True,
        "https://help.aliyun.com/zh/model-studio/",
        "https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key",
        "https://bailian.console.aliyun.com/",
        "qwen3.8-flash",
    ),
    ProviderCatalogEntry(
        "tencent",
        "Tencent (TokenHub)",
        "https://tokenhub.tencentmaas.com/v1",
        "openai_chat_completions",
        True,
        "https://cloud.tencent.com/document/product/1823/130058",
        "https://console.cloud.tencent.com/tokenhub/apikey",
        "https://console.cloud.tencent.com/tokenhub/",
        "hy3",
    ),
    ProviderCatalogEntry(
        "doubao",
        "Doubao (火山方舟)",
        "https://ark.cn-beijing.volces.com/api/v3",
        "openai_chat_completions",
        True,
        "https://console.volcengine.com/ark/region:cn-beijing/docs/model-list",
        "https://ark.volcengine.com/region:cn-beijing/apikey",
        "https://ark.volcengine.com/",
        "doubao-seed-2-1-lite-260915",
    ),
    ProviderCatalogEntry(
        "minimax",
        "MiniMax",
        "https://api.minimax.cn/v1",
        "openai_chat_completions",
        True,
        "https://platform.minimax.cn/docs/guides/quickstart-preparation",
        "https://platform.minimax.cn/console/access?tab=api-keys",
        "https://platform.minimax.cn/console/recharge-records",
        "MiniMax-M3",
    ),
)

PROVIDER_CATALOG_BY_TYPE = {
    entry.provider_type: entry for entry in PROVIDER_CATALOG
}


def catalog_entry(provider_type: str) -> ProviderCatalogEntry:
    try:
        return PROVIDER_CATALOG_BY_TYPE[provider_type]
    except KeyError as exc:
        raise ValueError("provider_type_not_supported") from exc


def effective_wire_protocol(
    provider_type: str,
    wire_protocol: str | None,
) -> str:
    entry = catalog_entry(provider_type)
    protocol = wire_protocol or entry.wire_protocol
    if protocol not in WIRE_PROTOCOLS:
        raise ValueError("provider_wire_protocol_not_supported")
    return protocol
