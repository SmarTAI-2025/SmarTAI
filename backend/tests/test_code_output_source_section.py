import pytest

from backend.domain.code_output import bind_code_output, bind_recognized_code_output, recognized_question_section, stem_digest


@pytest.mark.parametrize("prefix", ["", "Question 1. ", "## Question 1. "])
def test_recover_complete_numbered_output_question_with_markdown_layout(prefix):
    body = "What is printed?\n\n```python\n# Question 3. This is a comment.\nprint(input())\n```\n\nInput: 3  4\nA. `x  `\nB. 2"
    stem = prefix + "Trace\n\n" + body
    src = "## Question 1. Trace\n\n" + body.replace("4\nA.", "4  \nA.").replace("`x  `\n", "`x  `  \n")
    doc = src + "\n\n## Question 2. A different question"
    candidate = {"form": "choice", "stdin": "3  4", "input_quote": "Input: 3  4"}
    frozen = recognized_question_section(stem, doc, "Q1")
    assert frozen == src
    descriptor = bind_recognized_code_output(candidate, stem=frozen, document=doc, number="Q1")
    assert descriptor.stem_sha256 == stem_digest(frozen)
    assert bind_code_output(descriptor.source, stem=frozen, document=frozen) == descriptor
    assert descriptor.source.stdin == "3  4  "
    assert descriptor.source.choices["A"] == "x  "
    assert descriptor.source.code.endswith("print(input())\n")
    for conflict in (doc.replace("print(input())", "print(0)"), doc.replace("3  4", "3 4"),
                     doc.replace("A. `x  `", "A. `x `"), doc.replace("What is printed?", "Choose all answers."),
                     doc.replace("Question 2.", "Question 1.")):
        assert bind_recognized_code_output(candidate, stem=stem, document=conflict, number="Q1").source is None


def test_omitted_markdown_heading_freezes_the_entire_original_section():
    body = "Choose one option.\n```python\nprint(input())\n```\nInput: 3  4  \nA. 3\nB. 4"
    original = "## Question 1. Output prediction - multiple choice\n" + body
    document = original + "\n\n## Question 2. A different question"
    stem = body.replace("4  \nA.", "4\nA.")
    source = recognized_question_section(stem, document, "Question 1")
    assert source == original
    descriptor = bind_recognized_code_output(
        {"form": "choice", "stdin": "3  4"}, stem=source, document=document, number="Question 1",
    )
    assert descriptor.source.stdin == "3  4  "
    assert bind_code_output(descriptor.source, stem=source, document=source) == descriptor
    for conflict in ("## Question 2. Output prediction\n" + stem, stem.replace("3  4", "3 4"),
                     stem.replace("Choose one option.", "Choose both."),
                     stem.replace("print(input())", "print(1)")):
        assert recognized_question_section(conflict, document, "Question 1") is None
    assert recognized_question_section(stem, document.replace("Question 2.", "Question 1."), "1") is None

@pytest.mark.asyncio
@pytest.mark.parametrize(("caption", "mode", "options"), [
    ("Output prediction - multiple choice", "choice", "\nA. 3\nB. 4"),
    ("Output prediction – fill in", "blank", ""),
    ("输出预测：简答题", "explanation", ""),
])
@pytest.mark.parametrize("candidate", [None, {"form": "choice", "code": "print(42)", "stdin": "42"}])
async def test_explicit_printed_format_binds_the_original_even_without_a_model_copy(monkeypatch, caption, mode, options, candidate):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from backend.agents import ingest_agent

    stem = f"Question 1. {caption}\nTrace the given program.\n```python\nprint(input())\n```\nInput: 3" + options
    item = {"q_id": "q1", "number": "1", "type": "推理题", "stem": stem, "code_output_candidate": candidate}
    invoke = AsyncMock(return_value=SimpleNamespace(content=json.dumps({"problems": [item]})))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", invoke)
    rows = await ingest_agent._extract_problems_call(stem, SimpleNamespace(provider_id="fixture"), partial_source=True)
    assert invoke.await_count == 1
    bound = rows["q1"]["code_output"]["source"]
    assert (bound["form"], bound["code"], bound["stdin"]) == (mode, "print(input())\n", "3")


def test_typed_source_needs_one_original_section_and_one_literal_input():
    from backend.domain.code_output import explicitly_typed_output
    stem = "Question 2. Output prediction: fill in\n```python\nprint(input())\n```\nInput: a"
    for ambiguous in (stem+"\nInput: b", stem+"\n"+stem, stem.replace("fill in", "explain or fill in")):
        assert explicitly_typed_output(ambiguous, ambiguous, "2") is None
    assert explicitly_typed_output(stem, stem.replace("print(input())", "print(42)"), "2") is None


def test_repeated_pdf_header_between_output_exercises_preserves_the_original_program():
    from backend.domain.code_output import explicitly_typed_output

    header = "Output Tracing and Programming\nAssessment | Five questions"
    stem = ("Question 3. Output prediction - short explanation\nExplain the result.\n"
            "```python\nprint(input())\n```\nInput: 3  4")
    other = "Question 4. Explain the next program."
    doc = "\n\n".join((header, "Question 1. Another exercise", stem, header, other))
    frozen, descriptor = explicitly_typed_output(stem, doc, "3")
    assert frozen == stem
    assert descriptor.source.code == "print(input())\n"
    assert descriptor.source.stdin == "3  4"
    for changed in (
        doc.replace(header + "\n\n" + other, "Use integer division.\n\n" + other),
        doc.replace("Input: 3  4", "Input: 3 4"),
        doc.replace(header + "\n\n" + other, header + "\nExtra instruction.\n" + other),
        doc.replace("Question 4.", "Question 3."),
    ):
        assert explicitly_typed_output(stem, changed, "3") is None


@pytest.mark.parametrize("prefix", ["", "## "])
def test_whole_bold_question_title_matches_plain_title_without_normalizing_the_exercise(prefix):
    from backend.domain.code_output import explicitly_typed_output

    title = "Question 2. Output prediction - fill in"
    body = "\n\nCopy the exact output.\n```python\nprint(input())\n```\nInput: a  b"
    stem = title + body
    original = prefix + "**" + title + "**" + body
    document = original + "\n\nQuestion 3. Another exercise."
    frozen, descriptor = explicitly_typed_output(stem, document, "2")
    assert frozen == original
    assert descriptor.source.stdin == "a  b" and descriptor.source.code == "print(input())\n"
    for edited in (stem.replace("fill in", "multiple choice"), stem.replace("Copy", "Reverse"),
                   stem.replace("a  b", "a b"), stem.replace("print(input())", "print(123)")):
        assert recognized_question_section(edited, document, "2") is None


@pytest.mark.parametrize("title,repeated", [
    ("# Computing lab", "# Computing lab"),
    ("Computing lab", "**Computing lab**"),
    ("**Computing lab**", "Computing lab"),
    ("# Computing lab", "Computing lab"),
    ("Computing lab", "### **Computing lab**"),
    ("## Computing lab", "#### Computing lab"),
    ("# Computing lab", "Computing\nlab"),
    ("Computing  lab", "## Computing lab"),
])
def test_running_header_layout_after_an_omitted_title_does_not_discard_the_program(title, repeated):
    from backend.domain.code_output import explicitly_typed_output

    heading = "### Question 8. Output prediction - short explanation"
    body = "Explain the printed value.\n```python\nprint(input())\n```\nInput: a  b"
    section = heading + "\n\n" + body
    header = title + "\n\nSeries 2 | Autumn"
    footer = repeated + "\nSeries 2 | Autumn"
    document = header + "\n\nQuestion 7. First exercise\n\n" + section + "\n\n" + footer + "\n\nQuestion 9. Last exercise"
    frozen, descriptor = explicitly_typed_output(body, document, "8")
    assert frozen == section
    assert descriptor.source.code == "print(input())\n"
    assert descriptor.source.stdin == "a  b"
    for changed in (document.replace(footer, footer + "\nPrint one additional line."),
                    document.replace(footer, "# Computing lab\nSeries 3 | Autumn"),
                    document.replace(footer, "**Computing lab II**\nSeries 2 | Autumn"),
                    document.replace("a  b", "a b"), document.replace("print(input())", "print(0)")):
        assert explicitly_typed_output(body, changed, "8") is None


@pytest.mark.asyncio
async def test_problem_extraction_freezes_the_printed_exercises_on_both_sides_of_a_page_header(monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from backend.agents import ingest_agent

    def exercise(number):
        return (f"Question {number}. Output prediction - fill in\nCopy the output.\n"
                f"```python\nprint(input(), {number})\n```\nInput: a  b")

    first, second = exercise(6), exercise(7)
    teacher = f"# Autumn assessment\n\n{first}\n\nAutumn  assessment\n\n{second}"
    response = {"problems": [{"number": str(number), "stem": stem, "type": "推理题"}
                             for number, stem in [(6, first), (7, second)]]}
    invoke = AsyncMock(return_value=SimpleNamespace(content=json.dumps(response)))
    monkeypatch.setattr(ingest_agent, "ainvoke_with_retry", invoke)
    extracted = await ingest_agent._extract_problems_call(teacher, SimpleNamespace(provider_id="fixture"), partial_source=True)
    for problem, number in zip(extracted.values(), (6, 7), strict=True):
        source = problem["code_output"]["source"]
        assert problem["stem"] == exercise(number)
        assert source["code"] == f"print(input(), {number})\n"
        assert source["stdin"] == "a  b"
    assert invoke.await_count == 1
