from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Lock, local
from types import SimpleNamespace

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import event, select, update

from backend.agents.ingest_agent import AICompletionCandidateOutput
from backend.agents import incremental_question_preparation as incremental
from backend.api import task_preparation
from backend.db import assignment_repository, file_repository, workflow_repository
from backend.db.session import get_engine, session_scope
from backend.domain.errors import DomainError, LeaseLost, VersionConflict
from backend.llm.providers import ProviderRequestError
from backend.models import QuestionScorePolicy
from backend.services import task_facade
from backend.services import question_preparation_artifacts as preparation_artifacts
from backend.services.question_structure import build_major_question_structure
from backend.storage import get_storage
from backend.storage.local import LocalStorage
from backend.tests.test_task_background_workflows import (
    _BackgroundTasks,
    _Registry,
    _seed_task,
)


class _RecoveryRegistry(_Registry):
    class Provider:
        provider_id = "test-provider"
        supports_vision = False
        async def ainvoke(self, messages):
            from backend.llm.providers import LLMResponse
            from backend.tests.part_rubric_fixtures import definition_for
            context = json.loads(messages[-1].content)
            assert "criterion" in context and "max_score" in context
            return LLMResponse(content=json.dumps(definition_for(context)), model="test-model", provider="test", duration_ms=1)
    provider = Provider()

    def __init__(self, model: str = "test-model") -> None:
        self.model = model

    def pick_vision(self, preferred=None):
        del preferred
        return None

    def list_configs(self):
        return [{
            "provider_id": "test-provider",
            "provider_type": "openai",
            "model": self.model,
            "enabled": True,
            "scope": "test",
        }]


class _RecoveryRegistryWithReplacement(_RecoveryRegistry):
    replacement = _RecoveryRegistry.Provider()
    replacement.provider_id = "replacement-byok"

    def get(self, provider_id):
        return self.replacement if provider_id == self.replacement.provider_id else super().get(provider_id)

    def list_configs(self):
        return [*super().list_configs(), {
            "provider_id": self.replacement.provider_id,
            "provider_type": "openai",
            "model": "replacement-model",
            "enabled": True,
            "scope": "owner",
        }]


@pytest.mark.asyncio
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("edited_after_stop", [False, True])
async def test_manually_paused_question_preparation_can_continue_with_saved_sources(monkeypatch, running, edited_after_stop):
    from backend.services.task_execution import stop_task_run
    owner, task = _seed_task()
    _, queued, _ = await _queue_question_preparation(owner, task, source_text="1. First.\n2. Second.")
    if running:
        _claim(owner, queued["job_id"], "before-stop")
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    stop_task_run(task_id=task, owner_id=owner, job_id=queued["job_id"], expected_revision=workflow.workflow_revision)
    if edited_after_stop:
        workflow_repository.update_workflow(task, owner_id=owner, question_recognition_provider_id="changed-provider")
    paused = task_facade.get_task(task_id=task, owner_id=owner)
    assert paused["status"] == "problems_paused"
    retry = await task_preparation.retry_question_preparation(task_id=task, job_id=queued["job_id"],
        request=task_preparation.RetryQuestionPreparationRequest(expected_workflow_revision=paused["workflow_revision"],
            use_current_configuration=True, acknowledge_possible_duplicate_call=True),
        background_tasks=_BackgroundTasks(), current=SimpleNamespace(id=owner), registry=_RecoveryRegistry())
    if edited_after_stop:
        assert retry.status_code == 409
        assert json.loads(retry.body)["error"]["code"] == "stale_revision"
        return
    assert isinstance(retry, dict), getattr(retry, "body", retry)
    assert retry["status"] == "started"
    resumed = workflow_repository.get_operation(retry["job_id"], owner_id=owner)
    assert resumed.payload["acknowledged_restart_from"]
    calls = []
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _owner: _RecoveryRegistry())
    _install_incremental_preparer(monkeypatch, calls,
        question_count=2, record_base_provider_calls=True)
    await task_preparation.run_durable_question_preparation(_claim(owner, retry["job_id"], "continued"))
    assert task_facade.get_task(task_id=task, owner_id=owner)["status"] == "problems_ready"
    assert calls == ["questions_extracted", "q1", "q2"]


@pytest.mark.asyncio
async def test_question_restart_owns_status_and_progress_after_an_old_grading_failure():
    from backend.db import grading_repository

    owner, task = _seed_task()
    old, _ = workflow_repository.create_operation(
        assignment_id=task, owner_id=owner, operation_type="submission_recognition", input_hash="a" * 64,
    )
    workflow_repository.update_operation(old.id, owner_id=owner, expected_attempt=old.attempt,
                                         status="done", progress={"job_id": old.id, "phase": "done"})
    run = grading_repository.create_run(task, teacher_id=owner, total_submissions=0)
    grading_repository.claim_lease(run.id, worker_id="worker", lease_seconds=60)
    grading_repository.mark_failed(run.id, worker_id="worker", error_message="provider_timeout")
    workflow_repository.update_workflow(task, owner_id=owner, bump_revision=False,
        presentation_status="error", grading_job_id=run.id, last_failed_job_id=run.id, parse_job_id=old.id)
    assert task_facade.get_task(task_id=task, owner_id=owner)["error"] == "provider_timeout"
    _, queued, _ = await _queue_question_preparation(owner, task)
    state = await task_facade.async_task_state(task_id=task, owner_id=owner)
    assert state["status"] == "extracting_problems" and state["error"] is None
    assert state["active_job_id"] == queued["job_id"] and not state["needs_attention"]
    assert task_facade.task_results(task_id=task, owner_id=owner) == {"status": "extracting_problems", "task_id": task}
    task_facade._fail_operation(task, owner, queued["job_id"], 1, "question_targets_incomplete",
        operation_progress={"phase": "error", "error_detail": "question_targets_incomplete"})
    state = await task_facade.async_task_state(task_id=task, owner_id=owner)
    assert state["last_failed_job_id"] == queued["job_id"] == state["progress"]["job_id"]
    assert state["error"] == "question_targets_incomplete"
    assert task_facade.task_results(task_id=task, owner_id=owner).get("error") != "provider_timeout"
    assert grading_repository.get_run(run.id, actor_id=owner).error_message == "provider_timeout"


@pytest.mark.asyncio
async def test_changed_model_retry_keeps_verified_question_units(monkeypatch):
    owner, task = _seed_task()
    _, response, _ = await _queue_question_preparation(owner, task, source_text="1. First.\n2. Second.")
    calls = []
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _owner: _RecoveryRegistry())
    _install_incremental_preparer(monkeypatch, calls,
        question_count=2, known_failure_question="q2", record_base_provider_calls=True)
    await task_preparation.run_durable_question_preparation(_claim(owner, response["job_id"], "first"))
    workflow = workflow_repository.get_workflow(task, owner_id=owner)
    changed = _RecoveryRegistry("different-model")
    retry = await task_preparation.retry_question_preparation(task_id=task, job_id=response["job_id"],
        request=task_preparation.RetryQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision,
            use_current_configuration=True), background_tasks=_BackgroundTasks(), current=SimpleNamespace(id=owner), registry=changed)
    assert retry["job_id"] != response["job_id"]
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _owner: changed)
    _install_incremental_preparer(monkeypatch, calls,
        question_count=2, record_base_provider_calls=True)
    await task_preparation.run_durable_question_preparation(_claim(owner, retry["job_id"], "changed-model"))
    final = workflow_repository.get_operation(retry["job_id"], owner_id=owner)
    assert final.status == "done", final.error_code
    assert calls == ["questions_extracted", "q1", "q2", "q2"]
    assert final.checkpoint["retry_origin_copied"] == response["job_id"]


def _questions(count: int = 2) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    for index in range(1, count + 1):
        q_id = f"q{index}"
        stem = (
            "(a) Explain A.\n(b) Explain B."
            if index == 1
            else f"Solve major question {index}."
        )
        problem = {
            "q_id": q_id,
            "number": str(index),
            "type": "concept",
            "stem": stem,
            "criterion": "",
            "max_score": 10,
            "max_score_source": "uniform",
            "max_score_review_status": "confirmed",
        }
        problem["question_structure"] = build_major_question_structure(
            problem,
            major_order=index - 1,
            structure_source="deterministic",
            review_status="confirmed",
        ).model_dump(mode="json")
        rows[q_id] = problem
    return rows


def _candidates(q_id: str) -> list[AICompletionCandidateOutput]:
    if q_id == "q1":
        criterion = "(a) 4 points\n(b) 6 points"
        answer = "(a) Explanation A.\n(b) Explanation B."
    else:
        criterion = "Correct method and result: 100%"
        answer = f"Complete answer for {q_id}."
    return [
        AICompletionCandidateOutput(
            target_id=f"{q_id}:criterion",
            q_id=q_id,
            target="criterion",
            text_value=criterion,
        ),
        AICompletionCandidateOutput(
            target_id=f"{q_id}:reference_answer",
            q_id=q_id,
            target="reference_answer",
            text_value=answer,
        ),
    ]


async def _queue_question_preparation(
    owner_id: str,
    task_id: str,
    *,
    source_text: str = "1. (a) Explain A. (b) Explain B.",
    registry: _RecoveryRegistry | None = None,
    generation_language: str | None = None,
    follow_through_strictness: int = 50,
):
    registry = registry or _RecoveryRegistry()
    source = await task_preparation.preflight_problem_source(
        task_id=task_id,
        file=None,
        library_material_id=None,
        stored_file_id=None,
        inline_text=source_text,
        structure_mode="organized",
        role="problem",
        extraction_hint="",
        save_to_library=False,
        recognition_provider_id="test-provider",
        current=SimpleNamespace(id=owner_id),
        registry=registry,
    )
    background = _BackgroundTasks()
    response = await task_preparation._start_question_preparation(
        task_id=task_id,
        request=task_preparation.StartQuestionPreparationRequest(
            generation_language=generation_language,
            source_tokens=[source["source_token"]],
            expected_workflow_revision=0,
            score_policy=QuestionScorePolicy(
                mode="uniform",
                uniform_max_score=10,
                follow_through_strictness=follow_through_strictness,
            ),
            recognition_provider_id="test-provider",
        ),
        background_tasks=background,
        current=SimpleNamespace(id=owner_id),
        registry=registry,
        allow_prepared_source_reuse=False,
    )
    return source, response, background


def _claim(owner_id: str, operation_id: str, worker_id: str):
    from backend.services.workflow_worker import LeasedOperation

    claimed = workflow_repository.claim_operation(
        operation_id,
        owner_id=owner_id,
        worker_id=worker_id,
        lease_seconds=60,
    )
    return LeasedOperation(
        claimed,
        worker_id=worker_id,
        lease_seconds=60,
    )


def _expire_lease(operation_id: str) -> None:
    with session_scope() as session:
        session.execute(
            update(workflow_repository.WorkflowOperationRecord)
            .where(
                workflow_repository.WorkflowOperationRecord.id == operation_id
            )
            .values(lease_expires_at=time.time() - 1)
        )


def _publish_atomic_for_test(
    *,
    owner_id: str,
    task_id: str,
    input_hash: str,
    expected_revision: int = 0,
    retry_id: str | None = None,
    retry_attempt: int | None = None,
):
    return task_facade.publish_checkpointed_operation_atomic(
        task_id=task_id,
        owner_id=owner_id,
        operation_type="question_preparation",
        input_hash=input_hash,
        expected_workflow_revision=expected_revision,
        operation_payload={
            "base_workflow_revision": expected_revision,
            "input_marker": input_hash[:8],
        },
        initial_checkpoint_stage="sources_validated",
        initial_checkpoint={"stage": "sources_validated"},
        artifact_refs=[],
        workflow_changes={
            "active_operation": "question_preparation",
            "presentation_status": "extracting_problems",
            "error_code": None,
        },
        workflow_job_id_fields=("active_job_id", "extract_job_id"),
        retry_observed_operation_id=retry_id,
        retry_observed_attempt=retry_attempt,
    )


@contextmanager
def _force_two_publishers_to_reach_sqlite_write_gate():
    engine = get_engine()
    assert engine.dialect.name == "sqlite"
    operation_updates = Barrier(2)
    per_thread = local()
    hit_lock = Lock()
    hits = {"operation_gate": 0}

    def before_cursor_execute(
        _conn,
        _cursor,
        statement,
        _parameters,
        _context,
        _executemany,
    ):
        if not hasattr(per_thread, "seen"):
            per_thread.seen = set()
        sql = " ".join(statement.lower().split())
        if (
            not sql.startswith("update workflow_operations")
            or "set updated_at=workflow_operations.updated_at" not in sql
            or "operation_gate" in per_thread.seen
        ):
            return
        per_thread.seen.add("operation_gate")
        with hit_lock:
            hits["operation_gate"] += 1
        operation_updates.wait(timeout=10)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield hits
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)


def _run_publish_pair(first_call, second_call):
    start = Barrier(2)

    def invoke(call):
        start.wait(timeout=10)
        try:
            operation, published, revision = call()
            return {
                "kind": "ok",
                "id": operation.id,
                "published": published,
                "revision": revision,
                "attempt": operation.attempt,
                "status": operation.status,
                "error_code": operation.error_code,
            }
        except DomainError as exc:
            return {"kind": "domain_error", "code": exc.code}
        except Exception as exc:
            return {
                "kind": "unexpected",
                "type": type(exc).__name__,
                "message": str(exc),
            }

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (
            pool.submit(invoke, first_call),
            pool.submit(invoke, second_call),
        )
        return [future.result(timeout=20) for future in futures]


_REAL_INCREMENTAL_BEGIN = incremental.IncrementalQuestionPreparation.begin
_REAL_INCREMENTAL_FINISH = incremental.IncrementalQuestionPreparation.finish


def _install_incremental_preparer(
    monkeypatch, provider_calls, *, question_count,
    cancel_after_question=None, cancel_after_question_started=None,
    cancel_after_extraction_started=False, known_failure_question=None,
    failure_questions=None, record_base_provider_calls=False, generation_languages=None,
    generation_routes=None,
):
    """Fake only model boundaries; exercise real incremental artifacts and fences."""
    stopped = False
    identities = {}
    failures = set(failure_questions or ([known_failure_question] if known_failure_question else []))

    async def begin(self, key):
        if stopped:
            raise asyncio.CancelledError
        await _REAL_INCREMENTAL_BEGIN(self, key)

    async def extract(*_args, **_kwargs):
        nonlocal stopped
        if cancel_after_extraction_started:
            stopped = True
            raise asyncio.CancelledError
        if record_base_provider_calls:
            provider_calls.append("questions_extracted")
        return _questions(question_count)

    async def generate(data, targets, _multi_sample, provider, **_kwargs):
        nonlocal stopped
        if generation_languages is not None:
            generation_languages.append(_kwargs.get("generation_language"))
        row = data["q1"]
        q_id = "q" + row["number"]
        if generation_routes is not None:
            generation_routes.append((q_id, provider.provider_id))
        identity = incremental._base_identity({key: value for key, value in row.items() if key != "teacher_subpart_points"})
        identities[identity] = q_id
        if q_id == cancel_after_question_started:
            stopped = True
            raise asyncio.CancelledError
        provider_calls.append(q_id)
        if q_id in failures:
            raise ProviderRequestError("provider_rate_limited", status_code=429)
        requested = {target["target"] for target in targets}
        from backend.tests.part_rubric_fixtures import freeze_reply
        return freeze_reply(row, [candidate.model_copy(update={"q_id":"q1", "target_id":"q1:"+candidate.target})
                for candidate in _candidates(q_id) if candidate.target in requested])

    async def finish(self, key, rows=None, error=None, **kwargs):
        nonlocal stopped
        await _REAL_INCREMENTAL_FINISH(self, key, rows, error, **kwargs)
        if (cancel_after_question is not None and key.startswith("generation:") and error is None
                and identities.get(key.split(":", 1)[1]) == cancel_after_question):
            stopped = True
            raise asyncio.CancelledError

    monkeypatch.setattr(incremental, "_major_question_generation_concurrency", lambda _: 1)
    monkeypatch.setattr(incremental, "_extract_problems_call", extract)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", generate)
    monkeypatch.setattr(incremental.IncrementalQuestionPreparation, "begin", begin)
    monkeypatch.setattr(incremental.IncrementalQuestionPreparation, "finish", finish)


def _generated_artifacts(operation):
    """Current field artifacts grouped by original displayed question number."""
    from backend.services.question_preparation_artifacts import read_base_preparation_artifact, QUESTIONS_EXTRACTED_STAGE
    result = {}
    for key, file_id in (operation.checkpoint.get("incremental_unit_artifacts") or {}).items():
        if not key.startswith("generated:"):
            continue
        envelope = read_base_preparation_artifact(file_id, stage=QUESTIONS_EXTRACTED_STAGE,
            owner_id=operation.owner_id, task_id=operation.assignment_id, operation_id=operation.id,
            attempt=operation.checkpoint["artifact_attempts"][file_id], input_hash=operation.input_hash,
            provider_record_id=operation.payload["recognition_provider_id"])
        row = envelope.payload.problem_data["q1"]
        result.setdefault("q" + row["number"], {})[key.rsplit(":", 1)[1]] = file_id
    return result


def _completed_questions(operation):
    return sorted(q_id for q_id, fields in _generated_artifacts(operation).items()
                  if {"criterion", "reference_answer"} <= set(fields))


@pytest.mark.asyncio
async def test_start_publishes_only_to_durable_worker_and_commits_verified_field_artifacts(
    monkeypatch,
):
    owner_id, task_id = _seed_task()
    source, response, background = await _queue_question_preparation(
        owner_id,
        task_id,
    )

    operation = workflow_repository.get_operation(
        response["job_id"], owner_id=owner_id
    )
    assert response["status"] == "started"
    assert background.calls == []
    assert operation.status == "pending"
    assert operation.checkpoint_stage == "sources_validated"
    assert operation.payload["source_tokens"] == [source["source_token"]]
    assert "text" not in operation.payload
    assert "provider" not in operation.payload
    assert "key" not in operation.payload

    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch, provider_calls, question_count=1)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, operation.id, "worker-one")
    )

    completed = workflow_repository.get_operation(operation.id, owner_id=owner_id)
    questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
    assert provider_calls == ["q1"]
    assert completed.status == "done"
    assert completed.checkpoint_stage == "question_packages_committed"
    assert completed.checkpoint["stage"] == "question_packages_committed"
    assert _completed_questions(completed) == ["q1"]
    assert [(item.q_id, item.max_score) for item in questions] == [("q1", 10)]
    assert _completed_questions(completed) == ["q1"]
    assert set(_generated_artifacts(completed)["q1"]) == {"criterion", "reference_answer"}


@pytest.mark.asyncio
async def test_restart_reuses_q1_artifact_and_calls_only_unfinished_q2(monkeypatch):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
        source_text="1. (a) A (b) B.\n2. Solve C.",
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=2,
            cancel_after_question="q1",
        )
    first = _claim(owner_id, response["job_id"], "worker-old")
    with pytest.raises(asyncio.CancelledError):
        await task_preparation.run_durable_question_preparation(first)

    after_crash = workflow_repository.get_operation(
        response["job_id"], owner_id=owner_id
    )
    assert after_crash.status == "running"
    assert _completed_questions(after_crash) == ["q1"]
    assert provider_calls == ["q1"]

    _expire_lease(after_crash.id)
    _install_incremental_preparer(monkeypatch, provider_calls, question_count=2)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, after_crash.id, "worker-new")
    )

    completed = workflow_repository.get_operation(after_crash.id, owner_id=owner_id)
    assert provider_calls == ["q1", "q2"]
    assert completed.status == "done"
    assert _completed_questions(completed) == ["q1", "q2"]
    questions = assignment_repository.list_questions(task_id, teacher_id=owner_id)
    assert [question.q_id for question in questions] == ["q1", "q2"]
    with pytest.raises(LeaseLost):
        task_facade._fail_operation(
            task_id,
            owner_id,
            first.operation_id,
            first.attempt,
            "workflow_failed",
            expected_lease_token=first.lease_token,
        )


@pytest.mark.asyncio
async def test_inflight_base_without_artifact_is_not_replayed(monkeypatch):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=1,
            cancel_after_extraction_started=True,
        )
    first = _claim(owner_id, response["job_id"], "worker-old")
    with pytest.raises(asyncio.CancelledError):
        await task_preparation.run_durable_question_preparation(first)

    _expire_lease(first.operation_id)
    provider_was_replayed = False

    async def forbidden_prepare(*args, **kwargs):
        nonlocal provider_was_replayed
        provider_was_replayed = True
        raise AssertionError("provider must not be replayed")

    monkeypatch.setattr(incremental, "_extract_problems_call", forbidden_prepare)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", forbidden_prepare)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, first.operation_id, "worker-new")
    )

    failed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    assert provider_was_replayed is False
    assert failed.status == "error"
    assert failed.error_code == "provider_submit_uncertain"
    assert workflow.last_failed_job_id == failed.id
    assert task_facade._operation_is_retryable(failed) is False
    retry = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=failed.id,
        request=task_preparation.RetryQuestionPreparationRequest(
            recognition_provider_id="test-provider",
            expected_workflow_revision=workflow.workflow_revision,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )
    assert retry["status"] == "started"
    assert retry["job_id"] != failed.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_code",
    ["provider_rate_limited", "provider_submit_uncertain"],
)
async def test_same_hash_failed_start_returns_failure_without_republishing(
    monkeypatch,
    error_code,
):
    owner_id, task_id = _seed_task()
    source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    first = _claim(owner_id, response["job_id"], "worker-failed")
    assert task_facade._fail_operation(
        task_id,
        owner_id,
        first.operation_id,
        first.attempt,
        error_code,
        expected_lease_token=first.lease_token,
    )

    def forbidden_publish(**_kwargs):
        raise AssertionError("an exact failed start must not publish another attempt")

    monkeypatch.setattr(
        task_facade,
        "publish_checkpointed_operation_atomic",
        forbidden_publish,
    )
    replay = await task_preparation._start_question_preparation(
        task_id=task_id,
        request=task_preparation.StartQuestionPreparationRequest(
            source_tokens=[source["source_token"]],
            expected_workflow_revision=0,
            score_policy=QuestionScorePolicy(
                mode="uniform",
                uniform_max_score=10,
            ),
            recognition_provider_id="test-provider",
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
        allow_prepared_source_reuse=False,
    )

    persisted = workflow_repository.get_operation(
        first.operation_id,
        owner_id=owner_id,
    )
    with session_scope() as session:
        operation_ids = session.scalars(
            select(workflow_repository.WorkflowOperationRecord.id).where(
                workflow_repository.WorkflowOperationRecord.assignment_id
                == task_id,
                workflow_repository.WorkflowOperationRecord.operation_type
                == "question_preparation",
            )
        ).all()
    assert replay.status_code == 409
    assert json.loads(replay.body)["error"]["code"] == error_code
    assert operation_ids == [first.operation_id]
    assert persisted.status == "error"
    assert persisted.error_code == error_code
    assert persisted.attempt == first.attempt


@pytest.mark.asyncio
async def test_inflight_major_question_without_artifact_is_not_replayed(
    monkeypatch,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=1,
            cancel_after_question_started="q1",
        )
    first = _claim(owner_id, response["job_id"], "worker-old")
    with pytest.raises(asyncio.CancelledError):
        await task_preparation.run_durable_question_preparation(first)

    crashed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert len(crashed.checkpoint["incremental_inflight_units"]) == 1
    assert crashed.checkpoint["incremental_inflight_units"][0].startswith("generation:")
    assert provider_calls == []
    _expire_lease(first.operation_id)

    async def forbidden_prepare(*args, **kwargs):
        raise AssertionError("an uncertain major question must not be replayed")

    monkeypatch.setattr(incremental, "_extract_problems_call", forbidden_prepare)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", forbidden_prepare)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, first.operation_id, "worker-new")
    )
    failed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert failed.status == "error"
    assert failed.error_code == "provider_submit_uncertain"


@pytest.mark.asyncio
async def test_frozen_prepared_source_text_tamper_fails_before_provider(
    monkeypatch,
):
    owner_id, task_id = _seed_task()
    source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    source_operation = workflow_repository.get_operation(
        source["source_token"],
        owner_id=owner_id,
    )
    tampered_payload = dict(source_operation.payload)
    tampered_payload["text"] = f'{tampered_payload["text"]}\nchanged'
    with session_scope() as session:
        session.execute(
            update(workflow_repository.WorkflowOperationRecord)
            .where(
                workflow_repository.WorkflowOperationRecord.id
                == source_operation.id
            )
            .values(payload=tampered_payload)
        )

    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )

    async def forbidden_prepare(*args, **kwargs):
        raise AssertionError("tampered source must fail before provider use")

    monkeypatch.setattr(incremental, "_extract_problems_call", forbidden_prepare)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", forbidden_prepare)
    operation = _claim(owner_id, response["job_id"], "worker-one")
    await task_preparation.run_durable_question_preparation(operation)
    failed = workflow_repository.get_operation(operation.operation_id, owner_id=owner_id)
    assert failed.status == "error"
    assert failed.error_code == "question_preparation_source_unavailable"


@pytest.mark.asyncio
async def test_same_provider_record_configuration_change_fails_closed(
    monkeypatch,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
        registry=_RecoveryRegistry(model="model-before"),
    )
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(model="model-after"),
    )

    async def forbidden_prepare(*args, **kwargs):
        raise AssertionError("changed provider configuration must not be used")

    monkeypatch.setattr(incremental, "_extract_problems_call", forbidden_prepare)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", forbidden_prepare)
    operation = _claim(owner_id, response["job_id"], "worker-one")
    await task_preparation.run_durable_question_preparation(operation)
    failed = workflow_repository.get_operation(operation.operation_id, owner_id=owner_id)
    assert failed.status == "error"
    assert failed.error_code == (
        "question_preparation_provider_configuration_changed"
    )


@pytest.mark.asyncio
async def test_final_artifact_saved_before_crash_commits_without_provider_replay(
    monkeypatch,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch, provider_calls, question_count=1)
    original_commit = task_facade._replace_draft_questions

    def crash_before_commit(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(task_facade, "_replace_draft_questions", crash_before_commit)
    first = _claim(owner_id, response["job_id"], "worker-old")
    with pytest.raises(asyncio.CancelledError):
        await task_preparation.run_durable_question_preparation(first)
    crashed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert crashed.checkpoint["questions_extracted_artifact_id"] in crashed.artifact_refs
    assert provider_calls == ["q1"]

    _expire_lease(first.operation_id)
    monkeypatch.setattr(task_facade, "_replace_draft_questions", original_commit)

    async def forbidden_prepare(*args, **kwargs):
        raise AssertionError("final artifact must bypass provider preparation")

    monkeypatch.setattr(incremental, "_extract_problems_call", forbidden_prepare)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", forbidden_prepare)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, first.operation_id, "worker-new")
    )
    completed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert completed.status == "done"
    assert provider_calls == ["q1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["worker", "manual", "tampered_hint", "tampered_options"])
async def test_orphan_field_artifact_is_discovered_without_provider_replay(monkeypatch, recovery):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(owner_id, task_id)
    provider_calls = []
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: _RecoveryRegistry())
    _install_incremental_preparer(monkeypatch, provider_calls, question_count=1)
    original_read = incremental.read_base_preparation_artifact
    orphan_ids = []

    def crash_after_last_field_saved(file_id, **kwargs):
        saved = original_read(file_id, **kwargs)
        # The second field from one completed provider response reached immutable
        # storage, but finish has not yet published its manifest pointer.
        if saved.payload.problem_data["q1"].get("ai_completion_provenance", {}).get("reference_answer"):
            orphan_ids.append(file_id)
            raise asyncio.CancelledError
        return saved

    monkeypatch.setattr(incremental, "read_base_preparation_artifact", crash_after_last_field_saved)
    first = _claim(owner_id, response["job_id"], "worker-old")
    with pytest.raises(asyncio.CancelledError):
        await task_preparation.run_durable_question_preparation(first)
    crashed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert len(orphan_ids) == 1 and orphan_ids[0] not in crashed.artifact_refs
    assert len(crashed.checkpoint["incremental_saving_units"]) == 1
    assert any(key.endswith(":reference_answer") for key in crashed.checkpoint["incremental_saving_units"])
    assert set(_generated_artifacts(crashed)["q1"]) == {"criterion"}
    assert provider_calls == ["q1"]
    monkeypatch.setattr(incremental, "read_base_preparation_artifact", original_read)

    async def forbidden_prepare(*args, **kwargs):
        raise AssertionError("persisted fields must bypass the provider")

    monkeypatch.setattr(incremental, "_extract_problems_call", forbidden_prepare)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", forbidden_prepare)
    if recovery == "worker":
        _expire_lease(first.operation_id)
        await task_preparation.run_durable_question_preparation(_claim(owner_id, first.operation_id, "worker-new"))
        completed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
        assert completed.status == "done", completed.error_code
        assert completed.checkpoint_stage == "question_packages_committed"
        assert _completed_questions(completed) == ["q1"]
        assert _generated_artifacts(completed)["q1"]["reference_answer"] == orphan_ids[0]
    else:
        from backend.services.task_execution import stop_task_run
        workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
        stop_task_run(task_id=task_id, owner_id=owner_id, job_id=first.operation_id,
            expected_revision=workflow.workflow_revision)
        workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
        if recovery.startswith("tampered_"):
            with session_scope() as session:
                source_record = session.get(workflow_repository.WorkflowOperationRecord, _source["source_token"])
                source_record.payload = {**source_record.payload, **(
                    {"extraction_hint": "题号: 2"} if recovery == "tampered_hint"
                    else {"recognition_options": {"targets": ["2"]}})}
        result = await task_preparation.manually_complete_question_preparation(task_id, first.operation_id,
            task_preparation.ManualQuestionPreparationRequest(expected_workflow_revision=workflow.workflow_revision),
            current=SimpleNamespace(id=owner_id))
        if recovery.startswith("tampered_"):
            assert result.status_code in {409, 422}
            assert not assignment_repository.list_questions(task_id, teacher_id=owner_id)
            assert provider_calls == ["q1"]
            return
        assert result["status"] == "ready_for_review"
    question = assignment_repository.list_questions(task_id, teacher_id=owner_id)[0]
    assert question.criterion == _candidates("q1")[0].text_value
    assert question.reference_answer == _candidates("q1")[1].text_value
    assert provider_calls == ["q1"]


@pytest.mark.asyncio
async def test_expired_pending_http_replay_preserves_attempt_and_checkpoint():
    owner_id, task_id = _seed_task()
    source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    operation = workflow_repository.get_operation(
        response["job_id"], owner_id=owner_id
    )
    with session_scope() as session:
        session.execute(
            update(workflow_repository.WorkflowOperationRecord)
            .where(workflow_repository.WorkflowOperationRecord.id == operation.id)
            .values(expires_at=time.time() - 1)
        )

    replay = await task_preparation._start_question_preparation(
        task_id=task_id,
        request=task_preparation.StartQuestionPreparationRequest(
            source_tokens=[source["source_token"]],
            expected_workflow_revision=0,
            score_policy=QuestionScorePolicy(
                mode="uniform",
                uniform_max_score=10,
            ),
            recognition_provider_id="test-provider",
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
        allow_prepared_source_reuse=False,
    )
    preserved = workflow_repository.get_operation(operation.id, owner_id=owner_id)
    assert replay["status"] == "already_running"
    assert replay["job_id"] == operation.id
    assert preserved.attempt == operation.attempt
    assert preserved.checkpoint_revision == operation.checkpoint_revision
    assert preserved.artifact_refs == operation.artifact_refs


@pytest.mark.asyncio
async def test_final_commit_rejects_stale_checkpoint_revision_atomically():
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    operation = _claim(owner_id, response["job_id"], "worker-one")
    stale_checkpoint_revision = operation.checkpoint_revision
    await operation.checkpoint(
        stage="questions_extracted",
        checkpoint={"stage": "questions_extracted"},
        artifact_refs=[],
    )

    with pytest.raises(VersionConflict) as raised:
        task_facade._replace_draft_questions(
            task_id,
            owner_id,
            _questions(1),
            "questions.txt",
            expected_workflow_revision=1,
            operation_id=operation.operation_id,
            expected_operation_attempt=operation.attempt,
            expected_lease_token=operation.lease_token,
            expected_checkpoint_revision=stale_checkpoint_revision,
            expected_active_operation="question_preparation",
            operation_checkpoint=operation.checkpoint_data,
            operation_checkpoint_stage="question_packages_committed",
            recognition_provider_id="test-provider",
        )
    assert raised.value.code == "stale_checkpoint_revision"
    persisted = workflow_repository.get_operation(
        operation.operation_id,
        owner_id=owner_id,
    )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    assert persisted.status == "running"
    assert persisted.checkpoint_revision == operation.checkpoint_revision
    assert assignment_repository.list_questions(task_id, teacher_id=owner_id) == []
    assert workflow.active_job_id == operation.operation_id


@pytest.mark.asyncio
async def test_final_commit_rejects_replaced_active_job_atomically():
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    operation = _claim(owner_id, response["job_id"], "worker-one")
    with session_scope() as session:
        session.execute(
            update(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id
                == task_id
            )
            .values(
                active_operation="material_import",
                active_job_id="replacement-operation",
            )
        )

    with pytest.raises(VersionConflict) as raised:
        task_facade._replace_draft_questions(
            task_id,
            owner_id,
            _questions(1),
            "questions.txt",
            expected_workflow_revision=1,
            operation_id=operation.operation_id,
            expected_operation_attempt=operation.attempt,
            expected_lease_token=operation.lease_token,
            expected_checkpoint_revision=operation.checkpoint_revision,
            expected_active_operation="question_preparation",
            operation_checkpoint=operation.checkpoint_data,
            operation_checkpoint_stage="question_packages_committed",
            recognition_provider_id="test-provider",
        )
    assert raised.value.code == "stale_revision"
    persisted = workflow_repository.get_operation(
        operation.operation_id,
        owner_id=owner_id,
    )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    assert persisted.status == "running"
    assert assignment_repository.list_questions(task_id, teacher_id=owner_id) == []
    assert workflow.active_operation == "material_import"
    assert workflow.active_job_id == "replacement-operation"


@pytest.mark.asyncio
async def test_legacy_expired_preparing_row_republishes_a_fresh_attempt():
    owner_id, task_id = _seed_task()
    registry = _RecoveryRegistry()
    source, first_response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
        registry=registry,
    )
    request = task_preparation.StartQuestionPreparationRequest(
        source_tokens=[source["source_token"]],
        expected_workflow_revision=0,
        score_policy=QuestionScorePolicy(
            mode="uniform",
            uniform_max_score=10,
        ),
        recognition_provider_id="test-provider",
    )
    with session_scope() as session:
        session.execute(
            update(workflow_repository.WorkflowOperationRecord)
            .where(
                workflow_repository.WorkflowOperationRecord.id
                == first_response["job_id"]
            )
            .values(status="preparing", expires_at=time.time() - 1)
        )
        session.execute(
            update(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id
                == task_id
            )
            .values(
                workflow_revision=0,
                presentation_status="draft",
                active_operation=None,
                active_job_id=None,
                extract_job_id=None,
            )
        )

    preparing = workflow_repository.get_operation(
        first_response["job_id"],
        owner_id=owner_id,
    )
    assert preparing.status == "preparing"
    assert preparing.attempt == 1
    assert preparing.checkpoint_stage == "sources_validated"
    background = _BackgroundTasks()
    resumed = await task_preparation._start_question_preparation(
        task_id=task_id,
        request=request,
        background_tasks=background,
        current=SimpleNamespace(id=owner_id),
        registry=registry,
        allow_prepared_source_reuse=False,
    )
    published = workflow_repository.get_operation(
        preparing.id,
        owner_id=owner_id,
    )
    assert resumed["status"] == "started"
    assert resumed["job_id"] == preparing.id
    assert published.status == "pending"
    assert published.attempt == 2
    assert published.checkpoint_stage == "sources_validated"
    assert background.calls == []


def test_start_request_rejects_duplicate_source_tokens():
    with pytest.raises(PydanticValidationError):
        task_preparation.StartQuestionPreparationRequest(
            source_tokens=["source-one", "source-one"],
            expected_workflow_revision=0,
        )


def test_question_preparation_hash_preserves_source_order():
    common = {
        "logical_input_revision": 3,
        "replace_confirmed": False,
        "generation_policy": "complete_required_materials",
        "score_policy": {"mode": "uniform", "uniform_max_score": 10},
        "recognition_provider_id": "provider-one",
        "provider_configuration_fingerprint": "f" * 64,
    }
    first_then_second = [
        {
            "source_token": "source-one",
            "source_fingerprint": "a" * 64,
            "role": "problem",
        },
        {
            "source_token": "source-two",
            "source_fingerprint": "b" * 64,
            "role": "rubric",
        },
    ]
    assert task_preparation._question_preparation_input_hash(
        ordered_source_inputs=first_then_second,
        **common,
    ) != task_preparation._question_preparation_input_hash(
        ordered_source_inputs=list(reversed(first_then_second)),
        **common,
    )


def test_maximum_incremental_question_checkpoint_fits_bounded_contract():
    units = {}
    for index in range(200):
        identity = f"{index:064x}"
        for key in (f"extract:source:{index}:{identity}", f"score:{identity}",
                    *(f"generated:{identity}:{target}" for target in
                      ("criterion", "reference_answer", "solution_code", "test_cases"))):
            units[key] = f"file_{len(units):032x}"
    snapshot_id = "file_current_snapshot"
    refs = [*units.values(), snapshot_id]
    checkpoint = {
        "stage": "incremental_preparation", "incremental_version": 1,
        "question_ids": [f"q{index}" for index in range(1, 201)],
        "incremental_unit_artifacts": units,
        "incremental_empty_units": ["initial"],
        "incremental_inflight_units": [f"generation:{index:064x}" for index in range(200)],
        "incremental_errors": {}, "incremental_saving_units": {},
        "questions_extracted_artifact_id": snapshot_id,
        "preparation_counts": dict(questions=200, stems=200, rubrics=200, reference_answers=200),
        "artifact_attempts": {file_id: 1 for file_id in refs},
        "retry_frozen_contract": {
            "contract_version": 1, "operation_id": "op-maximum-checkpoint", "from_attempt": 1, "to_attempt": 2,
            "input_hash": "a" * 64, "provider_record_id": "provider-one",
            "source_content_hashes": {"source-one": "b" * 64},
            "source_text_hashes": {"source-one": "c" * 64},
        },
    }
    assert workflow_repository._validate_json_object(checkpoint, field="checkpoint",
        max_bytes=workflow_repository.MAX_OPERATION_CHECKPOINT_BYTES) == checkpoint
    assert workflow_repository._validate_artifact_refs(refs) == refs


@pytest.mark.parametrize("requested_provider_id", [None, "test-provider"])
@pytest.mark.asyncio
async def test_safe_retry_inherits_frozen_provider_and_gets_a_new_operation_id(
    requested_provider_id,
):
    owner_id, task_id = _seed_task()
    source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    first = _claim(owner_id, response["job_id"], "worker-safe-failure")
    assert task_facade._fail_operation(
        task_id,
        owner_id,
        first.operation_id,
        first.attempt,
        "provider_rate_limited",
        expected_lease_token=first.lease_token,
    )
    with session_scope() as session:
        session.execute(
            update(workflow_repository.WorkflowOperationRecord)
            .where(
                workflow_repository.WorkflowOperationRecord.id
                == source["source_token"]
            )
            .values(expires_at=time.time() - 1)
        )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)

    retried = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=first.operation_id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
            recognition_provider_id=requested_provider_id,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )

    persisted = workflow_repository.get_operation(
        retried["job_id"],
        owner_id=owner_id,
    )
    assert retried["status"] == "started"
    assert retried["job_id"] != first.operation_id
    assert persisted.payload["manual_retry_origin"] == first.operation_id
    assert retried["recognition_provider_id"] == "test-provider"
    assert persisted.attempt == 1
    assert workflow_repository.get_operation(first.operation_id, owner_id=owner_id).error_code == "provider_rate_limited"
    assert persisted.status == "pending"
    assert persisted.payload["requested_workflow_revision"] == 0
    assert persisted.payload["base_workflow_revision"] == 1
    assert persisted.payload["claimed_workflow_revision"] == 2


@pytest.mark.asyncio
async def test_worker_recovers_uncertain_restart_and_preserves_original_evidence(monkeypatch):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(owner_id, task_id)
    first = _claim(owner_id, response["job_id"], "worker-uncertain")
    assert task_facade._fail_operation(
        task_id, owner_id, first.operation_id, first.attempt,
        "provider_submit_uncertain", expected_lease_token=first.lease_token,
    )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    from backend.services.workflow_worker import _recover_missing_responses
    monkeypatch.setattr("backend.llm.registry.get_scoped_expert_registry", lambda _user: _RecoveryRegistry())
    await _recover_missing_responses({"question_preparation"}, 10)
    resumed = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    assert resumed.active_job_id and resumed.active_job_id != first.operation_id
    pending = workflow_repository.get_operation(resumed.active_job_id, owner_id=owner_id)
    assert pending.payload["automatic_recovery_attempt"] == 1
    original = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert original.progress["automatic_recovery"] == "requeued"
    await _recover_missing_responses({"question_preparation"}, 10)
    assert workflow_repository.get_workflow(task_id, owner_id=owner_id).active_job_id == pending.id
    assert pending.payload["acknowledged_restart_from"] == f"{first.operation_id}:{first.attempt}"
    assert pending.payload["source_tokens"] == original.payload["source_tokens"]
    calls = []
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _owner: _RecoveryRegistry())
    _install_incremental_preparer(monkeypatch, calls, question_count=1)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, pending.id, "worker-acknowledged-restart"))
    assert workflow_repository.get_operation(pending.id, owner_id=owner_id).status == "done"
    duplicate = await task_preparation.retry_question_preparation(
        task_id=task_id, job_id=first.operation_id, background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id), registry=_RecoveryRegistry(), request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
            acknowledge_possible_duplicate_call=True),
    )
    assert json.loads(duplicate.body)["error"]["code"] == "question_preparation_retry_not_available"


@pytest.mark.asyncio
async def test_safe_retry_rejects_explicit_provider_change_before_publication():
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    first = _claim(owner_id, response["job_id"], "worker-provider-failure")
    assert task_facade._fail_operation(
        task_id,
        owner_id,
        first.operation_id,
        first.attempt,
        "provider_rate_limited",
        expected_lease_token=first.lease_token,
    )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)

    rejected = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=first.operation_id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
            recognition_provider_id="different-provider",
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )

    persisted = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert json.loads(rejected.body)["error"]["code"] == (
        "question_preparation_provider_configuration_changed"
    )
    assert persisted.status == "error"
    assert persisted.attempt == first.attempt
    assert workflow_repository.get_workflow(
        task_id,
        owner_id=owner_id,
    ).workflow_revision == workflow.workflow_revision


@pytest.mark.asyncio
async def test_safe_retry_rejects_frozen_provider_configuration_change():
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
        registry=_RecoveryRegistry(model="model-before"),
    )
    first = _claim(owner_id, response["job_id"], "worker-provider-config")
    assert task_facade._fail_operation(
        task_id,
        owner_id,
        first.operation_id,
        first.attempt,
        "provider_rate_limited",
        expected_lease_token=first.lease_token,
    )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)

    rejected = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=first.operation_id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(model="model-after"),
    )

    persisted = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    assert json.loads(rejected.body)["error"]["code"] == (
        "question_preparation_provider_configuration_changed"
    )
    assert persisted.status == "error"
    assert persisted.attempt == first.attempt


def test_stale_worker_cannot_publish_discoverable_preparation_artifact(
    tmp_path,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = asyncio.run(
        _queue_question_preparation(owner_id, task_id)
    )
    stale = _claim(owner_id, response["job_id"], "worker-stale-artifact")
    _expire_lease(stale.operation_id)
    current = _claim(owner_id, stale.operation_id, "worker-current-artifact")
    storage = LocalStorage(tmp_path)
    context = {
        "owner_id": owner_id,
        "task_id": task_id,
        "operation_id": stale.operation_id,
        "attempt": stale.attempt,
        "input_hash": stale.input_hash,
        "provider_record_id": stale.payload["recognition_provider_id"],
        "stage": preparation_artifacts.QUESTIONS_EXTRACTED_STAGE,
    }

    with pytest.raises(LeaseLost):
        preparation_artifacts.save_base_preparation_artifact(
            problem_data=_questions(1),
            issues={},
            storage=storage,
            operation_lease_token=stale.lease_token,
            **context,
        )
    assert preparation_artifacts.find_base_preparation_artifact(
        storage=storage,
        **context,
    ) is None
    assert not any(path.is_file() for path in tmp_path.rglob("*"))

    stored = preparation_artifacts.save_base_preparation_artifact(
        problem_data=_questions(1),
        issues={},
        storage=storage,
        operation_lease_token=current.lease_token,
        **context,
    )
    assert preparation_artifacts.find_base_preparation_artifact(
        storage=storage,
        **context,
    ).id == stored.id


@pytest.mark.asyncio
async def test_safe_retry_reuses_four_successful_questions_and_calls_only_q5(
    monkeypatch,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
        source_text="\n".join(f"{index}. Question {index}." for index in range(1, 6)),
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=5,
            known_failure_question="q5",
            record_base_provider_calls=True,
        )
    first = _claim(owner_id, response["job_id"], "worker-first-attempt")
    await task_preparation.run_durable_question_preparation(first)

    failed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    assert failed.status == "error"
    assert failed.error_code == "provider_rate_limited"
    assert _completed_questions(failed) == [
        "q1", "q2", "q3", "q4",
    ]
    assert list(failed.checkpoint["incremental_errors"].values()) == ["provider_rate_limited"]
    assert provider_calls == [
        "questions_extracted",
        "q1", "q2", "q3", "q4", "q5",
    ]

    retried = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=failed.id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
            recognition_provider_id=None,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )
    pending = workflow_repository.get_operation(retried["job_id"], owner_id=owner_id)
    assert retried["status"] == "started"
    assert pending.id != failed.id and pending.attempt == 1
    assert pending.payload["manual_retry_origin"] == failed.id
    assert _completed_questions(pending) == []
    assert not pending.checkpoint.get("incremental_inflight_units")
    assert not pending.checkpoint.get("incremental_errors")

    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=5,
            record_base_provider_calls=True,
        )
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, pending.id, "worker-second-attempt")
    )

    completed = workflow_repository.get_operation(pending.id, owner_id=owner_id)
    assert completed.status == "done"
    assert completed.attempt == 1
    assert completed.checkpoint["retry_origin_copied"] == failed.id
    assert _completed_questions(completed) == [
        "q1", "q2", "q3", "q4", "q5",
    ]
    assert provider_calls == [
        "questions_extracted",
        "q1", "q2", "q3", "q4", "q5",
        "q5",
    ]
    artifact_attempts = completed.checkpoint["artifact_attempts"]
    previous_ids = _generated_artifacts(failed)
    current_ids = _generated_artifacts(completed)
    for q_id, fields in previous_ids.items():
        assert set(current_ids[q_id]) >= set(fields)
        assert all(fields[name] != current_ids[q_id][name] for name in fields)
    assert set(artifact_attempts.values()) == {1}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_unavailable", [None, "retry_same_model", "switch_immediately"])
async def test_switching_back_to_prior_model_only_retries_latest_failed_questions(monkeypatch, provider_unavailable):
    owner, task = _seed_task()
    registry = _RecoveryRegistryWithReplacement()
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _owner: registry)
    _, started, _ = await _queue_question_preparation(
        owner, task, registry=registry, source_text="1. First.\n2. Second.\n3. Third.",
    )
    generation_routes = []

    async def finish(job_id, failures):
        _install_incremental_preparer(monkeypatch, [], question_count=3,
            failure_questions=failures, generation_routes=generation_routes)
        await task_preparation.run_durable_question_preparation(_claim(owner, job_id, "retry-worker"))
        return workflow_repository.get_operation(job_id, owner_id=owner)

    async def retry(failed, provider_id):
        return await task_preparation.retry_question_preparation(task, failed.id,
            task_preparation.RetryQuestionPreparationRequest(
                expected_workflow_revision=workflow_repository.get_workflow(task, owner_id=owner).workflow_revision,
                recognition_provider_id=provider_id, use_current_configuration=True,
            ),
            _BackgroundTasks(), SimpleNamespace(id=owner), registry)

    original = await finish(started["job_id"], ["q2", "q3"])
    assert _completed_questions(original) == ["q1"]
    generation_routes.clear()
    switched = await retry(original, "replacement-byok")
    if provider_unavailable:
        with monkeypatch.context() as unavailable:
            unavailable.setattr(task_facade, "_registry_for_owner", lambda _owner: _RecoveryRegistry())
            failed_before_copy = await finish(switched["job_id"], [])
        assert failed_before_copy.status == "error"
        assert generation_routes == []
        if provider_unavailable == "switch_immediately":
            switched_back = await retry(failed_before_copy, "test-provider")
            completed = await finish(switched_back["job_id"], [])
            assert generation_routes == [("q2", "test-provider"), ("q3", "test-provider")]
            assert completed.status == "done"
            assert _completed_questions(completed) == ["q1", "q2", "q3"]
            return
        resumed = await retry(failed_before_copy, "replacement-byok")
        assert resumed["job_id"] != failed_before_copy.id
        switched = resumed
    second = await finish(switched["job_id"], ["q3"])
    assert _completed_questions(second) == ["q1", "q2"]
    assert generation_routes == [("q2", "replacement-byok"), ("q3", "replacement-byok")]

    generation_routes.clear()
    resumed = await retry(second, "replacement-byok")
    assert resumed["job_id"] != second.id
    second = await finish(resumed["job_id"], ["q3"])
    assert _completed_questions(second) == ["q1", "q2"]
    assert generation_routes == [("q3", "replacement-byok")]

    generation_routes.clear()
    switched_back = await retry(second, "test-provider")
    last = await finish(switched_back["job_id"], [])
    assert generation_routes == [("q3", "test-provider")]
    assert last.status == "done"
    assert last.payload["retry_origin_id"] == second.id
    assert _completed_questions(last) == ["q1", "q2", "q3"]


@pytest.mark.asyncio
async def test_multiple_safe_retries_keep_mixed_attempt_artifact_lineage(
    monkeypatch,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
        source_text="\n".join(f"{index}. Question {index}." for index in range(1, 6)),
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=5,
            failure_questions=["q3", "q5"],
            record_base_provider_calls=True,
        )
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, response["job_id"], "worker-attempt-one")
    )
    attempt_one = workflow_repository.get_operation(
        response["job_id"], owner_id=owner_id
    )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    retried = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=attempt_one.id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )

    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=5,
            known_failure_question="q5",
            record_base_provider_calls=True,
        )
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, retried["job_id"], "worker-attempt-two")
    )
    attempt_two = workflow_repository.get_operation(
        retried["job_id"], owner_id=owner_id
    )
    assert attempt_two.status == "error"
    assert attempt_two.attempt == 1
    assert attempt_two.checkpoint["retry_origin_copied"] == attempt_one.id
    assert _completed_questions(attempt_two) == [
        "q1", "q2", "q3", "q4",
    ]
    attempts_after_two = attempt_two.checkpoint["artifact_attempts"]
    question_artifacts_after_two = _generated_artifacts(attempt_two)
    assert {
        q_id: {attempts_after_two[file_id] for file_id in fields.values()}
        for q_id, fields in question_artifacts_after_two.items()
    } == {"q1": {1}, "q2": {1}, "q3": {1}, "q4": {1}}

    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    retried = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=attempt_two.id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=5,
            record_base_provider_calls=True,
        )
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, retried["job_id"], "worker-attempt-three")
    )

    completed = workflow_repository.get_operation(retried["job_id"], owner_id=owner_id)
    assert completed.status == "done"
    assert completed.attempt == 1
    assert completed.checkpoint["retry_origin_copied"] == attempt_two.id
    assert provider_calls == [
        "questions_extracted",
        "q1", "q2", "q3", "q4", "q5",
        "q3", "q5",
        "q5",
    ]
    final_attempts = completed.checkpoint["artifact_attempts"]
    final_question_artifacts = _generated_artifacts(completed)
    assert {
        q_id: {final_attempts[file_id] for file_id in fields.values()}
        for q_id, fields in final_question_artifacts.items()
    } == {"q1": {1}, "q2": {1}, "q3": {1}, "q4": {1}, "q5": {1}}


@pytest.mark.parametrize("interrupted_write", [False, True])
@pytest.mark.asyncio
async def test_safe_retry_regenerates_corrupt_field_and_preserves_verified_answer(
    monkeypatch, interrupted_write,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
        source_text="1. Question one.\n2. Question two.",
    )
    provider_calls: list[str] = []
    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    _install_incremental_preparer(monkeypatch,
            provider_calls,
            question_count=2,
            known_failure_question="q2",
        )
    first = _claim(owner_id, response["job_id"], "worker-corrupt-first")
    await task_preparation.run_durable_question_preparation(first)
    failed = workflow_repository.get_operation(first.operation_id, owner_id=owner_id)
    q1_artifact_id = _generated_artifacts(failed)["q1"]["criterion"]
    stored = file_repository.get_file(
        file_id=q1_artifact_id,
        owner_id=owner_id,
    )
    if interrupted_write:
        with session_scope() as session:
            row = session.get(workflow_repository.WorkflowOperationRecord, failed.id)
            checkpoint = dict(row.checkpoint)
            units = dict(checkpoint["incremental_unit_artifacts"])
            key = next(key for key, file_id in units.items() if file_id == q1_artifact_id)
            del units[key]
            checkpoint["incremental_unit_artifacts"] = units
            checkpoint["incremental_saving_units"] = {
                key: {"attempt": first.attempt, "digest": stored.original_name.rsplit("-", 1)[-1].removesuffix(".json"),
                      "outcome": "complete"},
            }
            row.checkpoint = checkpoint
    get_storage().save(stored.storage_key, b"{}")
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)

    retried = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=failed.id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )
    pending = workflow_repository.get_operation(retried["job_id"], owner_id=owner_id)
    calls_before_retry_worker = list(provider_calls)
    _install_incremental_preparer(monkeypatch, provider_calls, question_count=2)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, pending.id, "worker-corrupt-second")
    )

    completed = workflow_repository.get_operation(pending.id, owner_id=owner_id)
    assert completed.status == "done", completed.error_code
    assert _completed_questions(completed) == ["q1", "q2"]
    assert sorted(provider_calls[len(calls_before_retry_worker):]) == ["q1", "q2"]


@pytest.mark.parametrize("tamper_mode", ["changed", "missing"])
@pytest.mark.asyncio
async def test_safe_retry_rejects_tampered_frozen_lineage_before_provider(
    monkeypatch,
    tamper_mode,
):
    owner_id, task_id = _seed_task()
    _source, response, _background = await _queue_question_preparation(
        owner_id,
        task_id,
    )
    first = _claim(owner_id, response["job_id"], "worker-frozen-first")
    assert task_facade._fail_operation(
        task_id,
        owner_id,
        first.operation_id,
        first.attempt,
        "provider_rate_limited",
        expected_lease_token=first.lease_token,
    )
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    retried = await task_preparation.retry_question_preparation(
        task_id=task_id,
        job_id=first.operation_id,
        request=task_preparation.RetryQuestionPreparationRequest(
            expected_workflow_revision=workflow.workflow_revision,
        ),
        background_tasks=_BackgroundTasks(),
        current=SimpleNamespace(id=owner_id),
        registry=_RecoveryRegistry(),
    )
    pending = workflow_repository.get_operation(retried["job_id"], owner_id=owner_id)
    tampered_payload = dict(pending.payload)
    if tamper_mode == "changed":
        tampered_payload["retry_origin_id"] = "other-operation"
    else:
        tampered_payload.pop("retry_origin_id")
    with session_scope() as session:
        session.execute(
            update(workflow_repository.WorkflowOperationRecord)
            .where(
                workflow_repository.WorkflowOperationRecord.id == pending.id
            )
            .values(payload=tampered_payload)
        )

    provider_called = False

    async def forbidden_prepare(*_args, **_kwargs):
        nonlocal provider_called
        provider_called = True
        raise AssertionError("tampered retry lineage must fail before provider")

    monkeypatch.setattr(
        task_facade,
        "_registry_for_owner",
        lambda _owner: _RecoveryRegistry(),
    )
    monkeypatch.setattr(incremental, "_extract_problems_call", forbidden_prepare)
    monkeypatch.setattr(incremental, "generate_missing_question_materials", forbidden_prepare)
    await task_preparation.run_durable_question_preparation(
        _claim(owner_id, pending.id, "worker-frozen-second")
    )

    rejected = workflow_repository.get_operation(pending.id, owner_id=owner_id)
    assert rejected.status == "error"
    assert rejected.error_code == "question_preparation_contract_invalid"
    assert provider_called is False


def test_atomic_publish_same_hash_has_one_publisher_and_one_replay():
    owner_id, task_id = _seed_task()
    input_hash = "a" * 64
    call = lambda: _publish_atomic_for_test(
        owner_id=owner_id,
        task_id=task_id,
        input_hash=input_hash,
    )

    with _force_two_publishers_to_reach_sqlite_write_gate() as hits:
        results = _run_publish_pair(call, call)

    assert hits == {"operation_gate": 2}
    assert all(result["kind"] == "ok" for result in results), results
    assert sorted(result["published"] for result in results) == [False, True]
    assert len({result["id"] for result in results}) == 1
    with session_scope() as session:
        rows = session.scalars(
            select(workflow_repository.WorkflowOperationRecord).where(
                workflow_repository.WorkflowOperationRecord.assignment_id
                == task_id
            )
        ).all()
        workflow = session.get(
            workflow_repository.AssignmentWorkflowRecord,
            task_id,
        )
    assert len(rows) == 1
    assert rows[0].status == "pending"
    assert rows[0].attempt == 1
    assert workflow is not None
    assert workflow.workflow_revision == 1
    assert workflow.active_job_id == rows[0].id


def test_atomic_publish_different_hash_same_revision_has_no_orphan():
    owner_id, task_id = _seed_task()
    first = lambda: _publish_atomic_for_test(
        owner_id=owner_id,
        task_id=task_id,
        input_hash="b" * 64,
    )
    second = lambda: _publish_atomic_for_test(
        owner_id=owner_id,
        task_id=task_id,
        input_hash="c" * 64,
    )

    with _force_two_publishers_to_reach_sqlite_write_gate() as hits:
        results = _run_publish_pair(first, second)

    assert hits == {"operation_gate": 2}
    assert sum(
        result["kind"] == "ok" and result["published"]
        for result in results
    ) == 1
    assert [
        result for result in results if result["kind"] == "domain_error"
    ] == [{"kind": "domain_error", "code": "workflow_busy"}]
    assert not [
        result for result in results if result["kind"] == "unexpected"
    ], results
    with session_scope() as session:
        rows = session.scalars(
            select(workflow_repository.WorkflowOperationRecord).where(
                workflow_repository.WorkflowOperationRecord.assignment_id
                == task_id
            )
        ).all()
        workflow = session.get(
            workflow_repository.AssignmentWorkflowRecord,
            task_id,
        )
    assert len(rows) == 1
    assert workflow is not None
    assert workflow.workflow_revision == 1
    assert workflow.active_job_id == rows[0].id


def test_atomic_publish_uncertain_double_click_never_resets_attempt():
    owner_id, task_id = _seed_task()
    input_hash = "d" * 64
    first, published, claimed_revision = _publish_atomic_for_test(
        owner_id=owner_id,
        task_id=task_id,
        input_hash=input_hash,
    )
    assert published is True
    with session_scope() as session:
        session.execute(
            update(workflow_repository.WorkflowOperationRecord)
            .where(workflow_repository.WorkflowOperationRecord.id == first.id)
            .values(
                status="error",
                error_code="provider_submit_uncertain",
                expires_at=None,
            )
        )
        session.execute(
            update(workflow_repository.AssignmentWorkflowRecord)
            .where(
                workflow_repository.AssignmentWorkflowRecord.assignment_id
                == task_id
            )
            .values(
                presentation_status="error",
                active_operation=None,
                active_job_id=None,
            )
        )

    call = lambda: _publish_atomic_for_test(
        owner_id=owner_id,
        task_id=task_id,
        input_hash=input_hash,
        expected_revision=claimed_revision,
        retry_id=first.id,
        retry_attempt=first.attempt,
    )
    with _force_two_publishers_to_reach_sqlite_write_gate() as hits:
        results = _run_publish_pair(call, call)

    assert hits == {"operation_gate": 2}
    assert all(
        result["kind"] == "ok" and result["published"] is False
        for result in results
    ), results
    persisted = workflow_repository.get_operation(first.id, owner_id=owner_id)
    workflow = workflow_repository.get_workflow(task_id, owner_id=owner_id)
    assert persisted.attempt == 1
    assert persisted.status == "error"
    assert persisted.error_code == "provider_submit_uncertain"
    assert persisted.checkpoint_revision == 1
    assert workflow.workflow_revision == claimed_revision
    assert workflow.active_job_id is None

@pytest.mark.asyncio
@pytest.mark.parametrize("kind,code", [
    ("question_preparation", "provider_submit_uncertain"),
    ("submission_recognition", "provider_submit_uncertain"),
    ("submission_recognition", "recognition_result_save_timeout"),
    ("submission_recognition", "recognition_result_save_unavailable"),
])
@pytest.mark.parametrize("spent", [1740, 1800])
async def test_automatic_continuation_keeps_original_thirty_minute_clock(monkeypatch, kind, code, spent):
    from backend.services import workflow_deadlines as deadlines
    from backend.services.workflow_worker import _recover_missing_responses
    monkeypatch.setattr(deadlines, "QUESTION_WALL_SECONDS", 1800)
    monkeypatch.setattr(deadlines, "SUBMISSION_WALL_SECONDS", 1800)
    owner, task = _seed_task(with_question=kind == "submission_recognition")
    registry = _RecoveryRegistry()
    monkeypatch.setattr("backend.llm.registry.get_scoped_expert_registry", lambda _: registry)
    if kind == "question_preparation":
        _, started, _ = await _queue_question_preparation(owner, task)
    else:
        started = task_facade.queue_task_submission_parsing(task_id=task, owner_id=owner, filename="saved.txt",
            content=b"question one", content_type="text/plain", registry=registry)
    parent = _claim(owner, started["job_id"], "original")
    assert parent.checkpoint_data[deadlines.CHECKPOINT_KEY]["active_seconds"] == 0
    row = workflow_repository.get_operation(parent.operation_id, owner_id=owner)
    workflow_repository.save_operation_checkpoint(parent.operation_id, owner_id=owner,
        expected_attempt=parent.attempt, expected_lease_token=parent.lease_token,
        expected_checkpoint_revision=row.checkpoint_revision, stage="reading_sources",
        checkpoint={**row.checkpoint, "verified_reference": "already_saved"}, artifact_refs=row.artifact_refs,
        active_seconds=spent)
    assert task_facade._fail_operation(task, owner, parent.operation_id, parent.attempt,
        code, expected_lease_token=parent.lease_token)
    await _recover_missing_responses({kind}, 10)
    wf = workflow_repository.get_workflow(task, owner_id=owner)
    saved = workflow_repository.get_operation(parent.operation_id, owner_id=owner)
    assert saved.checkpoint["verified_reference"] == "already_saved" and saved.artifact_refs == row.artifact_refs
    if spent == 1800:
        assert wf.active_job_id is None
        assert wf.error_code == deadlines.policy(kind)[1] + "_wall_time_limit_reached"
        return
    child = _claim(owner, wf.active_job_id, "after-restart")
    clock = child.checkpoint_data[deadlines.CHECKPOINT_KEY]
    assert clock["active_seconds"] == 1740
    assert clock["deadline_at"] == parent.checkpoint_data[deadlines.CHECKPOINT_KEY]["deadline_at"]
    async with deadlines.operation_budget(child):
        assert 59 < child.work_clock.limit - child.work_clock.elapsed <= 60
