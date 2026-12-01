"""The next generation request receives the exact reason a material field failed."""
import json
from unittest.mock import AsyncMock

import pytest

from backend.agents import incremental_question_preparation as inc
from backend.agents.ingest_agent import generate_missing_question_materials
from backend.tests.test_incremental_question_preparation import (
    mock_supplied_rule_interpretation, persisted, row, setup,
)
from backend.tests.test_question_material_format_repair import Provider


def response(**fields):
    return json.dumps({"candidates": [
        {"target_id": f"q1:{name}", "test_cases" if name == "test_cases" else "text_value": value}
        for name, value in fields.items()
    ]})


def programming_question():
    return {**row(1, stem="Implement def square(x): x is an integer. Return x*x.",
                  reference_answer="Multiply the input by itself.", criterion="Award credit for a correct result."),
            "type": "编程题"}


async def run_retry(monkeypatch, problem, bad, good, *, domain_review=None):
    owner, _, operation, pipeline = await setup(monkeypatch)
    mock_supplied_rule_interpretation(monkeypatch)
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([problem])))
    responses = [response(**bad), response(**good)]
    if domain_review:
        responses.append(json.dumps(domain_review))
    pipeline.provider = Provider(responses)
    await pipeline.run()
    assert len(pipeline.provider.calls) == len(responses)
    first, second = [json.loads(call[1].content.split("\n", 1)[1]) for call in pipeline.provider.calls[:2]]
    assert "validation_feedback" not in first
    assert set(good) == {item["target"] for item in second["requested_targets"]}
    saved, rows = persisted(owner, operation)
    assert not saved.checkpoint["material_repair_feedback"]
    assert rows["q1"]["criterion"] == problem["criterion"]
    return second["validation_feedback"], rows["q1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["reference_answer", "solution_code"])
async def test_empty_text_identifies_field_in_second_provider_call(monkeypatch, target):
    if target == "reference_answer":
        problem = {**row(1, stem="Calculate 6 times 7.", criterion="A correct explanation earns full credit."),
                   "type": "计算题"}
        expected = "6 multiplied by 7 gives 42."
    else:
        problem = programming_question()
        problem["test_cases"] = [
            {"io_mode": "function", "function_name": "square", "function_args": [i],
             "expected_return": str(i * i), "source": "teacher"} for i in range(10)
        ]
        expected = "def square(x): return x*x"
    feedback, saved = await run_retry(monkeypatch, problem, {target: "  "}, {target: expected})
    assert feedback == {f"q1:{target}": f"Return a nonempty text_value string for {target}."}
    assert saved[target] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("bad_case", "diagnostic"), [
    ("arity", "Test case 4: The test arguments do not match the required signature"),
    ("count", "Return at most 10 test cases (received 11)"),
])
async def test_invalid_test_inputs_are_repaired_before_reference_and_outputs_are_saved(monkeypatch, bad_case, diagnostic):
    code = "def square(x): return x*x"
    cases = [{"function_args": [i]} for i in range(10)]
    bad = [*cases[:3], {"function_args": [3, 4]}, *cases[4:]] if bad_case == "arity" else [*cases, {"function_args": [10]}]
    # The independent input-domain check has its own provider call after repair.
    review = {"checks": [
        {"position": i, "verdict": "allowed", "source_quote": "x is an integer",
         "reason": "The argument is an integer."} for i in range(1, 11)
    ]}
    feedback, saved = await run_retry(monkeypatch, programming_question(),
        {"solution_code": code, "test_cases": bad}, {"solution_code": code, "test_cases": cases},
        domain_review=review)
    assert diagnostic in feedback["q1:test_cases"]
    assert "together with valid test inputs" in feedback["q1:solution_code"]
    assert saved["solution_code"] == code
    assert [c["expected_return"] for c in saved["test_cases"]] == [str(i * i) for i in range(10)]


@pytest.mark.asyncio
async def test_whole_response_format_repair_also_names_missing_targets():
    target = {"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer"}
    provider = Provider([response(), response(reference_answer="42")])
    result = await generate_missing_question_materials({"q1": {"stem": "6 times 7", "max_score": 1}},
                                                       [target], 6, provider)
    assert result[0].text_value == "42" and len(provider.calls) == 2
    assert "Return the missing requested targets: q1:reference_answer." in provider.calls[1][-1].content


@pytest.mark.asyncio
async def test_unknown_validator_failure_is_not_copied_into_model_feedback():
    target = {"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer"}

    def unexpected(_candidates):
        raise ValueError("private diagnostic detail")

    feedback = {}
    result = await generate_missing_question_materials(
        {"q1": {"stem": "6 times 7", "max_score": 1}}, [target], 6,
        Provider([response(reference_answer="42")]), validate_candidates=unexpected,
        allow_partial=True, repair_feedback=feedback,
    )
    assert not result and target["target_id"] in feedback
    assert "private diagnostic detail" not in feedback[target["target_id"]]
