from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from backend.agents.ingest_agent import parse_student_answers
from backend.progress.tracker import ProgressReporter
from backend.tools.structured_llm import RateLimitError


@pytest.mark.asyncio
async def test_submission_parser_reports_factual_stage_metrics_without_pii(monkeypatch):
    responses = iter([
        {
            "stu_id": "PB001",
            "stu_name": "Kate",
            "stu_ans": [
                {"q_id": "q1", "number": "1", "type": "概念题", "content": "A"},
                {"q_id": "q2", "number": "2", "type": "计算题", "content": "B"},
            ],
        },
        {
            "stu_id": "unknown",
            "stu_name": "[Unknown Student]",
            "stu_ans": [
                {"q_id": "q1", "number": "1", "type": "概念题", "content": "C"},
            ],
        },
    ])

    async def fake_invoke(_provider, _messages):
        return SimpleNamespace(content=json.dumps(next(responses), ensure_ascii=False))

    monkeypatch.setattr("backend.agents.ingest_agent.ainvoke_with_retry", fake_invoke)
    reporter = ProgressReporter("s02-factual-progress")
    student_store = {}

    await parse_student_answers(
        files_data=[
            {"filename": "PB001_Kate.txt", "content": "answers"},
            {"filename": "unresolved.txt", "content": "answers"},
        ],
        problems_data={
            "q1": {"q_id": "q1", "number": "1", "type": "概念题", "stem": "Q1"},
            "q2": {"q_id": "q2", "number": "2", "type": "计算题", "stem": "Q2"},
        },
        student_store=student_store,
        provider=SimpleNamespace(provider_id="mock:s02"),
        reporter=reporter,
        identity_mode="filename",
    )

    progress = await reporter.snapshot()
    assert progress.phase == "parsing"
    assert progress.current_step == "consolidating_submission_results"
    assert progress.total_students == 2
    assert progress.completed_units == 2
    assert progress.stage_metrics == {
        "files_total": 2,
        "files_processed": 2,
        "submissions_recognized": 2,
        "identities_matched": 1,
        "identities_needing_review": 1,
        "answers_split": 3,
        "parse_failures": 0,
    }
    event_text = " ".join(event.message for event in progress.messages)
    assert "Kate" not in event_text
    assert "PB001" not in event_text
    assert "Submission recognized." in event_text


@pytest.mark.asyncio
async def test_all_submission_failures_preserve_the_typed_provider_cause(monkeypatch):
    async def rate_limited(_provider, _messages):
        raise RateLimitError("429 Too Many Requests")

    monkeypatch.setattr("backend.agents.ingest_agent.ainvoke_with_retry", rate_limited)

    with pytest.raises(RuntimeError) as exc_info:
        await parse_student_answers(
            files_data=[{"filename": "student.txt", "content": "answer"}],
            problems_data={
                "q1": {
                    "q_id": "q1", "number": "1", "type": "概念题", "stem": "Q1",
                },
            },
            student_store={},
            provider=SimpleNamespace(provider_id="mock:limited"),
        )

    assert isinstance(exc_info.value.__cause__, RateLimitError)
    assert "429" not in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["invalid", "empty"])
async def test_mixed_submission_failures_do_not_promote_first_cause_or_clear_saved_work(monkeypatch, other):
    calls = []
    async def invoke(_provider, messages):
        calls.append(messages[-1].content)
        if "one.txt" in calls[-1]:
            raise RateLimitError("429")
        return SimpleNamespace(content="invalid")

    monkeypatch.setattr("backend.agents.ingest_agent.ainvoke_with_retry", invoke)
    saved = {"existing": {"stu_id": "existing"}}
    with pytest.raises(RuntimeError) as caught:
        await parse_student_answers(
            files_data=[{"filename": "one.txt", "content": "first"},
                        {"filename": "two.txt", "content": "" if other == "empty" else "second"}],
            problems_data={}, student_store=saved, provider=SimpleNamespace(provider_id="mock"),
        )
    assert len(calls) == (1 if other == "empty" else 2)
    assert caught.value.__cause__ is None
    assert saved == {"existing": {"stu_id": "existing"}}


@pytest.mark.asyncio
async def test_stage_metric_updates_are_atomic_and_reject_invalid_values():
    reporter = ProgressReporter("s02-metric-contract")
    await reporter.set_stage_metrics(files_total=3, files_processed=0)
    await reporter.increment_stage_metrics(files_processed=1, answers_split=2)

    progress = await reporter.snapshot()
    assert progress.stage_metrics == {
        "files_total": 3,
        "files_processed": 1,
        "answers_split": 2,
    }
    await reporter.update_stage_metrics(answers_split=3, identities_matched=1)
    assert (await reporter.snapshot()).stage_metrics == {
        "files_total": 3, "files_processed": 1, "answers_split": 3, "identities_matched": 1,
    }
    await reporter.set_completed_units(1)
    await reporter.set_completed_units(1)
    assert (await reporter.snapshot()).completed_units == 1

    with pytest.raises(ValueError):
        await reporter.increment_stage_metrics(files_processed=-1)
    with pytest.raises(ValueError):
        await reporter.set_stage_metrics(files_total=True)
    with pytest.raises(ValueError):
        await reporter.update_stage_metrics(answers_split=-1)
    with pytest.raises(ValueError):
        await reporter.set_completed_units(True)
    await reporter.set_stage_metrics(files_total=1)
    assert (await reporter.snapshot()).stage_metrics == {"files_total": 1}
