import json

import pytest

from backend.agents.ingest_agent import generate_missing_question_materials
from backend.llm.providers import LLMResponse
from backend.tools import structured_llm
from backend.tools.structured_llm import StructuredOutputInvalidError


def valid():
    return json.dumps({"candidates": [{"target_id": "q1:reference_answer", "q_id": "q1",
        "target": "reference_answer", "text_value": "42"}]})


class Provider:
    provider_id = "synthetic:repair"
    model = "synthetic"
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    async def ainvoke(self, messages):
        self.calls.append(messages)
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return LLMResponse(content=value, model="synthetic", provider="synthetic", duration_ms=1)


async def generate(provider):
    return await generate_missing_question_materials({"q1": {"stem": "6 * 7", "max_score": 1}},
        [{"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer"}], 6, provider)


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["not JSON", '{"candidates": []}', '{"candidates": [{"q_id": "q1"}]}'])
async def test_one_format_repair_keeps_the_original_question_scope(broken):
    provider = Provider([broken, valid()])
    result = await generate(provider)
    assert result[0].text_value == "42"
    assert len(provider.calls) == 2
    assert provider.calls[0][1] is provider.calls[1][1]
    assert "schema" in provider.calls[1][-1].content
    assert broken not in provider.calls[1][-1].content


@pytest.mark.asyncio
@pytest.mark.parametrize("audit", ["teacher_policy", "test_inputs"])
async def test_rejected_material_audit_keeps_independent_candidates(audit):
    from backend.llm.providers import ProviderRequestError
    from backend.tests.test_follow_through_policy_coverage import example
    from backend.tests.test_programming_domain_review import candidates, demo

    if audit == "teacher_policy":
        problem, rules = example(award=4)
        requested = ["criterion", "reference_answer"]
        reply = json.dumps({"candidates": [
            {"target_id": "q1:criterion", "rubric_definition": {"part_rubric": rules}},
            {"target_id": "q1:reference_answer", "text_value": "x = 2, y = 4"},
        ]})
        independent = {"reference_answer"}
    else:
        problem = {**demo(), "solution_code": ""}
        requested = ["solution_code", "test_cases", "reference_answer", "criterion"]
        reply = candidates(include_saved=True)
        independent = {"reference_answer", "criterion"}
    provider = Provider([reply, ProviderRequestError("provider_content_blocked", status_code=422)])
    targets = [{"q_id": "q1", "target": t, "target_id": f"q1:{t}"} for t in requested]
    feedback = {}
    result = await generate_missing_question_materials(
        {"q1": problem}, targets, 10, provider, allow_partial=True, repair_feedback=feedback)
    assert len(provider.calls) == 2
    assert {item.target for item in result} == independent
    assert set(feedback) == {f"q1:{t}" for t in set(requested) - independent}


@pytest.mark.asyncio
async def test_deterministically_repairable_json_uses_no_extra_model_call():
    provider = Provider(["```json\n" + valid() + "}\n```"])
    assert (await generate(provider))[0].q_id == "q1"
    assert len(provider.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_key,test_points", [({"p1": True}, 2), ({"p1": "passed"}, 2), ({"p1": True}, 3)])
async def test_programming_rubric_ignores_inapplicable_truth_key(extra_key, test_points):
    problem = {
        "number": "Q4", "type": "编程题", "max_score": 10,
        "stem": "Implement stable_softmax(xs). Return [] on empty input and avoid overflow.",
        "criterion": "",
    }
    target = {"target_id": "q1:criterion", "q_id": "q1", "target": "criterion"}
    definition = {
        "expected_truth_by_part": extra_key,
        "part_rubric": {
            "total_pts": 10,
            "parts": [{
                "id": "p1", "label": None, "total_pts": 10,
                "steps": [
                    {"id": "code", "criterion": "Subtract the largest input before exponentiating.", "total_pts": 8},
                    {"id": "tests", "criterion": "Pass the functional tests.", "total_pts": test_points, "test_suite": True},
                ],
                "alternative": {"deduct_per_error": 1},
            }],
        },
    }
    provider = Provider([json.dumps({"candidates": [{**target, "rubric_definition": definition}]})])

    feedback = {}
    result = await generate_missing_question_materials(
        {"q1": problem}, [target], 10, provider, allow_partial=True, repair_feedback=feedback,
    )
    assert len(provider.calls) == 1
    if test_points == 3:
        assert not result
        assert "step budgets total 11.0, required 10" in feedback["q1:criterion"]
        return

    (rubric,) = result
    plan = rubric.rubric_draft["plan"]
    assert not plan.get("expected_truth_by_part")
    steps = plan["part_rubric"]["parts"][0]["steps"]
    assert [(step["id"], step["total_pts"], step.get("test_suite", False)) for step in steps] == [
        ("code", 8, False), ("tests", 2, True),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_partial", [False, True])
@pytest.mark.parametrize("command", ["underbrace", "underline", "uparrow", "underset"])
async def test_underescaped_u_tex_is_recovered_in_one_generation(allow_partial, command):
    answer = "设 $\\" + command + r"{x} + \frac{1}{2}$。"
    response = json.dumps({"candidates": [{"target_id": "q1:reference_answer", "q_id": "q1",
        "target": "reference_answer", "text_value": answer}]}).replace("\\\\" + command, "\\" + command)
    provider = Provider([response])
    result = await generate_missing_question_materials(
        {"q1": {"stem": "Explain the notation.", "max_score": 10}},
        [{"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer"}],
        6, provider, allow_partial=allow_partial)
    assert result[0].text_value == answer
    assert len(provider.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("text,expected", [
    (r"$$x+y=z$", r"$x+y=z$"),
    (r"Keep $\frac{1}{$ for editing.", r"Keep $\frac{1}{$ for editing."),
    (r"Keep $\unknowncommand{x}$ for editing.", r"Keep $\unknowncommand{x}$ for editing."),
])
async def test_display_only_math_issues_do_not_retry_or_fail_generation(text, expected):
    provider = Provider([json.dumps({"candidates": [{"target_id": "q1:reference_answer", "q_id": "q1",
        "target": "reference_answer", "text_value": text}]})])
    assert (await generate(provider))[0].text_value == expected
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_missing_subpart_is_repaired_within_the_same_question():
    from backend.agents.question_preparation_agent import generate_major_question_materials, requested_major_question_materials
    from backend.progress.tracker import ProgressReporter
    from backend.tests.test_question_preparation_recovery import _questions, _candidates
    problems = _questions(1)
    correct = [item.model_dump(mode="json") for item in _candidates("q1")]
    from backend.tests.part_rubric_fixtures import definition_for
    next(item for item in correct if item["target"]=="criterion")["rubric_definition"] = definition_for(problems["q1"],budgets=[4,6])
    incomplete = [dict(item) for item in correct]
    next(item for item in incomplete if item["target"] == "reference_answer")["text_value"] = "(a) Only the first subpart."
    provider = Provider([json.dumps({"candidates": incomplete}), json.dumps({"candidates": correct})])
    result = await generate_major_question_materials(problems_data=problems,
        requested_targets=requested_major_question_materials(problems), test_case_count=6,
        provider=provider, reporter=ProgressReporter("format-test"))
    assert len(provider.calls) == 2
    assert "(b)" in next(item.text_value for item in result if item.target == "reference_answer")


@pytest.mark.asyncio
async def test_invalid_repair_stops_without_a_third_generation():
    provider = Provider(["invalid", "invalid", valid()])
    with pytest.raises(StructuredOutputInvalidError):
        await generate(provider)
    assert len(provider.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_partial", [False, True])
@pytest.mark.parametrize("repair_succeeds", [False, True])
async def test_malformed_unicode_retries_before_accepting_generated_materials(allow_partial, repair_succeeds):
    broken = (r'{"candidates":[{"target_id":"q1:reference_answer","q_id":"q1",'
              r'"target":"reference_answer","text_value":"\u8bbe $\\mathbb{Z}$ \uffa"}]}')
    answer = '设 $\\bar{a} \\in \\mathbb{Z}/n\\mathbb{Z}$。'
    corrected = json.dumps({"candidates": [{"target_id": "q1:reference_answer", "q_id": "q1",
        "target": "reference_answer", "text_value": answer}]})
    provider = Provider([broken, corrected if repair_succeeds else broken])
    call = generate_missing_question_materials(
        {"q1": {"stem": "Prove residue-class multiplication is associative.", "max_score": 10}},
        [{"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer"}],
        6, provider, allow_partial=allow_partial)
    if repair_succeeds:
        assert (await call)[0].text_value == answer
    else:
        with pytest.raises(StructuredOutputInvalidError):
            await call
    assert len(provider.calls) == 2
    assert provider.calls[0][1] is provider.calls[1][1]
    assert broken not in provider.calls[1][-1].content


@pytest.mark.asyncio
async def test_transient_and_format_attempts_share_three_call_limit(monkeypatch):
    async def no_sleep(_seconds):
        pass
    monkeypatch.setattr(structured_llm._ainvoke_with_retry.retry, "sleep", no_sleep)
    provider = Provider([RuntimeError("503 unavailable"), "invalid", RuntimeError("503 unavailable"), valid()])
    with pytest.raises(structured_llm.TransientLLMError):
        await generate(provider)
    assert len(provider.calls) == 3


@pytest.mark.asyncio
async def test_third_attempt_invalid_output_does_not_get_a_fresh_repair_budget(monkeypatch):
    async def no_sleep(_seconds):
        pass
    monkeypatch.setattr(structured_llm._ainvoke_with_retry.retry, "sleep", no_sleep)
    provider = Provider([RuntimeError("503 unavailable"), RuntimeError("503 unavailable"), "invalid", valid()])
    with pytest.raises(StructuredOutputInvalidError):
        await generate(provider)
    assert len(provider.calls) == 3


@pytest.mark.asyncio
async def test_function_question_adapts_plain_cases_without_a_second_call():
    def response(case):
        return json.dumps({"candidates": [{"target_id": "q1:test_cases", "q_id": "q1",
            "target": "test_cases", "test_cases": [{**case, "input": f"[{i},{i}]"} for i in range(10)]}]})
    provider = Provider([
        response({"input": "[0,0]", "expected_output": "[0.5,0.5]"}),
    ])
    result = await generate_missing_question_materials(
        {"q1": {"stem": "Implement the function.\n```python\ndef stable_softmax(xs):\n    ...\n```\nxs is a list of numbers.", "max_score": 10,
                 "solution_code": "import math\ndef stable_softmax(xs):\n    exps = [math.exp(x-max(xs)) for x in xs]\n    return [x/sum(exps) for x in exps]"}},
        [{"target_id": "q1:test_cases", "q_id": "q1", "target": "test_cases"}], 6, provider)
    assert len(provider.calls) == 1
    case = result[0].test_cases[0]
    assert len(result[0].test_cases) == 10
    assert case.input == "[0,0]" and case.expected_return == "[0.5, 0.5]"
    assert case.function_args == [[0, 0]]
    assert case.io_mode == "function"
    assert case.source == "llm_generated"


@pytest.mark.asyncio
async def test_stdin_program_keeps_stdin_cases_without_extra_generation():
    provider = Provider([json.dumps({"candidates": [{"target_id": "q1:test_cases", "q_id": "q1",
        "target": "test_cases", "test_cases": [{"input": f"{i+2}\n3", "expected_output": "wrong"} for i in range(10)]}]})])
    result = await generate_missing_question_materials(
        {"q1": {"stem": "Read two integers from stdin and print their sum.", "max_score": 10,
                 "solution_code": "a=int(input()); b=int(input()); print(a+b)"}},
        [{"target_id": "q1:test_cases", "q_id": "q1", "target": "test_cases"}], 6, provider)
    assert len(provider.calls) == 1
    assert result[0].test_cases[0].input == "2\n3"
    assert result[0].test_cases[0].expected_output == "5\n"
    assert result[0].test_cases[0].function_name is None


@pytest.mark.asyncio
async def test_schema_repair_names_invalid_fields_and_omits_source_values():
    provider = Provider([
        json.dumps({"candidates": [{"target_id": "q1:reference_answer", "q_id": "q1",
                                   "target": "private free-form sentence"}]}),
        json.dumps({"candidates": [{"target_id": "q1:reference_answer", "q_id": "q1",
                                   "target": "reference_answer", "text_value": "42"}]}),
    ])
    result = await generate(provider)
    assert result[0].text_value == "42" and len(provider.calls) == 2
    repair = provider.calls[1][-1].content
    assert '"path": ["candidates", 0, "target"]' in repair and "literal_error" in repair
    assert "private free-form sentence" not in repair


def test_schema_diagnostics_redact_unknown_dictionary_keys_and_values():
    from pydantic import BaseModel, ConfigDict

    from backend.tools.structured_llm import StructuredOutputInvalidError, extract_and_parse_json

    class Decision(BaseModel):
        model_config = ConfigDict(extra="forbid")
        accepted: bool

    with pytest.raises(StructuredOutputInvalidError) as failure:
        extract_and_parse_json(json.dumps({"accepted": "secret_value", "secret_key": True}), Decision)
    issues = json.loads(failure.value.repair_context)["invalid_fields"]
    assert {tuple(item["path"]) for item in issues} == {("accepted",), ("<key>",)}
    assert "secret" not in failure.value.repair_context


@pytest.mark.asyncio
async def test_single_bare_ledger_binds_only_to_a_single_known_part(monkeypatch):
    # Exercise bare-ledger identity binding before the independently tested proof refinement.
    from unittest.mock import AsyncMock
    from backend.services import proof_rubric
    monkeypatch.setattr(proof_rubric, "prepare_proof_steps", AsyncMock(return_value=None))
    from backend.agents.incremental_question_preparation import _rows

    target = dict(q_id="q1", target="criterion", target_id="q1:criterion")
    raw = dict(total_pts=10, parts=[], steps=[{"id": "s", "total_pts": 10, "criterion": "证明所求恒等式"}],
               alternative={"maximum": {"points": 8}, "deduct_per_error": 2})
    def provider():
        return Provider([json.dumps({"candidates": [{**target, "rubric_definition": {"part_rubric": raw}}]})])
    question = dict(number="7", type="推理题", stem="证明恒等式。", reference_answer="逐项展开。", max_score=10)
    feedback = {}
    candidate, = await generate_missing_question_materials(_rows([question]), [target], 1, provider(),
                                                           allow_partial=True, repair_feedback=feedback)
    part, = candidate.rubric_draft["plan"]["part_rubric"]["parts"]
    assert part["steps"][0]["total_pts"] == 10
    assert part["alternative"]["maximum"] == {"points": 8.0}
    for stem in ["证明下列结论。\n(1) 证明 A。\n(2) 证明 B。", "证明恒等式。"]:
        if stem == question["stem"]:
            raw["deductions"] = [{"id": "d", "criterion": "独立错误", "deduct_pts": 2}]
        assert not await generate_missing_question_materials(_rows([{**question, "stem": stem}]), [target],
            1, provider(), allow_partial=True, repair_feedback=feedback)
        assert feedback[target["target_id"]]


@pytest.mark.asyncio
async def test_changed_validation_failure_uses_remaining_attempt_with_only_latest_feedback(monkeypatch):
    from pydantic import BaseModel

    class Answer(BaseModel):
        first: int
        second: int

    def validate(answer):
        field = "first" if answer.first != 4 else "second" if answer.second != 7 else None
        if field:
            error = StructuredOutputInvalidError("The answer conflicts with the given inputs.")
            error.repair_context = f"{field}: compute from the original evidence."
            raise error

    monkeypatch.setattr(structured_llm.settings, "llm_max_retries", 3)
    provider = Provider(['{"first": 0, "second": 0}', '{"first": 4, "second": 0}', '{"first": 4, "second": 7}'])
    result, usage = await structured_llm.structured_llm_call(
        provider, system_prompt="Check the two fields.", user_prompt="Original evidence: 4 and 7.",
        output_model=Answer, validate_output=validate)
    assert result.model_dump() == {"first": 4, "second": 7}
    assert len(provider.calls) == 3 and usage.duration_ms == 3
    assert "first: compute" in provider.calls[1][-1].content
    assert "second: compute" in provider.calls[2][-1].content
    assert "first: compute" not in provider.calls[2][-1].content
    assert provider.calls[2][:-1] == provider.calls[0]


@pytest.mark.asyncio
async def test_same_validation_failure_stops_and_a_new_call_starts_clean(monkeypatch):
    from pydantic import BaseModel

    class Answer(BaseModel):
        value: int

    monkeypatch.setattr(structured_llm.settings, "llm_max_retries", 3)
    provider = Provider(['{"wrong":1}', '{"wrong":2}', '{"value":3}'])
    kwargs = dict(system_prompt="Return value.", user_prompt="Original evidence.", output_model=Answer)
    with pytest.raises(StructuredOutputInvalidError):
        await structured_llm.structured_llm_call(provider, **kwargs)
    assert len(provider.calls) == 2
    parsed, _ = await structured_llm.structured_llm_call(provider, **kwargs)
    assert parsed.value == 3 and len(provider.calls) == 3
    assert provider.calls[2] == provider.calls[0]
