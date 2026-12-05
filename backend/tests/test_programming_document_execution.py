import asyncio
import json
from unittest.mock import AsyncMock

import fitz
import pytest

from backend.llm.providers import LLMResponse
from backend.models import ProblemInfo, StudentAnswerInfo, TestCase as Case
from backend.services import task_facade
from backend.services.programming_submission_mapping import PYTHON_FLAG
from backend.skills import programming
from backend.tests.test_ocr_mounted_routes import client_registry, headers
from backend.tests.test_programming_run_evidence import grade, question, submission
from backend.tests.test_programming_scoring_contract import fixed_provider, response
from backend.tests.test_recognition_reader import ResponseMock
from backend.tests.test_submission_incremental import _claim
from backend.tests.test_programming_source_answers import seed
from backend.tools.code_interpreter import run_sandbox


SOURCE = (
    "from operator import add\n\n"
    "def total(a, b):\n"
    "    # Preserve the helper and the entire function body.\n"
    "    return add(a, b)\n"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("fence", ["```python", "~~~", ""])
async def test_grading_executes_program_between_document_explanations(fence):
    code = f"{fence}\n{SOURCE}{fence[:3]}\n" if fence else SOURCE
    text = "1. First, add the two arguments using a helper.\n" + code + "总耗时为 $O(1)$。"
    answer = submission(text)
    cases = [Case(io_mode="function", function_args=args, expected_return=expected)
             for args, expected in [([2, 3], "5"), ([-2, 2], "0")]]
    problem = question(cases)
    problem.stem = "Write a Python function that returns the sum of two integers."
    result = await grade(problem, "student", None, run_sandbox, answer)
    assert (result.status, result.reason) == ("executed", "")
    assert result.report.total_count == result.report.passed_count == 2
    assert result.code == SOURCE and answer.content == text


@pytest.mark.asyncio
async def test_document_stdin_program_keeps_setup_loop_and_output():
    code = "n = int(input())\ntotal = 0\nfor i in range(n):\n    total += i\nprint(total)\n"
    answer = submission("T = $O(n)$，因为只需一次遍历。\n" + code + "This uses constant space.")
    problem = question([Case(io_mode="stdin", input="4", expected_output="6")])
    problem.stem = "Read n from stdin and print the sum of integers 0 through n-1."
    result = await grade(problem, "student", None, run_sandbox, answer)
    assert result.code == code
    assert result.report.total_count == result.report.passed_count == 1


@pytest.mark.parametrize("fence", ["```py", ""])
def test_document_math_and_prose_surround_the_same_verbatim_excerpt(fence):
    from backend.services.programming_runs import _source

    program = "# Keep this comment\r\n" + SOURCE.replace("\n", "\r\n") + "# End comment\r\n"
    wrapped = f"{fence}\r\n{program}```\r\n" if fence else program
    text = "Question 7\r\n先把两个整数相加\r\n" + wrapped + "$$\r\nT = O(1)\r\n$$"
    assert _source(text, question_number="7") == program


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "Two possible solutions follow.\n```py\n" + SOURCE + "```\n```py\n" + SOURCE + "```",
    "My solution follows.\nQuestion 8: alternative\n```python\n" + SOURCE + "```",
    "print(0)\nHere is the rest.\n```py\n" + SOURCE + "```",
    "My implementation follows.\n# Q8\n" + SOURCE,
])
async def test_grading_does_not_choose_between_unclear_document_programs(text):
    result = await grade(question(), "student", None, None, submission(text))
    assert result.reason == "programming_mapping_invalid" and result.report is None


@pytest.mark.asyncio
async def test_source_attachment_with_prose_is_tested_verbatim():
    answer = submission("This text belongs to the source file.\n" + SOURCE)
    answer.flag = [PYTHON_FLAG]
    problem = question([Case(io_mode="function", function_name="add", function_args=[2, 3], expected_return="5")])
    result = await grade(problem, "student", None, run_sandbox, answer)
    assert result.code == answer.content
    assert result.report.results[0].exit_reason == "syntax_error"


def test_pdf_keeps_full_answer_for_rubric_and_runs_only_the_program(client_registry, monkeypatch):
    stem = "Write a Python function to add two integers. Explain its running time."
    problem = ProblemInfo(q_id="q2", number="2", type="programming", stem=stem, max_score=10,
                          criterion="Award 6 points for the sum and 4 for the complexity explanation.",
                          test_cases=[Case(io_mode="function", function_args=pair, expected_return=value)
                                      for pair, value in [([2, 3], "5"), ([1, -1], "0")]])
    intro = "I add the two arguments using the standard library."
    conclusion = "I think the time required is $O(n)$."
    written = f"{intro}\n{SOURCE}{conclusion}"
    with fitz.open() as pdf:
        pdf.new_page().insert_text((36, 48), "Question 2\n" + written, fontname="courier")
        original = pdf.tobytes()
    # Fixed OCR and structuring at the model boundary; upload, persistence,
    # rubric input construction and both Python case executions are real.
    answer = StudentAnswerInfo(q_id="q2", number="2", type="programming",
                               content=f"{intro}\n```python\n{SOURCE}```\n{conclusion}")
    client, registry = client_registry
    owner, task = seed(stem)
    monkeypatch.setattr(task_facade, "_registry_for_owner", lambda _: registry)
    monkeypatch.setattr(registry.provider, "supports_vision", True, raising=False)
    transcription = LLMResponse(content="Question 2\n" + written, provider=registry.provider.provider_id,
                                model="offline", duration_ms=1, input_tokens=0, output_tokens=0)
    monkeypatch.setattr(registry.provider, "ainvoke_vision", ResponseMock(return_value=transcription), raising=False)
    structured = {"stu_id": "S1", "stu_name": "Alice", "stu_ans": [answer.model_dump()]}
    monkeypatch.setattr(registry.provider, "ainvoke", AsyncMock(return_value=response(structured)))
    uploaded = client.post(f"/tasks/{task}/parse_submissions", headers=headers(owner),
                           files={"file": ("S1_Alice.pdf", original, "application/pdf")})
    assert uploaded.status_code == 200
    asyncio.run(task_facade.run_durable_submission_recognition(_claim(owner, uploaded.json()["job_id"])))
    snapshot = client.get(f"/tasks/{task}", headers=headers(owner)).json()
    saved, = snapshot["student_data"]["S1"]["stu_ans"]
    assert saved["content"] == answer.content

    scorer = fixed_provider(response({"max_score": 10, "confidence": 1, "steps": [
        {"step_no": 1, "desc": "Computes the required sum.", "score": 6, "max_points": 6, "is_correct": True},
        {"step_no": 2, "desc": "The complexity estimate is incorrect.", "score": 1, "max_points": 4,
         "is_correct": False, "deduction_basis": {"source_quote": conclusion}},
    ]}))
    sandbox = AsyncMock(wraps=run_sandbox)
    monkeypatch.setattr(programming, "run_sandbox", sandbox)
    vote = asyncio.run(programming.ProgrammingSkill(scorer).grade(problem, StudentAnswerInfo.model_validate(saved)))
    sandbox.assert_awaited_once()
    assert sandbox.await_args.args[0] == SOURCE
    assert vote.programming_evidence.teacher_tests.model_dump() == {"passed": 2, "total": 2}
    scorer.ainvoke.assert_awaited_once()
    inputs = json.loads(scorer.ainvoke.await_args.args[0][1].content)
    assert inputs["submitted_answer"] == saved["content"] and inputs["submitted_source"] == SOURCE
    assert [step.score for step in vote.steps] == [6, 1] and vote.score == 7
    assert vote.programming_evidence.partial_check is None
