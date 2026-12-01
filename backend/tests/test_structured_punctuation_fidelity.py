"""Raw model fields retain content punctuation across the shared decoding boundary."""
import json
import sqlite3

import pytest

from backend.agents.ingest_agent import ReferenceMap, _RecognizedSubmission
from backend.services.math_source_evidence import match_source_quote
from backend.skills.ocr_ingest import LLMVisionOCRSkill, OCRImage
from backend.skills.part_scoring import ErrorEvent
from backend.tests.test_ocr_provider import CapturingVisionProvider
from backend.tools.structured_llm import extract_and_parse_json


def response(value, *, trailing=False):
    data = {"stu_id": "S1", "stu_name": "Student", "stu_ans": [
        {"q_id": "q1", "number": "1", "type": "推理题", "content": value, "flag": [],
         "recognition_confidence": 1}]}
    raw = json.dumps(data)
    return raw[:-1] + ",}" if trailing else raw


def answer(raw):
    return extract_and_parse_json(raw, _RecognizedSubmission).stu_ans[0].content


@pytest.mark.parametrize("value", [
    "f'(0) = g'", '''"x"''', "SELECT 'a'", "SELECT 'a''b'", 'x = "1.5"',
    "Keep -1.5, +.25, <=, !=, a::b and Output:", "Use the exact output 'A'",
])
def test_complete_response_preserves_quoted_references_and_answers(value):
    assert answer(response(value)) == value
    assert extract_and_parse_json(json.dumps({"mapping": {"q1": value}}), ReferenceMap).mapping["q1"] == value


@pytest.mark.parametrize("trailing", [False, True])
def test_trailing_json_comma_leaves_executable_data_and_scalar_syntax_untouched(trailing):
    # The three right brackets and SQL comma below are all part of the student's query.
    query = '''SELECT '[,]' AS fixture, 'x, }' AS spelling, -1.5 AS n'''
    recovered = answer(response(query, trailing=trailing))
    assert recovered == query
    with sqlite3.connect(":memory:") as database:
        assert database.execute(recovered).fetchone() == ("[,]", "x, }", -1.5)


@pytest.mark.parametrize("outer", [False, True])
def test_raw_newline_recovery_preserves_student_markdown_fences(outer):
    value = "Question 2\n```python\nprint('[,]')\n```"
    raw = response(value).replace(r"\n", "\n")
    if outer:
        raw = "```json\n" + raw + "\n```"
    assert answer(raw) == value


def test_strict_validation_keeps_inner_text_and_rejects_unclosed_transport_fence():
    raw = json.dumps({"mapping": {"q1": '"-1.5"'}})
    parsed = extract_and_parse_json("```json\n" + raw + "\n```", ReferenceMap, require_complete=True)
    assert parsed.mapping == {"q1": '"-1.5"'}
    with pytest.raises(ValueError):
        extract_and_parse_json("```json\n" + raw, ReferenceMap, require_complete=True)


@pytest.mark.parametrize("program", [
    r"""SELECT 'a\nb' AS payload""", r"""SELECT value FROM t WHERE value = '\n'""",
    r"""x = '\n' + '\mu'""", "~~~sql\n" + r"""SELECT '\mu', 'a\nb'""" + "\n~~~"
])
def test_literal_escapes_are_data_inside_sql_and_program_text(program):
    assert answer(response(program)) == program


def test_proof_source_quote_is_matched_in_its_original_form_while_reason_renders_math():
    original = r"Student prints \n in the character sequence."
    raw = json.dumps({"id": "e", "rule_id": "deduct", "evidence": original, "origin_quote": original,
                      "reason": r"Compare \(x-y\) with the target."})
    event = extract_and_parse_json(raw, ErrorEvent)
    assert event.evidence == event.origin_quote == original
    assert match_source_quote(original, event.origin_quote).text == original
    assert event.reason == "Compare $x-y$ with the target."


@pytest.mark.asyncio
async def test_plain_vision_response_preserves_transcribed_apostrophe_and_math_rendering():
    provider = CapturingVisionProvider()
    provider.response_content = r"Differentiate \(f(x)\); the result is g'"
    result = await LLMVisionOCRSkill(provider).recognize_images(
        [OCRImage(data=b"synthetic", media_type="image/png")], "submissions")
    assert result.text == "Differentiate $f(x)$; the result is g'"


def test_frozen_program_inputs_choices_and_nested_function_arguments_are_exact_data():
    from backend.domain.code_output import CodeOutputSource
    from backend.models import TestCase as ProgrammingCase

    # A literal backslash+n and TAB followed by 'imes' must both reach the program unchanged.
    literal, control = r"\n", "$" + chr(9) + "imes$"
    runtime = dict(input="", expected_output="", function_name="f",
                   function_args=[literal, {"nested": [control]}], function_kwargs={"option": literal},
                   expected_return=repr(literal))
    result = extract_and_parse_json(json.dumps(runtime), ProgrammingCase)
    assert result.function_args == runtime["function_args"]
    assert result.function_kwargs == runtime["function_kwargs"]
    assert result.expected_return == runtime["expected_return"]
    descriptor = dict(form="choice", language="python", code="print(input())",
                      stdin=literal, input_quote="Input: " + literal, choices={"A": literal, "B": control})
    assert extract_and_parse_json(json.dumps(descriptor), CodeOutputSource).model_dump() == descriptor


def test_decorated_json_keys_leave_teacher_rule_and_required_literal_intact():
    from backend.services.part_rubric import PointStep

    raw_rule = '2 points for a line beginning Output: and reporting "-1.5"'
    data = {"id": "output", "criterion": raw_rule, "source_quote": raw_rule, "total_pts": 2}
    raw = json.dumps(data)
    decorated = raw.replace('"criterion":', '- `criterion`:').replace('"total_pts":', '* `total_pts`:')
    for candidate in (raw, decorated):
        step = extract_and_parse_json(candidate, PointStep)
        assert step.criterion == step.source_quote == raw_rule
        assert step.id == "output" and step.total_pts == 2


def test_sql_and_literal_tokens_do_not_disable_math_formatting_in_nearby_prose():
    from backend.tools.structured_llm import format_math_and_quotes

    raw = r"""For x = '\n', compare \(y-z\)."""
    assert format_math_and_quotes(raw) == r"""For x = '\n', compare $y-z$."""


@pytest.mark.parametrize("wrapper", ["'", '"'])
def test_redundant_quotes_around_a_rejected_enum_do_not_strip_answer_or_comment(wrapper):
    from backend.skills.part_scoring import StepDecision
    from backend.tools.structured_llm import StructuredOutputInvalidError

    data = dict(id="s1", outcome=wrapper+"earned"+wrapper, evidence='"x"', reason="The target is g'")
    result = extract_and_parse_json(json.dumps(data), StepDecision)
    assert result.outcome == "earned" and result.evidence == '"x"' and result.reason == "The target is g'"
    for invalid in (wrapper+"earned", wrapper+"unknown"+wrapper):
        with pytest.raises(StructuredOutputInvalidError):
            extract_and_parse_json(json.dumps({**data, "outcome": invalid}), StepDecision)
    with pytest.raises(ValueError):
        extract_and_parse_json(json.dumps(data), StepDecision, require_complete=True)
