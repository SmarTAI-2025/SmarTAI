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
