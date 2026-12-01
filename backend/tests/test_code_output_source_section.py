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
