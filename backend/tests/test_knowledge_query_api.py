import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from types import SimpleNamespace

from backend.auth import create_token, get_task_user
from backend.db.model_quota_models import SharedModelChargeRecord
from backend.db.session import session_scope
from backend.db.knowledge_storage_repository import request_document_cleanup
from backend.knowledge.query_plan import QueryPlan
from backend.main import app
from backend.models import User
from backend.tests.test_knowledge_ingestion import owner
from backend.tests.test_knowledge_retrieval_versions import document
from backend.tests.test_admin_business_config import client, headers as admin_headers, save  # noqa: F401
from backend.tests.test_admin_shared_keys import PATH, change, keys as admin_client  # noqa: F401


class Registry:
    def get(self, key):
        return SimpleNamespace(config=SimpleNamespace(enabled=True)) if key == "allowed" else None

    def uses_shared_pool(self):
        return False


def test_query_expansion_is_explicit_owner_scoped_and_revocable(monkeypatch):
    from backend.knowledge.query_plan import QUERY_PLANNER
    calls = []
    who, other = owner(), owner()
    doc = document(who, ["finite group even order element two"])
    headers = {"Authorization":"Bearer " + create_token(who, "teacher")}
    outsider = {"Authorization":"Bearer " + create_token(other, "teacher")}
    client = TestClient(app)
    async def plan(query, **kwargs):
        calls.append((query, kwargs["scope"]))
        return QueryPlan(queries=("finite group even order",), status="rewritten", provider_calls=1)
    monkeypatch.setattr(QUERY_PLANNER, "plan", plan)
    monkeypatch.setattr("backend.api.knowledge.get_scoped_expert_registry", lambda _: Registry())
    try:
        payload = dict(query="偶数阶有限群", document_ids=[doc.id])
        assert client.post("/knowledge/search", headers=headers, json=payload).json()["provider_calls"] == 0
        assert not calls
        payload["query_provider_id"] = "missing"
        assert client.post("/knowledge/search", headers=headers, json=payload).status_code == 404
        payload["query_provider_id"] = "allowed"
        assert client.post("/knowledge/search", headers=outsider, json=payload).status_code == 404
        assert not calls
        response = client.post("/knowledge/search", headers=headers, json=payload)
        assert response.status_code == 200, response.text
        assert response.json()["matches"][0]["content"] == "finite group even order element two"
        assert calls == [(payload["query"], "owner:" + who)]
        async def revoke(query, **kwargs):
            request_document_cleanup(doc.id, who)
            return QueryPlan(queries=("finite group even order",), status="rewritten", provider_calls=1)
        monkeypatch.setattr(QUERY_PLANNER, "plan", revoke)
        response = client.post("/knowledge/search", headers=headers, json={**payload, "query":"finite group"})
        assert response.status_code == 200 and response.json()["matches"] == []
    finally:
        client.close()


def test_local_search_does_not_load_saved_provider_credentials(monkeypatch):
    who = owner()
    doc = document(who, ["finite group evidence"])

    def unavailable(_):
        raise AssertionError("Local search must not load credentials")

    monkeypatch.setattr("backend.api.knowledge.get_scoped_expert_registry", unavailable)
    with TestClient(app) as client:
        response = client.post("/knowledge/search", headers={"Authorization": "Bearer " + create_token(who, "teacher")},
                               json={"query": "finite group", "document_ids": [doc.id]})
    assert response.status_code == 200
    assert response.json()["matches"] and response.json()["provider_calls"] == 0


@pytest.mark.parametrize("failure,charge_state", [
    ("timeout", "unknown"), ("daily_quota", "released"), ("credit", "released"), ("key_limit", "released"),
])
def test_teacher_retries_same_published_model_after_failure_then_reuses_success(monkeypatch, admin_client, failure, charge_state):
    from backend.db.shared_key_models import SharedKey
    from backend.llm.managed_shared import ManagedSharedProvider
    from backend.tests.shared_pool_fixtures import seed_model

    who = owner()
    config, route = seed_model(monkeypatch, model="gpt-5.2", public="Classroom")
    doc = document(who, ["finite group even order PRIVATE_TEXTBOOK_PASSAGE"])
    headers = {"Authorization": "Bearer " + create_token(who, "teacher")}
    search = {"query": "finite group", "document_ids": [doc.id], "query_provider_id": config.shared_model_id}
    sent = []
    with session_scope() as session:
        session.get(SharedKey, route.id).upstream_exhausted = True  # A pre-upgrade observation.

    def upstream(request):
        assert b"PRIVATE_TEXTBOOK_PASSAGE" not in request.content
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 10})
        payload = json.loads(request.content)
        sent.append(payload)
        assert payload["model"] == config.model
        assert json.loads(payload["messages"][-1]["content"]) == {"query": search["query"]}
        if len(sent) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("fixture", request=request)
            if failure == "daily_quota":
                return httpx.Response(429, json={"error": {"message": "Daily quota exhausted"}})
            return httpx.Response(429, json={"error": {"code": "insufficient_quota"}})
        reply = '{"queries":["finite group even order"]}'
        if failure == "credit":
            reply = "```json\n" + reply + "\n```"
        return httpx.Response(200, json={
            "model": config.model, "choices": [{"message": {"content": reply},
                                                "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
                      "prompt_tokens_details": {"cached_tokens": 0}},
        })

    http = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    async def transport(self):
        return http
    monkeypatch.setattr(ManagedSharedProvider, "_relay_client", transport)
    with TestClient(app) as client:
        try:
            listed = client.get("/experts/stage-options", headers=headers).json()
            assert any(p["provider_id"] == config.shared_model_id and p["is_shared"] and p["enabled"] for p in listed)
            with monkeypatch.context() as blocked:
                from backend.services.model_quota import ModelQuotaError

                def exhausted(owner_id):
                    raise ModelQuotaError("shared_pool_weekly_limit_reached")

                blocked.setattr("backend.services.shared_weekly_budget.check_count_eligibility", exhausted)
                result = client.post("/knowledge/search", headers=headers, json=search).json()
                assert result["query_plan"]["status"] == "rewrite_unavailable"
                assert result["provider_calls"] == 0 and not sent
            failed = client.post("/knowledge/search", headers=headers, json=search).json()
            assert failed["retrieval"] == "local_bm25" and failed["matches"]
            assert failed["provider_calls"] == len(sent) == 1
            assert not failed["query_plan"]["cached"]
            if failure == "key_limit":
                def set_key_limit(cents):
                    version = admin_client.get(PATH, headers=admin_headers()).json()["version"]
                    result = change(admin_client, dict(action="edit", id=route.id, label="fixture", limit_cents=cents), version)
                    assert result.status_code == 200, result.text

                set_key_limit(0)
                assert client.post("/knowledge/search", headers=headers, json=search).status_code == 404
                assert len(sent) == 1
                set_key_limit(500)
            elif failure != "credit":
                # Exercise administrator writes while this teacher keeps the same search open.
                field, blocked_value, restored_value = (
                    ("shared_pool_weekly_limit_cents", 0, 500) if failure == "timeout"
                    else ("shared_pool_valid_through", "2000-01-01", "2099-12-31")
                )
                assert save(admin_client, {field: blocked_value}, user=who).status_code == 200
                denied = client.post("/knowledge/search", headers=headers, json=search)
                assert denied.status_code == 404 and len(sent) == 1
                assert save(admin_client, {field: restored_value}, user=who).status_code == 200
            if failure == "credit":
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=8) as pool:
                    batch = list(pool.map(lambda _: client.post("/knowledge/search", headers=headers, json=search).json(), range(8)))
                assert sum(r["provider_calls"] for r in batch) == 1
                assert all(r["query_plan"]["status"] == "rewritten" and r["matches"] for r in batch)
            for cached in ((True,) if failure == "credit" else (False, True)):
                response = client.post("/knowledge/search", headers=headers, json=search)
                assert response.status_code == 200, response.text
                result = response.json()
                assert result["query_plan"]["status"] == "rewritten" and result["query_plan"]["cached"] is cached
                assert result["provider_calls"] == (0 if cached else 1)
                assert result["matches"][0]["citation"]["document_id"] == doc.id
            monkeypatch.setattr("backend.config.settings.shared_pool_enabled", False)
            assert client.post("/knowledge/search", headers=headers, json=search).status_code == 404
        finally:
            client.portal.call(http.aclose)
    assert len(sent) == 2
    with session_scope() as session:
        charges = session.scalars(select(SharedModelChargeRecord).where(SharedModelChargeRecord.owner_id == who)).all()
        assert sorted(c.state for c in charges) == sorted([charge_state, "settled"])
        assert all(c.shared_key_id == route.id for c in charges)
        assert next(c.cost_nano_usd for c in charges if c.state == "settled") == 3500


@pytest.mark.parametrize(("role", "scope"), [("student", "user"), ("teacher", "frontier_demo")])
def test_shared_search_requires_a_signed_in_teacher(monkeypatch, role, scope):
    who = owner()
    doc = document(who, ["finite group"])
    user = User(id=who, username="fixture", role=role, auth_scope=scope)
    monkeypatch.setitem(app.dependency_overrides, get_task_user, lambda: user)
    provider = SimpleNamespace(is_shared_pool=True, config=SimpleNamespace(enabled=True))
    monkeypatch.setattr("backend.api.knowledge.get_scoped_expert_registry", lambda _: {"shared": provider})
    with TestClient(app) as client:
        response = client.post("/knowledge/search", json={
            "query": "finite group", "document_ids": [doc.id], "query_provider_id": "shared",
        })
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "knowledge_query_provider_unavailable"
