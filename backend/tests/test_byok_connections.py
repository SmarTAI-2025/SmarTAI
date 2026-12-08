import json

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.api import experts
from backend.auth import create_token
from backend.config import settings
from backend.db.models import ByokConnectionRecord, ProviderConfigRecord, UserRecord
from backend.db.provider_repository import get_provider_config, load_adaptive_states
from backend.db.session import session_scope
from backend.llm.concurrency import quota_key
from backend.llm.model_discovery import ModelCatalog, discover_models
from backend.llm.providers import endpoint_key
from backend.main import app
from backend.services.grading_input_security import provider_configuration_fingerprint


def _teacher(owner):
    with session_scope() as session:
        session.add(UserRecord(
            id=owner, username=owner, email=f"{owner}@test.local", role="teacher",
            password_hash="hash", is_active=True,
        ))
    return {"Authorization": f"Bearer {create_token(owner, 'teacher')}"}


def test_catalog_connects_once_and_materializes_owner_scoped_model_and_effort(monkeypatch):
    client = TestClient(app)
    owner = "byok-owner"
    headers = _teacher(owner)
    other = _teacher("other-byok-owner")
    models = [{"id": "gpt-5.4", "reasoning_efforts": ["none", "low", "medium", "high", "xhigh"]},
              {"id": "gpt-4.1", "reasoning_efforts": []}]
    discover_calls = []

    def discovery(*args):
        discover_calls.append(args)
        return ModelCatalog(models, "ready")

    monkeypatch.setattr(experts, "discover_models", discovery)
    created = client.post("/experts/connections", headers=headers, json={
        "provider_type": "openai", "api_key": "synthetic-connection-key", "rpm": 6,
    })
    assert created.status_code == 201, created.json()
    assert "synthetic-connection-key" not in created.text
    assert created.json()["models"] == models
    connection_id = created.json()["id"]
    endpoint = f"/experts/connections/{connection_id}/model"

    assert client.get("/experts/connections", headers=other).json() == []
    assert client.post(endpoint, headers=other, json={"model": "gpt-5.4"}).status_code == 404
    assert client.post(endpoint, headers=headers, json={
        "model": "gpt-4.1", "reasoning_effort": "high",
    }).json()["detail"]["code"] == "byok_effort_unsupported"
    assert client.post(endpoint, headers=headers, json={
        "model": "not-listed",
    }).json()["detail"]["code"] == "byok_model_not_listed"

    def choose(model, effort=None):
        result = client.post(endpoint, headers=headers, json={"model": model, "reasoning_effort": effort})
        assert result.status_code == 200, result.json()
        return result.json()["provider_id"]

    explicit = choose("gpt-5.4", "high")
    default = choose("gpt-5.4")
    second = choose("gpt-4.1")
    assert len({explicit, default, second}) == 3
    assert choose("gpt-5.4", "high") == explicit
    assert len(discover_calls) == 1
    with session_scope() as session:
        stored_connection = session.get(ByokConnectionRecord, connection_id)
        assert "synthetic-connection-key" not in stored_connection.encrypted_api_key
        assert session.get(ProviderConfigRecord, explicit).encrypted_api_key is None

    loaded = [get_provider_config(owner, provider_id, master_key=settings.provider_encryption_key)
              for provider_id in (explicit, default, second)]
    assert [item.config.reasoning_effort for item in loaded] == ["high", None, None]
    assert {item.config.api_key for item in loaded} == {"synthetic-connection-key"}
    quota_groups = [quota_key(item.config, endpoint_key(item.config)) for item in loaded]
    assert quota_groups[0] == quota_groups[1] != quota_groups[2]
    assert loaded[0].model_limit_id == loaded[1].model_limit_id != loaded[2].model_limit_id
    source = load_adaptive_states({"group": (owner, f"model:{loaded[0].model_limit_id}")})["group"]
    assert source["enabled"] and source["revision"] == loaded[0].model_limit_updated_at
    for rpm, concurrency in ((18, 3), (0, 2), (17, 0), (0, 0)):
        response = client.post(endpoint, headers=headers, json={
            "model": "gpt-5.4", "reasoning_effort": "high", "save_preset": True,
            "name": "Algebra", "rpm": rpm, "concurrency_limit": concurrency,
        })
        assert response.status_code == 200 and response.json()["provider_id"] == explicit
        for route, expected in ((explicit, (rpm, concurrency)), (default, (rpm, concurrency)), (second, (0, 0))):
            config = get_provider_config(owner, route, master_key=settings.provider_encryption_key).config
            assert (config.rpm, config.concurrency_limit) == expected
    fingerprint = provider_configuration_fingerprint(owner_id=owner, selected_provider_ids=[explicit])
    assert fingerprint != provider_configuration_fingerprint(owner_id=owner, selected_provider_ids=[default])

    rotated = client.put(f"/experts/connections/{connection_id}", headers=headers,
                         json={"api_key": "replacement-key", "rpm": 6})
    assert rotated.status_code == 200
    assert fingerprint != provider_configuration_fingerprint(owner_id=owner, selected_provider_ids=[explicit])
    assert "replacement-key" not in rotated.text


def test_xai_refresh_updates_supported_model_routes(monkeypatch):
    client = TestClient(app)
    headers = _teacher("grok-owner")
    other = _teacher("grok-other")
    answers = iter((
        ModelCatalog([{"id": "grok-4.3", "reasoning_efforts": ["none", "high"]}], "ready"),
        ModelCatalog([{"id": "grok-4.7", "reasoning_efforts": ["low", "xhigh"]}], "ready"),
    ))

    def discovery(provider_type, base_url, protocol, api_key):
        assert (provider_type, base_url, protocol, api_key) == (
            "xai", "https://api.x.ai/v1", "openai_chat_completions", "grok-fixture-key",
        )
        return next(answers)

    monkeypatch.setattr(experts, "discover_models", discovery)
    created = client.post("/experts/connections", headers=headers, json={
        "provider_type": "xai", "base_url": "https://api.x.ai/v1", "api_key": "grok-fixture-key",
    })
    assert created.status_code == 201
    assert created.json()["models"] == [{"id": "grok-4.3", "reasoning_efforts": ["none"]}]
    path = f"/experts/connections/{created.json()['id']}"
    assert client.post(f"{path}/refresh", headers=other).status_code == 404
    refreshed = client.post(f"{path}/refresh", headers=headers)
    assert refreshed.status_code == 200
    assert refreshed.json()["models"] == [{"id": "grok-4.7", "reasoning_efforts": ["low", "xhigh"]}]
    assert "grok-fixture-key" not in refreshed.text
    assert client.post(f"{path}/model", headers=headers, json={
        "model": "grok-4.7", "reasoning_effort": "medium",
    }).json()["detail"]["code"] == "byok_effort_unsupported"
    assert client.post(f"{path}/model", headers=headers, json={
        "model": "grok-4.3",
    }).json()["detail"]["code"] == "byok_model_not_listed"
    chosen = client.post(f"{path}/model", headers=headers, json={
        "model": "grok-4.7", "reasoning_effort": "xhigh",
    })
    assert chosen.status_code == 200
    routes = client.get("/experts/stage-options", headers=headers).json()
    route = next(item for item in routes if item["provider_id"] == chosen.json()["provider_id"])
    assert (route["provider_type"], route["model"], route["reasoning_effort"]) == ("xai", "grok-4.7", "xhigh")


def test_missing_catalog_preserves_manual_model_ids_without_synthetic_efforts(monkeypatch):
    client = TestClient(app)
    headers = _teacher("byok-fallback")
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog([], "unavailable"))
    saved = client.post("/experts/connections", headers=headers,
                        json={"provider_type": "openai", "api_key": "synthetic-fallback-key"})
    assert saved.json()["catalog_status"] == "unavailable"
    assert saved.json()["manual_model_efforts"]["gpt-5.5"] == ["none", "low", "medium", "high", "xhigh"]
    path = f"/experts/connections/{saved.json()['id']}/model"
    assert client.post(path, headers=headers, json={"model": "gpt-5.5", "reasoning_effort": "xhigh"}).status_code == 200
    assert client.post(path, headers=headers, json={
        "model": "org/provider-alias-high", "reasoning_effort": "high",
    }).json()["detail"]["code"] == "byok_effort_unsupported"
    route = client.post(path, headers=headers, json={"model": "org/provider-alias-high"})
    provider_id = route.json()["provider_id"]
    available = client.get("/experts/stage-options", headers=headers).json()
    selected = next(entry for entry in available if entry["provider_id"] == provider_id)
    assert selected["model"] == "org/provider-alias-high"
    assert selected["reasoning_effort"] is None
    assert client.delete(f"/experts/connections/{saved.json()['id']}", headers=headers).status_code == 200
    assert get_provider_config("byok-fallback", provider_id, master_key=settings.provider_encryption_key) is None


@pytest.mark.parametrize(("vendor", "blocked", "available"), [
    ("xai", "grok-4.20-multi-agent", "grok-4.7"),
    ("openai", "gpt-4o-mini-realtime-preview-2024-12-17", "gpt-4o-mini"),
    ("gemini", "models/gemini-embedding-001", "gemini-3.5-flash-lite"),
    ("anthropic", "claude-sonnet-4-20250514", "claude-sonnet-5-5"),
    ("deepseek", "deepseek-reasoner", "deepseek-v4-flash"),
    ("zhipu", "embedding-3", "glm-5.3-flash"),
    ("moonshot", "moonshot-v1-32k", "kimi-k3"),
    ("qwen", "qwen3.7-text-rerank", "qwen3.8-flash"),
    ("tencent", "kinfra-text-embedding-0.6b", "hy3"),
    ("doubao", "doubao-seedance-2-0-mini", "ep-20261203-fixture"),
    ("minimax", "image-01", "MiniMax-M3"),
])
def test_official_manual_fallback_rejects_known_incompatible_and_malformed_model_ids(
    monkeypatch, vendor, blocked, available,
):
    client = TestClient(app)
    headers = _teacher(f"manual-guard-{vendor}")
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog([], "timeout"))
    saved = client.post("/experts/connections", headers=headers, json={
        "provider_type": vendor, "api_key": "fixture-key",
    })
    assert saved.status_code == 201
    path = f"/experts/connections/{saved.json()['id']}/model"
    for model, expected in (
        (blocked, "byok_model_endpoint_unsupported"),
        ("bad?id", "byok_model_invalid"),
    ):
        for preset in (True, False):
            result = client.post(path, headers=headers, json={"model": model, "save_preset": preset})
            assert result.status_code == 422
            assert result.json()["detail"]["code"] == expected
    assert client.get("/experts/stage-options", headers=headers).json() == []
    assert client.post(path, headers=headers, json={"model": available}).status_code == 200


def test_grok_multi_agent_and_aliases_are_excluded_only_on_official_chat(monkeypatch):
    from backend.llm.model_discovery import _catalog_page
    from backend.llm.providers import ProviderRequestError, SafeRelayProvider, build_provider
    from backend.models import ProviderConfig

    protocol = "openai_chat_completions"
    official_model = "grok-4.20-multi-agent-0309"
    alias = "agent-for-this-team"
    page = _catalog_page({"models": [
        {"id": "grok-4.7", "aliases": [alias]},
        {"id": official_model, "aliases": [alias, "grok-4.20-multi-agent-beta-latest"]},
    ], "has_more": True}, "xai", protocol, official=True, openrouter=False)
    assert page.status == "partial"
    assert [item["id"] for item in page.models] == ["grok-4.7"]
    assert set(page.excluded_ids) == {official_model, alias, "grok-4.20-multi-agent-beta-latest"}
    client = TestClient(app)
    headers = _teacher("grok-advertised-alias")
    monkeypatch.setattr(experts, "discover_models", lambda *_: page)
    connection = client.post("/experts/connections", headers=headers, json={
        "provider_type": "xai", "api_key": "fixture-key",
    }).json()
    assert client.post(f"/experts/connections/{connection['id']}/model", headers=headers, json={
        "model": alias,
    }).json()["detail"]["code"] == "byok_model_not_listed"

    config = ProviderConfig(provider_type="xai", api_key="fixture-key", model=official_model)
    for blocked in (official_model, "grok-4.20-multi-agent", "grok-4.20-multi-agent-latest",
                    "grok-4.20-multi-agent-beta-0309", "grok-4.20-multi-agent-beta-latest",
                    "grok-4.20-multi-agent-experimental-beta-0304", "grok-4.20-multi-agent-experimental-beta-latest"):
        with pytest.raises(ProviderRequestError, match="byok_model_endpoint_unsupported"):
            build_provider(config.model_copy(update={"model": blocked}))
    monkeypatch.setattr(settings, "runtime_environment", "development")
    relay = build_provider(config.model_copy(update={"base_url": "https://relay.example.com/v1"}))
    assert isinstance(relay, SafeRelayProvider)
    assert relay.model == official_model
    relayed = _catalog_page({"data": [{"id": official_model}, {"id": "grok/any:relay@revision"}]},
                            "xai", protocol, official=False, openrouter=False)
    assert [item["id"] for item in relayed.models] == [official_model, "grok/any:relay@revision"]


@pytest.mark.parametrize(("provider_type", "base_url", "protocol", "payload", "path", "key_header", "expected"), [
    ("openai", None, "openai_chat_completions", {"data": [{"id": "gpt-5.4"}, {"id": "text-embedding-3-small"}]},
     "/v1/models", "authorization", {"gpt-5.4": ["none", "low", "medium", "high", "xhigh"]}),
    ("xai", None, "openai_chat_completions", {"models": [
        {"id": "grok-4.7", "capabilities": {"reasoning_effort": ["xhigh", "low", "unknown", "low"]},
         "aliases": ["grok-4.7-latest", "grok-test", "not an id"]},
        {"id": "grok-test", "capabilities": {"reasoning_effort": []}},
        {"id": "grok-4.3"},
        {"id": "grok-4.5", "capabilities": {"reasoning_effort": ["low", "xhigh"]}, "aliases": ["grok-4.5-latest"]},
        {"id": "grok-imagine-image-2.0"},
        {"id": "audio-output", "output_modalities": ["audio"], "aliases": ["audio-alias"]},
    ]}, "/v1/language-models", "authorization", {
        "grok-4.7": ["low", "xhigh"], "grok-4.7-latest": ["low", "xhigh"], "grok-test": [],
        "grok-4.3": ["none", "low", "medium"],
        "grok-4.5": ["low"], "grok-4.5-latest": ["low"],
    }),
    ("xai", "https://relay.example.com/v1", "openai_chat_completions", {"data": [
        {"id": "custom/grok-4.7", "capabilities": {"reasoning_effort": ["xhigh"]}},
    ]}, "/v1/models", "authorization", {"custom/grok-4.7": []}),
    ("xai", "https://openrouter.ai/api/v1", "openai_chat_completions", {"data": [
        {"id": "x-ai/grok-4.7", "reasoning": {"supported_efforts": ["low", "high", "xhigh"], "mandatory": True}},
    ]}, "/api/v1/models", "authorization", {"x-ai/grok-4.7": ["low", "high", "xhigh"]}),
    ("deepseek", None, "openai_chat_completions", {"data": [
        {"id": "deepseek-flash", "effort": {"supported_levels": ["high", "new", "high"]}},
        {"id": "deepseek-v4-pro", "effort": {"supported_levels": []}},
        {"id": "new-id", "effort": {"supported_levels": ["low", "max"]}},
        {"id": "bad", "effort": {"supported_levels": "high"}},
    ]}, "/v1/models", "authorization", {"deepseek-flash": ["none", "high"], "deepseek-v4-pro": ["none"],
                                         "new-id": ["low", "max"], "bad": []}),
    ("deepseek", "https://relay.example.com/v1", "openai_chat_completions", {"data": [
        {"id": "deepseek-flash", "effort": {"supported_levels": ["low", "max"]}},
    ]}, "/v1/models", "authorization", {"deepseek-flash": []}),
    ("anthropic", None, "anthropic_messages", {"data": [{"id": "claude-example",
       "capabilities": {"effort": {"high": {"supported": True}, "max": {"supported": False}}}}]},
     "/v1/models", "x-api-key", {"claude-example": ["high"]}),
    ("gemini", None, "gemini_generate_content", {"models": [{"name": "models/gemini-3.1-pro-preview",
       "supportedGenerationMethods": ["generateContent"]}, {"name": "models/embedding", "supportedGenerationMethods": ["embedContent"]}]},
     "/v1beta/models", "x-goog-api-key", {"gemini-3.1-pro-preview": ["low", "medium", "high"]}),
    ("openai", "https://openrouter.ai/api/v1", "openai_chat_completions", {"data": [{"id": "anthropic/claude",
       "reasoning": {"supported_efforts": ["high", "none", "bad"], "mandatory": True}}]},
     "/api/v1/models", "authorization", {"anthropic/claude": ["high"]}),
    ("openai", "https://relay.example.com/v1", "openai_chat_completions", {"data": [{"id": "gpt-5.4"}]},
     "/v1/models", "authorization", {"gpt-5.4": []}),
])
def test_catalog_reads_native_paths_and_only_confirmed_metadata(
    monkeypatch, provider_type, base_url, protocol, payload, path, key_header, expected,
):
    def capture(request):
        assert request.method == "GET"
        assert request.url.path == path
        assert "synthetic-key" in request.headers[key_header]
        assert "synthetic-key" not in str(request.url)
        return httpx.Response(200, json=payload)

    real_client = httpx.Client
    client = lambda **kwargs: real_client(transport=httpx.MockTransport(capture))
    monkeypatch.setattr("backend.llm.model_discovery.httpx.Client", client)
    monkeypatch.setattr("backend.llm.model_discovery.build_safe_provider_catalog_client", lambda *_args, **kwargs: client())
    result = discover_models(provider_type, base_url, protocol, "synthetic-key")
    assert result.status == "ready"
    assert {entry["id"]: entry["reasoning_efforts"] for entry in result.models} == expected


@pytest.mark.parametrize(("provider_type", "kwargs", "expected"), [
    ("openai", {"model": "gpt-5.4"}, {"reasoning_effort": "high"}),
    ("xai", {"model": "grok-4.7"}, {"reasoning_effort": "high"}),
    ("xai", {"model": "x-ai/grok-4.7", "base_url": "https://openrouter.ai/api/v1"},
     {"reasoning": {"effort": "high"}}),
    ("anthropic", {"model": "claude-sonnet-5-5"}, {"output_config": {"effort": "high"}}),
    ("openai", {"model": "anthropic/claude-example", "base_url": "https://openrouter.ai/api/v1"},
     {"reasoning": {"effort": "high"}}),
])
def test_explicit_wire_parameter_and_working_default(provider_type, kwargs, expected):
    from langchain_core.messages import HumanMessage
    from backend.llm.providers import SafeRelayProvider, build_provider
    from backend.models import ProviderConfig

    def payload(effort):
        base = ProviderConfig(provider_type=provider_type, api_key="synthetic-key", reasoning_effort=effort, **kwargs)
        provider = build_provider(base)
        messages = [HumanMessage(content="fixture")]
        if isinstance(provider, SafeRelayProvider):
            return provider._request_parts(messages)[1]
        return provider._build_client_sync()._get_request_payload(messages)

    configured = payload("high")
    default = payload(None)
    assert all(configured[name] == value for name, value in expected.items())
    assert all(name not in default for name in expected)
    assert "synthetic-key" not in json.dumps(configured)


def test_gemini_effort_is_serializable_with_max_output_tokens():
    from backend.llm.providers import build_provider
    from backend.models import ProviderConfig

    provider = build_provider(ProviderConfig(provider_type="gemini", api_key="synthetic-key",
                                             model="gemini-3.1-pro-preview", reasoning_effort="high"))
    options = provider._generation_kwargs(512)
    request_config = provider._build_client_sync()._prepare_params(stop=None, **options)
    assert request_config.thinking_config.thinking_level == "HIGH"
    assert request_config.max_output_tokens == 512


@pytest.mark.parametrize(("provider", "model", "choices"), [
    ("openai", "gpt-5.2", "none low medium high xhigh"),
    ("xai", "grok-4.7", "low medium high xhigh"),
    ("xai", "grok-4.5-latest", "low medium high"),
    ("xai", "grok-4.3", "none low medium"),
    ("xai", "grok-unknown", ""),
    ("openai", "gpt-5.4-nano-2026-03-17", "none low medium high xhigh"),
    ("openai", "gpt-5.6", "none low medium high xhigh max"),
    ("openai", "gpt-5.6-sol-preview", ""),
    ("gemini", "gemini-4-hydrogen", "low medium high xhigh"),
    ("gemini", "gemini-4-argon", "low medium high"),
    ("gemini", "gemini-2.5-pro", "low medium high"),
    ("gemini", "gemini-2.5-flash-lite", "none low medium high"),
    ("deepseek", "deepseek-flash", "none low high max"),
    ("zhipu", "glm-5.3-flash", "low high max"),
    ("moonshot", "kimi-k3.1-pro", "low high max"),
    ("qwen", "qwen3.8-flash", "none low medium xhigh"),
    ("qwen", "kimi-k3.1-pro", "none low medium high max"),
    ("tencent", "hy3", "none low high"),
    ("doubao", "doubao-seed-2-1-lite-260915", "none low medium high"),
    ("doubao", "ep-private-alias", ""),
    ("minimax", "MiniMax-M3.1-Flash", "low medium high xhigh max"),
    ("minimax", "MiniMax-M3", "none"),
    ("anthropic", "claude-fable-5-2", "low medium high xhigh max"),
    ("doubao", "glm-5-2-260617", "none high max"),
    ("gemini", "gemini-2.5-flash", "minimal low medium high"),
    ("anthropic", "claude-arbitrary", ""),
])
def test_exact_documented_efforts_for_listed_and_manual_models(provider, model, choices):
    from backend.llm.model_discovery import _catalog_page
    from backend.llm.official_reasoning import manual_model_efforts
    from backend.llm.provider_catalog import PROVIDER_CATALOG_BY_TYPE
    protocol = PROVIDER_CATALOG_BY_TYPE[provider].wire_protocol
    catalog = {"data": [{"id": model}]}
    if provider == "gemini":
        catalog = {"models": [{"name": f"models/{model}"}]}
    elif provider == "xai":
        catalog = {"models": [{"id": model}]}
    expected = choices.split()
    assert _catalog_page(catalog, provider, protocol, official=True, openrouter=False).models == [
        {"id": model, "reasoning_efforts": expected},
    ]
    assert list(manual_model_efforts(provider, None, protocol).get(model, ())) == expected
    assert manual_model_efforts(provider, "https://relay.example.com/v1", protocol) == {}


def test_current_choices_revalidate_cached_directory_and_frozen_route(monkeypatch):
    from backend.llm.official_reasoning import OFFICIAL_MODEL_EFFORTS

    client, headers = TestClient(app), _teacher("previous-gemini-owner")
    model = "gemini-2.5-flash"
    old_levels = ["none", "low", "medium", "high"]
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog(
        [{"id": model, "reasoning_efforts": old_levels},
         {"id": "gemini-3-pro-preview", "reasoning_efforts": ["low", "high"]}], "ready",
    ))
    with monkeypatch.context() as previous_version:
        previous_version.setitem(OFFICIAL_MODEL_EFFORTS["gemini"], model, old_levels)
        connection = client.post("/experts/connections", headers=headers, json={
            "provider_type": "gemini", "api_key": "fixture-only",
        }).json()
        path = f"/experts/connections/{connection['id']}/model"
        frozen = client.post(path, headers=headers, json={"model": model, "reasoning_effort": "none"}).json()["provider_id"]

    current = client.get("/experts/connections", headers=headers).json()[0]
    assert current["models"] == [{"id": model, "reasoning_efforts": ["minimal", "low", "medium", "high"]}]
    assert client.post(path, headers=headers, json={"model": model, "reasoning_effort": "none"}).status_code == 422
    assert client.post(path, headers=headers, json={"model": model, "reasoning_effort": "minimal"}).status_code == 200
    routes = client.get("/experts/stage-options", headers=headers).json()
    preserved = next(route for route in routes if route["provider_id"] == frozen)
    assert preserved["reasoning_effort"] == "none" and not preserved["enabled"]
    assert preserved["verification_error_code"] == "byok_effort_unsupported"
    assert client.put("/experts/default", headers=headers, json={"provider_id": frozen}).status_code == 422
    for operation in ("verify", "verify-image"):
        assert client.post(f"/experts/{frozen}/{operation}", headers=headers).json()["detail"]["code"] == "byok_effort_unsupported"


def test_capability_projection_respects_endpoint_method_and_vendor_metadata():
    from backend.llm.model_discovery import _catalog_page

    values = [{"id": "o3"}, {"id": "o3-pro"}, {"id": "gpt-6.2-sol-healthcare"}, {"id": "o4-mini"},
              {"id": "gpt-5.5-pro-2026-04-23"}, {"id": "gpt-6.2-sol"}]
    projected = _catalog_page({"data": values}, "openai", "openai_chat_completions", official=True, openrouter=False).models
    assert [item["id"] for item in projected] == ["o3", "gpt-6.2-sol"]
    relayed = _catalog_page({"data": values}, "openai", "openai_chat_completions", official=False, openrouter=False).models
    assert [item["id"] for item in relayed] == [item["id"] for item in values]
    assert all(not item["reasoning_efforts"] for item in relayed)
    values = [{"id": "claude-opus-5-5", "capabilities": {"effort": {"supported": False}}},
              {"id": "claude-sonnet-5-5", "capabilities": {"effort": {"high": {"supported": True}}}}]
    assert _catalog_page({"data": values}, "anthropic", "anthropic_messages", official=True, openrouter=False).models == [
        {"id": "claude-opus-5-5", "reasoning_efforts": []},
        {"id": "claude-sonnet-5-5", "reasoning_efforts": ["high"]},
    ]
    rows = [{"id": "vendor/image", "architecture": {"output_modalities": ["image"]}},
            {"id": "vendor/text", "architecture": {"output_modalities": ["text", "image"]}}]
    assert _catalog_page({"data": rows}, "openai", "openai_chat_completions", official=False, openrouter=True).models == [
        {"id": "vendor/text", "reasoning_efforts": []},
    ]


@pytest.mark.parametrize(("vendor", "protocol", "payload", "blocked"), [
    ("gemini", "gemini_generate_content", {"models": [
        {"name": "models/account-embedding", "supportedGenerationMethods": ["embedContent"]},
    ], "nextPageToken": "next"}, "account-embedding"),
    ("anthropic", "anthropic_messages", {"data": [
        {"id": "image-only", "output_modalities": ["image"]},
    ], "has_more": True}, "image-only"),
    ("tencent", "openai_chat_completions", {"data": [
        {"id": "changing-status", "status": "offline"},
    ], "has_more": True}, "changing-status"),
])
def test_pagination_with_no_usable_rows_keeps_explicit_account_exclusions(vendor, protocol, payload, blocked):
    from backend.llm.model_discovery import _catalog_page

    page = _catalog_page(payload, vendor, protocol, official=True, openrouter=False)
    assert (page.status, page.models, page.excluded_ids) == ("partial", [], [blocked])


@pytest.mark.parametrize(("vendor", "rejected", "available"), [
    ("openai", ["gpt-5.1-codex-mini", "gpt-5.2-codex", "gpt-5.3-codex", "gpt-4",
                "gpt-4.1-nano-2025-04-14", "gpt-4o-2024-05-13", "gpt-4o-mini-realtime", "gpt-3.5-turbo"],
     ["o3", "gpt-5-mini", "gpt-4o", "gpt-4o-2024-11-20", "gpt-4.1"]),
    ("gemini", ["gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview", "gemini-2.0-flash-001",
                "gemini-2.5-flash-preview-09-2025", "gemini-3.1-flash-lite-preview", "gemini-3.8-live"],
     ["gemini-2.5-flash", "gemini-3.1-flash-lite", "gemini-3.5-flash", "gemini-3.7-flash"]),
    ("anthropic", ["claude-opus-4-1-20250805", "claude-3-haiku-20240307"], ["claude-opus-4-5-20251101"]),
    ("moonshot", ["kimi-k2.5", "kimi-latest", "moonshot-v1-32k", "kimi-k2-turbo-preview"],
     ["kimi-k2.6", "kimi-k2.7-code", "kimi-k2.7-code-highspeed"]),
])
def test_official_retirements_and_protocol_exclusions_do_not_reject_live_aliases(vendor, rejected, available):
    from backend.llm.model_discovery import unavailable_official_model
    from backend.llm.official_reasoning import OFFICIAL_MODEL_EFFORTS

    assert all(unavailable_official_model(vendor, model) for model in rejected)
    assert not any(unavailable_official_model(vendor, model) for model in available)
    if vendor == "gemini":
        choices = OFFICIAL_MODEL_EFFORTS[vendor]
        assert choices["gemini-3.5-flash"] == choices["gemini-3.6-flash"]
        assert choices["gemini-3.7-flash"] == choices["gemini-3.8-flash"]


def test_account_catalog_preserves_narrowed_efforts_and_retired_routes_until_positive_evidence(monkeypatch):
    client = TestClient(app)
    owner = "byok-account-evidence"
    headers = _teacher(owner)
    model = "claude-sonnet-5-5"
    high = {"id": model, "reasoning_efforts": ["high"]}
    other = {"id": "other-id", "reasoning_efforts": []}
    page = ModelCatalog([], "unavailable")
    monkeypatch.setattr(experts, "discover_models", lambda *_: page)
    connection = client.post("/experts/connections", headers=headers, json={
        "provider_type": "anthropic", "api_key": "fixture",
    }).json()["id"]
    path = f"/experts/connections/{connection}"

    def bind(name, effort=None):
        return client.post(f"{path}/model", headers=headers, json={"model": name, "reasoning_effort": effort})

    def refresh(catalog):
        nonlocal page
        page = catalog
        result = client.post(f"{path}/refresh", headers=headers)
        assert result.status_code == 200, result.text
        return result.json()

    def stored_error(route):
        return get_provider_config(owner, route, master_key=settings.provider_encryption_key).selection_error

    manual = bind("manual-before-catalog").json()["provider_id"]
    refresh(ModelCatalog([high], "ready"))
    assert stored_error(manual) == "byok_model_not_listed"
    frozen = bind(model, "high").json()["provider_id"]
    # A route created before the nullable evidence column must inherit the
    # previous account-specific restriction on its first partial refresh.
    with session_scope() as session:
        session.get(ProviderConfigRecord, frozen).byok_catalog_entry = None
    assert bind(model, "low").status_code == 422
    assert high in refresh(ModelCatalog([other], "partial"))["models"]
    assert stored_error(frozen) is None
    assert bind(model, "low").status_code == 422
    view = refresh(ModelCatalog([], "partial", [model]))
    assert view["models"] == [other] and model in view["unavailable_model_ids"]
    assert model not in view["manual_model_efforts"]
    assert bind(model).status_code == 422
    assert stored_error(frozen) == "byok_model_not_listed"
    refresh(ModelCatalog([], "rate_limited"))
    assert stored_error(manual) == stored_error(frozen) == "byok_model_not_listed"
    assert bind("never-seen-on-this-key").status_code == 200
    refresh(ModelCatalog([high], "partial"))
    assert stored_error(frozen) is None
    assert stored_error(manual) == "byok_model_not_listed"
    page = ModelCatalog([], "denied")
    rotated = client.put(path, headers=headers, json={"api_key": "changed-fixture", "rpm": 8}).json()
    assert rotated["models"] == rotated["unavailable_model_ids"] == []
    assert stored_error(manual) is None
    assert bind(model, "low").status_code == 200


def test_bound_account_evidence_survives_eviction_from_a_bounded_selector(monkeypatch):
    from backend.db import byok_repository

    monkeypatch.setattr(byok_repository, "MAX_CATALOG_MODELS", 2)
    client = TestClient(app)
    owner = "byok-bounded-cache"
    headers = _teacher(owner)
    page = ModelCatalog([], "partial")
    monkeypatch.setattr(experts, "discover_models", lambda *_: page)
    connection = client.post("/experts/connections", headers=headers, json={
        "provider_type": "anthropic", "api_key": "fixture",
    }).json()["id"]
    path = f"/experts/connections/{connection}"
    routes = {}
    for model in ("a", "b", "c", "d"):
        page = ModelCatalog([{"id": model, "reasoning_efforts": ["high"]}], "partial")
        view = client.post(f"{path}/refresh", headers=headers).json()
        assert len(view["models"]) <= 2
        assert model in {entry["id"] for entry in view["models"]}
        choice = client.post(f"{path}/model", headers=headers, json={"model": model, "reasoning_effort": "high"})
        routes[model] = choice.json()["provider_id"]
    for model, route in routes.items():
        assert get_provider_config(owner, route, master_key=settings.provider_encryption_key).selection_error is None
        assert client.post(f"{path}/model", headers=headers, json={"model": model, "reasoning_effort": "low"}).status_code == 422
    page = ModelCatalog([], "empty")
    client.post(f"{path}/refresh", headers=headers).raise_for_status()
    page = ModelCatalog([], "timeout")
    client.post(f"{path}/refresh", headers=headers).raise_for_status()
    for model, route in routes.items():
        assert get_provider_config(owner, route, master_key=settings.provider_encryption_key).selection_error == "byok_model_not_listed"
        assert client.post(f"{path}/model", headers=headers, json={"model": model}).status_code == 422


def test_migrated_personal_key_rotates_all_presets_and_preserves_source_credential(monkeypatch):
    client = TestClient(app)
    owner = "migrated-key-owner"
    headers = _teacher(owner)
    first = client.post("/experts/keys", headers=headers, json={
        "provider_type": "openai", "api_key": "synthetic-initial", "model": "gpt-4.1",
    }).json()["provider_id"]
    catalog = [{"id": model, "reasoning_efforts": []} for model in ("gpt-4.1", "gpt-5.4")]
    monkeypatch.setattr(experts, "discover_models", lambda *_: ModelCatalog(catalog, "ready"))
    # Layout produced by 0042, referencing the original encrypted row.
    with session_scope() as session:
        source = session.get(ProviderConfigRecord, first)
        session.add(ByokConnectionRecord(
            id="referenced-key", owner_id=owner, provider_type=source.provider_type, base_url=source.base_url,
            endpoint_identity=source.endpoint_identity, wire_protocol=source.wire_protocol,
            encrypted_api_key="", nonce="", key_version=1, rpm=0, models=catalog,
            catalog_status="ready", credential_provider_id=first,
        ))
    url = "/experts/connections/referenced-key"
    other = client.post(url + "/model", headers=headers, json={"model": "gpt-5.4", "save_preset": True})
    assert other.status_code == 200
    second = other.json()["provider_id"]

    def fingerprints():
        return [provider_configuration_fingerprint(owner_id=owner, selected_provider_ids=[route])
                for route in (first, second)]

    old = fingerprints()
    rotated = client.put(url, headers=headers, json={"api_key": "synthetic-replacement"})
    assert rotated.status_code == 200
    assert all(before != after for before, after in zip(old, fingerprints(), strict=True))
    for route in (first, second):
        stored = get_provider_config(owner, route, master_key=settings.provider_encryption_key)
        assert stored.config.api_key == "synthetic-replacement"
    from backend.db.provider_repository import delete_provider_config, set_default_provider_id
    set_default_provider_id(owner, second)
    assert delete_provider_config(owner, first)
    assert get_provider_config(owner, second, master_key=settings.provider_encryption_key).config.api_key == "synthetic-replacement"
