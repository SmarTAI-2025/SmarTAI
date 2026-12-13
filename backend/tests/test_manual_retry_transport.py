"""Manual clicks through the durable workers and a recording HTTP transport."""
import io
import json
import re
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from backend.api import task_preparation as api
from backend.db import workflow_repository as workflows
from backend.llm.providers import SafeRelayProvider
from backend.models import ProviderConfig
from backend.services import task_facade, workflow_inputs
from backend.tests.part_rubric_fixtures import definition_for
from backend.tests.test_managed_shared_models import admin, keys, client  # noqa: F401
from backend.tests.test_question_preparation_recovery import _claim, _install_incremental_preparer, _RecoveryRegistry
from backend.tests.test_recognition_agent import pdf
from backend.tests.test_question_stem_save import edit  # noqa: F401
from backend.tests.test_task_history_query import history_client  # noqa: F401
from backend.tests.test_recognition_response_timeouts import scheduler
from backend.tests.test_task_background_workflows import _seed_task, _BackgroundTasks


def relay(client, model, effort):
    provider = SafeRelayProvider(ProviderConfig(
        provider_type="openai", model=model, api_key="fixture", base_url="https://fixture.example/v1",
        wire_protocol="openai_chat_completions", reasoning_effort=effort, byok_connection_id="fixture",
    ))
    provider._safe_async_client = client
    return provider


def response(text):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18}})


class Routes(_RecoveryRegistry):
    def __init__(self, client):
        self.routes = {name: relay(client, model, effort) for name, model, effort in (
            ("luna", "fixture-luna", "medium"), ("terra", "fixture-terra", "medium"),
            ("high", "fixture-terra", "high"))}

    def get(self, provider_id):
        return self.routes.get(provider_id)

    def pick_default(self):
        return self.get(self.pick_default_id())

    def pick_default_id(self):
        return next(iter(self.routes))

    def list_configs(self):
        return [dict(provider_id=k, enabled=True, provider_type="openai", model=p.model)
                for k, p in self.routes.items()]


@pytest.mark.asyncio
async def test_deferred_rubric_requires_consent_then_retries_current_route(monkeypatch, scheduler):
    owner, task = _seed_task()
    posts, base, text_posts = [], [], []
    _install_incremental_preparer(monkeypatch, base, question_count=1, record_base_provider_calls=True)
    reject = True

    def upstream(req):
        body = json.loads(req.content)
        assert req.method == "POST"
        if isinstance(body["messages"][-1]["content"], list):
            posts.append(body)
            if reject:
                return httpx.Response(400, json={"error": {"message": "old-rejection"}})
            return response("Credit the correct method and the final result.")
        text_posts.append(body)
        prompt = body["messages"][-1]["content"]
        if "[Teacher material]" in prompt:
            return response('{"items":[],"whole_source_is_overall_rubric":true}')
        return response(json.dumps(definition_for(json.loads(prompt))))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        routes = Routes(client)
        monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: routes)
        args = dict(task_id=task, registry=routes, current=SimpleNamespace(id=owner))
        tokens = []
        for role in ["problem", "rubric"]:
            upload = UploadFile(io.BytesIO(pdf([f"Credit the correct method x^{i} = y." for i in range(1, 5)])),
                filename="rubric.pdf", headers=Headers({"content-type": "application/pdf"}))
            source = await api.preflight_problem_source(**args,
                file=upload if role == "rubric" else None, library_material_id=None, stored_file_id=None,
                inline_text="1. Explain A." if role == "problem" else None, structure_mode="organized",
                role=role, extraction_hint="", save_to_library=False, recognition_provider_id="luna",
                defer_recognition=True, enable_material_ocr=False)
            assert isinstance(source, dict), source
            tokens.append(source["source_token"])

        args["background_tasks"] = _BackgroundTasks()
        job = await api.start_question_preparation(**args, request=api.StartQuestionPreparationRequest(
            source_tokens=tokens, expected_workflow_revision=0, recognition_provider_id="luna"))

        async def run(queued):
            assert isinstance(queued, dict), getattr(queued, "body", None)
            await api.run_durable_question_preparation(_claim(owner, queued["job_id"], "test"))
            return workflows.get_operation(queued["job_id"], owner_id=owner)

        previous = await run(job)
        assert previous.error_code == "material_ocr_confirmation_required" and not posts
        assert previous.progress["material_ocr_required"]
        first = previous.id
        attempts = []
        for choice, consent in [("terra", False), ("luna", True), ("luna", False), ("terra", False), ("high", False)]:
            reject = choice != "high"
            request = api.RetryQuestionPreparationRequest(recognition_provider_id=choice, use_current_configuration=True,
                expected_workflow_revision=workflows.get_live_workflow(task, owner_id=owner).workflow_revision,
                enable_material_ocr=consent)
            before = len(posts)
            retry = await api.retry_question_preparation(**args, job_id=previous.id, request=request)
            if not attempts and not consent:
                assert retry.status_code == 409 and b"material_ocr_confirmation_required" in retry.body
                assert not posts
                continue
            duplicate = await api.retry_question_preparation(**args, job_id=previous.id, request=request)
            assert getattr(duplicate, "status_code", None) == 409
            previous = await run(retry)
            sent = posts[before:]
            config = routes.get(choice).config
            assert len(sent) == (4 if reject else 8)
            assert all((p["model"], p["reasoning_effort"]) == (config.model, config.reasoning_effort) for p in sent)
            prompts = Counter(json.dumps(p["messages"], sort_keys=True) for p in sent)
            assert not any("old-rejection" in text for text in prompts)
            if attempts:
                assert not (attempts[0] - prompts)
            if reject:
                assert previous.status == "error" and len(sent) == 4
                assert len(prompts) == 4
            attempts.append(prompts)
        assert len(attempts) == 4 and base.count("questions_extracted") == 1
        assert previous.status == "done", previous.error_code
        assert len(text_posts) == 2
        assert all((p["model"], p["reasoning_effort"]) == ("fixture-terra", "high") for p in text_posts)
        assert workflows.get_operation(first, owner_id=owner).error_code == "material_ocr_confirmation_required"
        assert workflows.get_operation(tokens[1], owner_id=owner).payload["enable_material_ocr"] is False
        assert workflow_inputs.question_inputs(task_id=task, owner_id=owner)["input"]["sources"][1]["enable_material_ocr"]


def rejected():
    return httpx.Response(400, json={"error": {"message": "old-rejection"}})


def check_repeat(posts):
    assert [(p["model"], p["reasoning_effort"]) for p in posts] == [
        ("fixture-luna", "medium"), ("fixture-luna", "medium"),
        ("fixture-terra", "medium"), ("fixture-terra", "high")]
    assert all(p["messages"] == posts[0]["messages"] for p in posts)
    assert "old-rejection" not in json.dumps(posts)


@pytest.mark.asyncio
async def test_edit_retry_sends_current_request_and_commits_only_success(monkeypatch, edit):
    from backend.tests import test_question_stem_save as stems

    posts = []
    original = stems.current(edit)

    def upstream(req):
        posts.append(json.loads(req.content))
        return rejected() if len(posts) < 4 else response(stems.response())

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        routes = Routes(client)
        retry = {}
        for choice in ("luna", "luna", "terra", "high"):
            receipt = stems.submit(edit, **retry)
            assert stems.submit(edit, **retry) == receipt
            await stems.run_once(stems.worker(monkeypatch, routes.get(choice)))
            if choice != "high":
                assert stems.status(edit)["status"] == "error"
                assert stems.current(edit) == original
            retry = {"retry_of": receipt["id"]}
    check_repeat(posts)
    assert stems.status(edit)["status"] == "done"
    assert stems.current(edit).stem == stems.NEW_STEM


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [1, 2])
async def test_student_retry_sends_only_failed_member(monkeypatch, failed):
    from backend.api import tasks
    from backend.tests import test_class_zip_lifecycle as classes

    owner = SimpleNamespace(id=_seed_task()[0], auth_scope="user", role="teacher")
    task = classes.create(owner)
    data, _ = classes.archive(3)
    posts = {1: [], 2: [], 3: []}

    def upstream(req):
        body = json.loads(req.content)
        i = int(re.search(r"StudentCode([0-9]+)", body["messages"][-1]["content"]).group(1))
        posts[i].append(body)
        if i == failed and len(posts[i]) < 4:
            return rejected()
        return response(json.dumps(dict(stu_id=f"S{i}", stu_name=f"Student{i}",
            stu_ans=[dict(q_id="q1", number="1", type="concept", content=f"Answer {i}", flag=[])])))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        routes = Routes(client)
        monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: routes)
        args = dict(task_id=task, current=owner, registry=routes, background_tasks=_BackgroundTasks())
        case = SimpleNamespace(task=task, user=owner)
        job = await tasks.parse_submissions_endpoint(**args,
            file=UploadFile(io.BytesIO(data), filename="class.zip", size=len(data),
                            headers=Headers({"content-type": "application/zip"})),
            roster_file=None, identity_mode="filename", recognition_provider_id="luna", replace_confirmed=False)
        await classes.run(case, job["job_id"])
        for choice in ("luna", "terra", "high"):
            state = classes.state(case)
            assert state["submission_source_summary"]["failed"] == 1
            request = tasks.RetrySubmissionRecognitionRequest(expected_workflow_revision=state["workflow_revision"],
                                                             recognition_provider_id=choice)
            job = await tasks.retry_submission_recognition_endpoint(**args, job_id=job["job_id"], request=request)
            assert isinstance(job, dict), job.body
            await classes.run(case, job["job_id"])
    check_repeat(posts[failed])
    assert all(len(sent) == 1 for i, sent in posts.items() if i != failed)
    assert classes.state(case)["submission_source_summary"]["failed"] == 0


@pytest.mark.asyncio
async def test_knowledge_resume_and_retry_only_the_gap(monkeypatch, scheduler):
    from backend.api import knowledge
    from backend.tests.test_knowledge_ingestion import queued, repo, KnowledgeIngestionWorker, list_chunks

    owner, doc, job_id = queued(pdf(["First", None]))
    job = repo.claim_next(job_id=job_id)
    repo.initialize(job, 2)
    first, second = repo.next_pages(job)
    repo.prepare_page(job, first.id, batch_extra_remaining=0)
    repo.finish_page(job, first.id, text="Verified first page", state="searchable", evidence={})
    repo.release(job, status="paused", error="knowledge_wall_time_limit_reached")
    posts = []

    def upstream(req):
        body = json.loads(req.content)
        posts.append(body)
        return rejected() if len(posts) < 4 else response("Verified second page")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        routes = Routes(client)
        monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: routes)
        current = SimpleNamespace(id=owner)
        worker = KnowledgeIngestionWorker(registry_factory=lambda _: routes)
        for i, choice in enumerate(("luna", "luna", "terra", "high")):
            params = dict(recognition_route_id=choice, expected_ingestion_id=job_id)
            async def submit():
                if i == 0:
                    return await knowledge.resume_document(doc, knowledge.ResumeDocumentRequest(**params), current)
                return await knowledge.retry_document(doc, current=current, **params)

            queued_job = await submit()
            assert isinstance(queued_job, dict), queued_job.body
            assert await submit() == queued_job
            job_id = queued_job["id"]
            await worker.run_once(job_id)
            manifest = repo.manifest(doc, owner)
            assert len(posts) == i + 1, manifest
            assert manifest["pages"][0]["reused_page_id"]
    check_repeat(posts)
    assert [chunk.content for chunk in list_chunks([doc])] == ["Verified first page", "Verified second page"]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["problem", "reference_answer", "rubric", "programming_tests", "standalone"])
async def test_synchronous_preflight_retries_clean_then_reuses_verified_image(monkeypatch, scheduler, role):
    standalone = role == "standalone"
    from backend.tests.test_recognition_recheck import source_file

    owner, task = _seed_task(with_question=True)
    image, _ = source_file()
    posts = []

    def upstream(req):
        posts.append(json.loads(req.content))
        if len(posts) < 3:
            return rejected()
        return response("Credit the final result.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        routes = Routes(client)
        async def submit(i):
            args = dict(task_id=task, current=SimpleNamespace(id=owner), registry=routes,
                file=UploadFile(io.BytesIO(image), filename="rubric.png", headers=Headers({"content-type": "image/png"})),
                recognition_provider_id="luna", library_material_id=None, save_to_library=False,
                enable_material_ocr=True, structure_mode="organized", extraction_hint="")
            if standalone:
                return await api.preflight_material_import(**args, targets='["criterion"]', request_id=f"click-{i}")
            return await api.preflight_problem_source(**args, role=role, stored_file_id=None, inline_text=None)

        for i in ([1, 1, 2] if standalone else [1, 2]):
            try:
                result = await submit(i)
            except HTTPException as exc:
                result = exc
            assert result.status_code >= 400
            assert len(posts) == i
        assert (await submit(3))["status"] == "ready"
        assert (await submit(4))["status"] == "ready"
        assert len(posts) == 3 and all(p["messages"] == posts[0]["messages"] for p in posts)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["ask", "query", "history"])
async def test_analytics_manual_resubmit_sends_the_same_question(endpoint):
    from backend.tests.test_normalized_analytics import _client, _Registry, _seed_graded_assignment, _user

    owner = _user("teacher", "fixture")
    seeded = _seed_graded_assignment(owner)
    posts = []
    reject = True

    def upstream(req):
        body = json.loads(req.content)
        posts.append(body)
        if reject:
            return rejected()
        if endpoint == "history":
            if len(posts) == failed + 1:
                return response('{"scope":"teacher_tasks"}')
            return response('{"result_kind":"tasks","sql":"SELECT task_id FROM tasks"}')
        if endpoint == "ask":
            if len(posts) == failed + 1:
                return response(json.dumps({"references": [{"kind": "student", "text": sid,
                    "field": "student_id", "operator": "exact"}]}))
            return response(json.dumps({"result_kind": "table", "sql": "SELECT student_id,q_id,score FROM grades"}))
        if len(posts) == failed + 1:
            return response("{}")
        return response(json.dumps({"result_kind": "table",
            "sql": "SELECT number,avg_percent,low_confidence_count FROM questions",
            "chart": {"type": "bar", "x": "number", "y": ["low_confidence_count"]}}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        registry = _Registry(relay(client, "fixture-luna", "medium"))
        http = _client(owner, registry)
        path = f"/analytics/{seeded['task_id']}/{endpoint}"
        sid = seeded['students'][0].id
        params = {"question": sid if endpoint == "ask" else "Compare questions", **({"mode": "chart"} if endpoint == "query" else {"surface": "student_analysis"})}
        if endpoint == "history":
            path, params = "/analytics/ask", {"question": "List all tasks", "surface": "history"}
        first = http.post(path, json=params)
        failed = len(posts)
        assert failed, first.text
        reject = False
        recovered = http.post(path, json=params)
        assert recovered.status_code == 200, recovered.text
        assert len(posts) > failed and posts[0]["messages"] == posts[failed]["messages"]
        assert first.status_code == 502 and failed == 1 and len(posts) == 3
        if endpoint == "history":
            assert recovered.json()["selection"]["ids"] == [seeded["task_id"]]
        elif endpoint == "ask":
            assert recovered.json()["selection"] == {"kind": "students", "ids": [sid]}
        else:
            assert recovered.json()["traces"][0]["y"] == [1]


@pytest.mark.asyncio
async def test_grading_manual_transport(monkeypatch):
    from backend.tests.test_grading_source_readiness import _seed_legacy_structured_case
    from backend.services import grading_runs
    from backend.db import grading_repository as grades, provider_repository
    from backend.llm.registry import ExpertRegistry

    seeded = _seed_legacy_structured_case(question_count=1)
    task, owner = seeded["assignment_id"], seeded["owner_id"]
    posts = []
    reject = True

    def upstream(req):
        body = json.loads(req.content)
        posts.append(body)
        if reject:
            return rejected()
        return response(json.dumps({"comment": "The answer earns full credit.", "confidence": 0.95,
            "part_decisions": [{"part_id": "p1", "target_quote": "part:p1", "student_quote": "student:1",
                "relevance": "complete", "method": "reference", "progress": "The cited answer establishes the goal."}]}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        registry = Routes(client)
        keys = {}
        routes = {}
        for key, provider in registry.routes.items():
            saved = provider_repository.upsert_provider_config(owner, ProviderConfig(
                provider_type="openai", api_key="synthetic-key", model="test-" + key,
                base_url="https://api.openai.com/v1"), master_key="test-suite-provider-master-key-0123456789abcdef")
            keys[key] = saved.id
            routes[saved.id] = provider
        registry.routes = routes
        registry.select = lambda *a, **kw: ExpertRegistry.select(registry, *a, **kw)
        registry.is_shared = lambda _: False
        monkeypatch.setattr(grading_runs, "_registry_for", lambda _: registry)
        monkeypatch.setattr(grading_runs.settings, "e2e_fake_provider", False)
        setup = workflows.get_live_workflow(task, owner_id=owner).grading_setup
        workflows.update_workflow(task, owner_id=owner, grading_setup={**setup,
            "selected_provider_ids": [keys["luna"]], "primary_provider_id": keys["luna"]})
        first_prompts = []
        for i, key in enumerate(("luna", "luna", "terra", "high")):
            reject = key != "high"
            before = len(posts)
            req = dict(task_id=task, owner_id=owner, request_id=f"retry-{i}",
                expected_workflow_revision=workflows.get_live_workflow(task, owner_id=owner).workflow_revision)
            if i:
                req.update(retry_scope="failed_only", retry_provider_id=keys[key])
            job_id = task_facade.start_task_grading(**req)["job_id"]
            assert task_facade.start_task_grading(**req)["job_id"] == job_id
            await grading_runs.process_run(run_id=job_id, worker_id="wire-test")
            state = grades.get_run(job_id)
            assert state.status == ("partial_failed" if reject else "completed")
            assert len(posts) == before + 1
            first_prompts.append(posts[before])
        check_repeat(first_prompts)
        assert grades.list_results_for_run(job_id)[0].ai_score == 10


@pytest.mark.parametrize("who", ["teacher", "admin"])
def test_refresh_catalog_after_denial_reaches_the_same_endpoint(monkeypatch, admin, keys, who):
    from backend.tests.test_managed_shared_models import add, change
    from backend.tests.test_byok_connections import _teacher, TestClient, app

    requests = []

    def upstream(_, request):
        requests.append((request.method, str(request.url)))
        if len(requests) == 1:
            return httpx.Response(403, json={"error": "denied"})
        return httpx.Response(200, json={"data": [{"id": "gpt-5.2"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", upstream)
    if who == "admin":
        view, _ = admin
        connection, (key,) = add(admin)
        command = {"action": "refresh_models", "connection_id": connection, "key_id": key}
        failed = change(keys, command, view()["version"]).json()
        assert failed["catalog_status"] == "denied"
        ready = change(keys, command, view()["version"]).json()
        assert ready["catalog_status"] == "ready"
        assert view()["keys"][0]["catalog"][0]["id"] == "gpt-5.2"
    else:
        http = TestClient(app)
        headers = _teacher("fixture-owner")
        created = http.post("/experts/connections", headers=headers, json={
            "provider_type": "openai", "api_key": "synthetic-connection-key", "rpm": 6})
        assert created.status_code == 201, created.text
        ready = http.post("/experts/connections/" + created.json()["id"] + "/refresh", headers=headers)
        assert ready.json()["models"][0]["id"] == "gpt-5.2"
    assert requests == [("GET", "https://api.openai.com/v1/models")] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
async def test_model_check_again_uses_a_fresh_request(monkeypatch, image, scheduler):
    from backend.api import experts
    from backend.db.provider_repository import upsert_provider_config
    from backend.tests.test_recognition_recheck import source_file

    owner, _ = _seed_task()
    current = SimpleNamespace(id=owner)
    config = ProviderConfig(provider_type="openai", api_key="synthetic-key",
                            model="gpt-4.1", base_url="https://api.openai.com/v1")
    stored = upsert_provider_config(owner, config, master_key=experts.settings.provider_encryption_key)
    posts = []

    def upstream(req):
        posts.append(json.loads(req.content))
        return rejected() if len(posts) == 1 else response("42" if image else "OK")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        provider = SafeRelayProvider(config.model_copy(update={"wire_protocol": "openai_chat_completions"}))
        provider._safe_async_client = http
        registry = SimpleNamespace(get=lambda _: provider)
        if image:
            monkeypatch.setattr(experts, "make_image_challenge", lambda: (source_file()[0], "42"))
            monkeypatch.setattr(experts, "build_configured_provider", lambda *a, **kw: provider)
            probe = experts.verify_provider_image
            assert (await probe(stored.id, current, registry))["image_capability_status"] != "passed"
            with pytest.raises(HTTPException) as limited:
                await probe(stored.id, current, registry)
            assert limited.value.status_code == 429 and len(posts) == 1
            # Advance the test guard past the current cooldown.
            monkeypatch.setitem(experts._custom_probe_last_at, (owner, "verify_image"), 0)
            assert (await probe(stored.id, current, registry))["image_capability_status"] == "passed"
        else:
            with pytest.raises(HTTPException):
                await experts.verify_provider(stored.id, current, registry)
            assert (await experts.verify_provider(stored.id, current, registry))["verification_status"] == "verified"
        assert len(posts) == 2 and posts[0]["messages"] == posts[1]["messages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [False, True])
async def test_compatibility_analytics_retries_after_error(intent):
    from backend.tests.test_normalized_analytics import _client, _Registry, _seed_graded_assignment, _user, _Provider

    owner = _user("teacher", "fixture")
    seeded = _seed_graded_assignment(owner)
    posts = []

    def upstream(req):
        posts.append(json.loads(req.content))
        if len(posts) == 1:
            return rejected()
        return response(json.dumps(_Provider().outputs["intent" if intent else "mistakes"]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        caller = _client(owner, _Registry(relay(http, "fixture-luna", "medium")))
        root = f"/analytics/{seeded['task_id']}"

        def run():
            if intent:
                return caller.post(root + "/filter-intent", json={"question": "Sort by score", "surface": "student_analysis"})
            return caller.get(root + "/per_question/Q1")

        first = run()
        assert len(posts) == 1
        assert first.status_code != 200 or not first.json().get("common_mistakes_md")
        next_result = run().json()
        assert len(posts) == 2 and posts[0]["messages"] == posts[1]["messages"]
        assert next_result["recognized" if intent else "common_mistakes_md"]


def test_ocr_credential_recheck_only_exchanges_tokens(monkeypatch):
    from backend.tests.test_baidu_unlimited_ocr_credentials import _add_teacher, _headers, app, TestClient

    calls = []

    async def upstream(_, request):
        calls.append((request.method, request.url.path))
        if len(calls) == 1:
            return httpx.Response(401, json={"error": "invalid_client"})
        return httpx.Response(200, json={"access_token": "fixture", "expires_in": 3600})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", upstream)
    _add_teacher("ocr-owner")
    http = TestClient(app, headers=_headers("ocr-owner"))
    root = "/ocr/providers/baidu-unlimited-ocr"
    stored = http.put(root, json={"api_key": "api-redacted-ak", "secret_key": "api-redacted-sk"}).json()
    path = root + "/" + stored["credential_id"] + "/verify"
    assert http.post(path).status_code >= 400
    assert http.post(path).json()["status"] == "credentials_verified"
    assert calls == [("POST", "/oauth/2.0/token")] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["material", "ai"])
async def test_auxiliary_text_recovery(monkeypatch, kind):
    owner, task = _seed_task(with_question=True)
    posts = []

    def upstream(req):
        posts.append(json.loads(req.content))
        if len(posts) == 1:
            return rejected()
        if kind == "material" and len(posts) == 2:
            return response('{"candidates":[]}')
        candidate = {"q_id": "q1", "target": "reference_answer", "text_value": "Correct answer."}
        if kind == "ai":
            candidate["target_id"] = "q1:reference_answer"
        return response(json.dumps({"candidates": [candidate]}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        routes = Routes(http)
        monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: routes)
        args = dict(task_id=task, current=SimpleNamespace(id=owner), registry=routes)
        if kind == "material":
            source = await api.preflight_material_import(**args,
                file=UploadFile(file=io.BytesIO(b"1. Correct answer."), filename="answer.txt"),
                library_material_id=None, targets='["reference_answer"]', structure_mode="organized",
                extraction_hint="", recognition_provider_id="luna", save_to_library=False)
            assert not posts and source["status"] == "ready"
        args["background_tasks"] = _BackgroundTasks()
        count = 3 if kind == "material" else 2
        for i in range(count):
            if kind == "material":
                request = api.StartMaterialImportRequest(source_token=source["source_token"])
                submit, worker = api.start_material_import, api.run_durable_material_import
            else:
                request = api.ConfirmAICompletionRequest(target_ids=["q1:reference_answer"],
                    expected_workflow_revision=workflows.get_live_workflow(task, owner_id=owner).workflow_revision)
                submit, worker = api.confirm_ai_completion, api.run_durable_ai_completion
            if i == 0:
                # A duplicate may see the first request before publication, either
                # on lookup or while contending for the same insert.
                preparing = SimpleNamespace(id="publishing", status="preparing", expires_at=None,
                    operation_type="material_import" if kind == "material" else "ai_completion")
                with monkeypatch.context() as race:
                    race.setattr(workflows, "create_operation", lambda **_: (preparing, False))
                    assert (await submit(**args, request=request))["status"] == "already_running"
                    race.setattr(task_facade, "find_task_operation", lambda **_: preparing)
                    assert (await submit(**args, request=request))["status"] == "already_running"
                assert not posts
            result = await submit(**args, request=request)
            assert isinstance(result, dict), result.body
            assert result["status"] == "started"
            assert (await submit(**args, request=request))["status"] == "already_running"
            await worker(_claim(owner, result["job_id"], "auxiliary"))
            job = workflows.get_operation(result["job_id"], owner_id=owner)
            assert job.status == ("error" if i < count - 1 else "ready" if kind == "material" else "done"), job.error_code
        assert len(posts) == count and all(p["messages"] == posts[0]["messages"] for p in posts)
        if kind == "material":
            assert job.payload["candidates"][0]["text_value"] == "Correct answer."
        else:
            assert task_facade.assignment_repository.list_questions(task, teacher_id=owner)[0].reference_answer == "Correct answer."


@pytest.mark.asyncio
async def test_text_only_knowledge_retry_never_resolves_an_implicit_model(monkeypatch):
    from backend.api import knowledge
    from backend.tests.test_knowledge_ingestion import owner, ingest_document, KnowledgeIngestionWorker, repo

    def forbidden(*_):
        raise AssertionError("A failed local read cannot authorize sending this page to a model.")

    monkeypatch.setattr(task_facade, "_registry_for_owner", forbidden)
    who = owner()
    doc = await ingest_document(owner_id=who, original_name="book.pdf", content=pdf([None]), native_only=True)
    worker = KnowledgeIngestionWorker(registry_factory=forbidden)
    await worker.run_once(doc.ingestion_summary["id"])
    summary = repo.manifest(doc.id, who)["summary"]
    assert summary["native_only"] and summary["failed_pages"] == 1
    retry = await knowledge.retry_document(doc.id, recognition_route_id=None,
        expected_ingestion_id=summary["id"], current=SimpleNamespace(id=who))
    await worker.run_once(retry["id"])
    retried = repo.manifest(doc.id, who)
    assert retried["summary"]["native_only"]
    assert retried["pages"][0]["error_code"] == "visual_capability_unavailable", retried["pages"]
    posts = []

    def upstream(req):
        posts.append(json.loads(req.content))
        return response("Recovered page.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        routes = Routes(http)
        monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: routes)
        selected = await knowledge.retry_document(doc.id, recognition_route_id="high",
            expected_ingestion_id=retry["id"], current=SimpleNamespace(id=who))
        await KnowledgeIngestionWorker(registry_factory=lambda _: routes).run_once(selected["id"])
        assert [(p["model"], p["reasoning_effort"]) for p in posts] == [("fixture-terra", "high")]
        assert repo.manifest(doc.id, who)["summary"]["coverage_complete"]


@pytest.mark.asyncio
async def test_same_file_library_upload_repairs_failed_version_only_on_manual_upload(monkeypatch, scheduler):
    from backend.tests.test_knowledge_ingestion import owner, ingest_document, KnowledgeIngestionWorker, repo, list_chunks
    who, posts = owner(), []

    def upstream(req):
        posts.append(json.loads(req.content))
        return rejected() if len(posts) < 3 else response("Recovered library page")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        routes = Routes(http)
        worker = KnowledgeIngestionWorker(registry_factory=lambda _: routes)
        args = dict(owner_id=who, original_name="scan.pdf", content=pdf([None]), registry=routes)
        for i, key in enumerate(["luna", "luna", "high"]):
            doc = await ingest_document(**args, recognition_route_id=key, retry_incomplete=True)
            active = doc.ingestion_summary["id"]
            await worker.run_once(active)
            saved = await ingest_document(**args, recognition_route_id=key)
            assert saved.id == doc.id and saved.ingestion_summary["id"] == active
            assert len(posts) == i+1
        assert repo.manifest(doc.id, who)["summary"]["coverage_complete"]
        assert list_chunks([doc.id])[0].content == "Recovered library page"
        assert (await ingest_document(**args, recognition_route_id="luna", retry_incomplete=True)).ingestion_summary["id"] == active
        assert [p["model"] for p in posts] == ["fixture-luna", "fixture-luna", "fixture-terra"]
        assert all(p["messages"] == posts[0]["messages"] for p in posts)


@pytest.mark.asyncio
async def test_legacy_history_after_cooldown_retries_original_request(history_client, monkeypatch):
    from backend.llm.registry import get_scoped_expert_registry
    from backend.services import model_quota
    from datetime import timedelta

    caller, fixture = history_client
    posts = []

    def upstream(req):
        posts.append(json.loads(req.content))
        return rejected() if len(posts) == 1 else response(json.dumps(fixture.output))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        provider = relay(http, "fixture-luna", "medium")
        caller.app.dependency_overrides[get_scoped_expert_registry] = lambda: SimpleNamespace(pick_default=lambda: provider)

        def query():
            return caller.post("/tasks/query/interpret", json={"query": "先把那些需要我接手的摆到前面"}).json()

        assert query()["source"] == "deterministic" and len(posts) == 1
        assert query()["source"] == "deterministic" and len(posts) == 1
        later = model_quota.utc_now() + timedelta(minutes=2)
        monkeypatch.setattr(model_quota, "utc_now", lambda: later)
        assert query()["filters"]["needs_attention"] is True
        assert len(posts) == 2 and posts[0]["messages"] == posts[1]["messages"]


@pytest.mark.asyncio
async def test_resume_skips_an_uncertain_call_until_explicit_retry(monkeypatch, scheduler):
    from backend.api import knowledge
    from backend.tests.test_knowledge_ingestion import queued, repo, KnowledgeIngestionWorker

    owner, doc, job_id = queued(pdf([None, None]))
    original = repo.claim_next(job_id=job_id)
    repo.initialize(original, 2)
    page = repo.next_pages(original)[0]
    repo.prepare_page(original, page.id, batch_extra_remaining=0)
    repo.finish_page(original, page.id, text="", state="failed", evidence={"error_code": "provider_submit_uncertain"})
    repo.release(original, status="paused", error="provider_submit_uncertain")
    posts = []

    def upstream(req):
        posts.append(json.loads(req.content))
        return response("Verified page content.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as http:
        routes = Routes(http)
        monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: routes)
        current = SimpleNamespace(id=owner)
        worker = KnowledgeIngestionWorker(registry_factory=lambda _: routes)
        request = knowledge.ResumeDocumentRequest(expected_ingestion_id=job_id, recognition_route_id="luna")
        resumed = await knowledge.resume_document(doc, request, current)
        await worker.run_once(resumed["id"])
        pages = repo.manifest(doc, owner)["pages"]
        assert pages[0]["error_code"] == "provider_submit_uncertain"
        assert pages[1]["state"] in repo.GOOD_PAGES
        assert [p["model"] for p in posts] == ["fixture-luna"]
        authorized = await knowledge.retry_document(doc, current=current, expected_ingestion_id=resumed["id"],
                                                    recognition_route_id="terra")
        await worker.run_once(authorized["id"])
        assert [p["model"] for p in posts] == ["fixture-luna", "fixture-terra"]
        assert repo.manifest(doc, owner)["summary"]["coverage_complete"]
