"""Documented effort choices for SmarTAI's official API endpoints.

Match exact API model IDs. A deployment alias or another vendor's deployment
of the same model can implement a different set of parameters.
"""
from backend.llm.endpoint_policy import is_user_defined_provider_endpoint


_LOW_MEDIUM_HIGH = ("low", "medium", "high")
_LOW_HIGH_MAX = ("low", "high", "max")
_OFF_THROUGH_XHIGH = ("none", *_LOW_MEDIUM_HIGH, "xhigh")
_LOW_THROUGH_MAX = (*_LOW_MEDIUM_HIGH, "xhigh", "max")
_MINIMAL_THROUGH_HIGH = ("minimal", *_LOW_MEDIUM_HIGH)
_OFF_LOW_HIGH_MAX = ("none", *_LOW_HIGH_MAX)
_HY_MODELS = ("hy3", "hy4", "hy4-flash", "hy4-preview")
_ANTHROPIC_ADAPTIVE_OPT_IN = ("claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6")

# Use the same exact IDs for the published capabilities and the Responses payload.
OPENAI_RESPONSES_EFFORTS = {
    **dict.fromkeys(("gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
                     "gpt-6-sol", "gpt-6-luna", "gpt-6.1-terra"), ("none", *_LOW_THROUGH_MAX)),
    **dict.fromkeys(("gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol"), _LOW_THROUGH_MAX),
}

_QWEN38_MODELS = ("qwen3.8-max", "qwen3.8-max-0902", "qwen3.8-flash", "qwen3.8-2.4t-a95b",
                  "qwen3.8-27b", "qwen3.8-omni-flash")

# Google documents these equivalent token budgets for reasoning_effort.
# https://aistudio.google.com/docs/openai#thinking
_GEMINI_BUDGETS = {"none": 0, "low": 1024, "medium": 8192, "high": 24576}

OFFICIAL_MODEL_EFFORTS = {
    # https://developers.openai.com/api/docs/models
    "openai": {
        **dict.fromkeys(("o3", "o3-2025-04-16"), _LOW_MEDIUM_HIGH),
        **dict.fromkeys(("gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-5-2025-08-07",
                         "gpt-5-mini-2025-08-07", "gpt-5-nano-2025-08-07"), _MINIMAL_THROUGH_HIGH),
        **dict.fromkeys(("gpt-5.1", "gpt-5.1-2025-11-13"), ("none", *_LOW_MEDIUM_HIGH)),
        **dict.fromkeys(("gpt-5.2", "gpt-5.2-2025-12-11", "gpt-5.4", "gpt-5.4-2026-03-05",
                         "gpt-5.4-mini", "gpt-5.4-mini-2026-03-17", "gpt-5.4-nano",
                         "gpt-5.4-nano-2026-03-17", "gpt-5.5", "gpt-5.5-2026-04-23"), _OFF_THROUGH_XHIGH),
        **OPENAI_RESPONSES_EFFORTS,
    },
    # https://aistudio.google.com/docs/deprecations and /docs/thinking?generate-content=true
    # On 2026-12-01 the 2.5 Pro and Flash IDs route to 3.8 Flash and 3.5 Flash-Lite.
    "gemini": {
        "gemini-2.5-pro": _LOW_MEDIUM_HIGH,
        "gemini-2.5-flash": _MINIMAL_THROUGH_HIGH,
        "gemini-2.5-flash-lite": ("none", *_LOW_MEDIUM_HIGH),
        "gemini-3.1-flash-lite-image": ("minimal", "high"),
        **dict.fromkeys(("gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-3.5-flash-lite",
                         "gemini-3.5-flash", "gemini-3.6-flash", "gemini-robotics-er-2-preview"), _MINIMAL_THROUGH_HIGH),
        **dict.fromkeys(("gemini-3.1-pro-preview", "gemini-3.7-flash", "gemini-3.8-flash", "gemini-4-argon",
                         "gemini-4-carbon"), _LOW_MEDIUM_HIGH),
        **dict.fromkeys(("gemini-4-neon", "gemini-4-hydrogen"), (*_LOW_MEDIUM_HIGH, "xhigh")),
    },
    # https://docs.grok.com/developers/model-capabilities/text/reasoning
    "xai": {
        **dict.fromkeys(
            ("grok-4.7", "grok-4.7-latest", "grok-4.6", "grok-4.6-latest", "grok-build-latest"),
            (*_LOW_MEDIUM_HIGH, "xhigh"),
        ),
        **dict.fromkeys(("grok-4.5", "grok-4.5-latest"), _LOW_MEDIUM_HIGH),
        **dict.fromkeys(("grok-4.3", "grok-4.3-latest"), ("none", "low", "medium")),
    },
    # https://api-docs.deepseek.com/api/list-models/ and /api/create-chat-completion/
    "deepseek": dict.fromkeys(("deepseek-flash", "deepseek-v4-pro"), _OFF_LOW_HIGH_MAX),
    # https://platform.claude.com/docs/en/build-with-claude/effort
    # When present, the Models API's explicit capabilities take precedence.
    "anthropic": {
        **dict.fromkeys(("claude-fable-5-2", "claude-mythos-5-2", "claude-fable-5-1", "claude-mythos-5-1",
                         "claude-fable-5", "claude-mythos-5", "claude-opus-5-5", "claude-sonnet-5-5",
                         "claude-haiku-5-5", "claude-opus-5", "claude-opus-4-8", "claude-opus-4-7",
                         "claude-sonnet-5"), _LOW_THROUGH_MAX),
        **dict.fromkeys(("claude-opus-4-6", "claude-sonnet-4-6"), (*_LOW_MEDIUM_HIGH, "max")),
        **dict.fromkeys(("claude-opus-4-5", "claude-opus-4-5-20251101"), _LOW_MEDIUM_HIGH),
    },
    # https://docs.z.ai/api-reference/llm/chat-completion (GLM-5.2 and GLM-5.3 series)
    "zhipu": {
        "glm-5.2": ("none", "high", "max"),
        **dict.fromkeys(("glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.3-flashx"), _LOW_HIGH_MAX),
    },
    # https://platform.kimi.com/docs/guide/use-reasoning-effort
    "moonshot": dict.fromkeys(("kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"), _LOW_HIGH_MAX),
    # https://help.aliyun.com/en/model-studio/qwen-api-via-openai-chat-completions
    "qwen": {
        "qwen4-max": ("none", "low", "high", "xhigh"),
        **dict.fromkeys(_QWEN38_MODELS, ("none", "low", "medium", "xhigh")),
        "kimi-k3.1-pro": ("none", *_LOW_MEDIUM_HIGH, "max"),
        "MiniMax/MiniMax-M3": ("none",),
        "MiniMax/MiniMax-M3.1-Flash": _LOW_THROUGH_MAX,
        **dict.fromkeys(("glm-5.2", "glm-5.1", "glm-5", "deepseek-v4-pro"), ("none", "high", "max")),
        **dict.fromkeys(("kimi/kimi-k3", "kimi/kimi-k3.1-pro", "kimi/kimi-k3.1-pro-highspeed"), ("max",)),
        **dict.fromkeys(("glm-5.3", "ZHIPU/GLM-5.3", "ZHIPU/GLM-5.3-Flash", "ZHIPU/GLM-5.3-FlashX"), _LOW_HIGH_MAX),
        **dict.fromkeys(("kimi-k3", "deepseek-v4-flash-0731", "deepseek-v4-pro-0813",
                         "deepseek-v4.1-flash"), _OFF_LOW_HIGH_MAX),
    },
    # https://cloud.tencent.com/document/product/1823/131208
    "tencent": {
        **dict.fromkeys(_HY_MODELS, ("none", "high")),
        "hy3": ("none", "low", "high"),
        "deepseek-v4-pro": _OFF_LOW_HIGH_MAX,
        "glm-5.2": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        **dict.fromkeys(("glm-5.3", "glm-5.3-flash", "glm-5.3-flashx", "kimi-k3"), _LOW_HIGH_MAX),
    },
    # https://ark.volcengine.com/region:cn-beijing/docs/deep-thinking.md
    "doubao": {
        **dict.fromkeys(("doubao-seed-evolving", "doubao-seed-2-1-pro-260915", "doubao-seed-2-1-lite-260915",
                         "doubao-seed-2-1-pro-260628", "doubao-seed-2-1-turbo-260628", "doubao-seed-2-0-lite-260428",
                         "doubao-seed-2-0-mini-260428", "doubao-seed-2-0-pro-260215",
                         "doubao-seed-character-260628"), ("none", *_LOW_MEDIUM_HIGH)),
        "glm-5-2-260617": ("none", "high", "max"),
        **dict.fromkeys(("glm-5-4-261123", "glm-5-3-flash-260828", "kimi-k3-1-pro-261024"), _LOW_HIGH_MAX),
        **dict.fromkeys(("deepseek-v4-1-flash-261017", "deepseek-v4-1-flash-260910",
                         "deepseek-v4-1-flash-economy-261017", "deepseek-v4-pro-ga-260813",
                         "deepseek-v4-flash-ga-260731"), _OFF_LOW_HIGH_MAX),
    },
    # https://platform.minimax.cn/docs/api-reference/text-openai-api
    "minimax": {"MiniMax-M3.1-Flash": _LOW_THROUGH_MAX, "MiniMax-M3": ("none",)},
}


def manual_model_efforts(provider_type: str, base_url: str | None, protocol: str) -> dict[str, tuple[str, ...]]:
    if is_user_defined_provider_endpoint(provider_type, base_url, protocol):
        return {}
    return OFFICIAL_MODEL_EFFORTS.get(provider_type, {})


def gemini_thinking_config(model: str, effort: str) -> dict:
    if model == "gemini-2.5-flash-lite":
        return {"thinking_budget": _GEMINI_BUDGETS[effort]}
    return {"thinking_level": effort.upper()}


def anthropic_reasoning_fields(model: str, effort: str) -> dict:
    fields = {"output_config": {"effort": effort}}
    if model in _ANTHROPIC_ADAPTIVE_OPT_IN:
        fields["thinking"] = {"type": "adaptive"}
    return fields


def compatible_reasoning_fields(provider_type: str, model: str, effort: str | None) -> dict:
    if effort is None:
        return {}
    if provider_type == "deepseek" and effort != "none":
        return {"thinking": {"type": "enabled"}, "reasoning_effort": effort}
    if effort == "none":
        if provider_type == "tencent" and model in _HY_MODELS:
            return {"reasoning_effort": "no_think"}
        if provider_type in {"deepseek", "doubao"} or (provider_type, model) in {
            ("tencent", "deepseek-v4-pro"), ("tencent", "glm-5.2"),
            ("minimax", "MiniMax-M3"), ("qwen", "MiniMax/MiniMax-M3"),
        }:
            return {"thinking": {"type": "disabled"}}
        if provider_type == "qwen" and model in {
            "qwen4-max", *_QWEN38_MODELS, "kimi-k3", "kimi-k3.1-pro", "glm-5.2", "glm-5.1", "glm-5", "deepseek-v4-pro",
            "deepseek-v4-pro-0813", "deepseek-v4-flash-0731", "deepseek-v4.1-flash",
        }:
            return {"enable_thinking": False}
    return {"reasoning_effort": effort}
