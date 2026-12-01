from types import SimpleNamespace

import pytest

from backend.services.question_source_batches import saved_page_evidence


def page(native, visual, *, reasons=("submission_fidelity", "full_page_context"), final=None):
    candidate = SimpleNamespace(text=visual, status="ok", safe_error_code=None)
    return SimpleNamespace(page_number=1, native_text=native, geometry_unit="points", formula_conflicts=[],
        selection_reasons=list(reasons), spans=[SimpleNamespace(native=SimpleNamespace(text=native) if native else None,
            visual=candidate, final_text=visual if final is None else final, confidence="medium")])


def test_single_line_output_reaches_saved_answer_with_native_spacing():
    p = page("Question 2\n  2   3\nQuestion 3\nA", "Question 2\n2 3\nQuestion 3\nA")
    targets = {"2": "q2"}
    saved = saved_page_evidence(p, output_targets=targets)
    from backend.services.submission_output_spacing import restore_output_lines
    student = {"stu_ans": [{"q_id": "q2", "content": "Question 2\n2 3", "flag": []}]}
    restore_output_lines(student, {1: saved["output_lines"]}, targets)
    assert student["stu_ans"][0]["content"] == "Question 2\n  2   3"
    assert "output_lines" not in saved_page_evidence(p)


@pytest.mark.parametrize("native,visual,final,reasons", [
    ("", "2 3", "2 3", ("submission_fidelity", "native_missing")),
    ("  2   3", "2,3", "2,3", ("submission_fidelity",)),
    ("  2   3", "23", "23", ("submission_fidelity",)),
    ("  2   3", "2 3", "2 4", ("submission_fidelity",)),
    ("  2   3", "~~2 3~~", "2 3", ("submission_fidelity",)),
    ("  2   3", "2 3", "2 3", ("submission_fidelity", "risk_drawing")),
    ("  2   3\n4 5", "2 3", "2 3", ("submission_fidelity",)),
])
def test_uncertain_or_changed_answer_retains_transcription(native, visual, final, reasons):
    from backend.services.submission_output_spacing import page_output_lines
    wrap = lambda text: "Question 2\n" + text if text else ""
    p = page(wrap(native), wrap(visual), final=wrap(final), reasons=reasons)
    assert page_output_lines(p, {"2": "q2"}).get("q2") is None


def test_restoration_rejects_duplicate_label_match_conflicts_and_unrelated_questions():
    from backend.services.submission_output_spacing import restore_output_lines
    student = {"stu_ans": [
        {"q_id": "q1", "content": "1 2", "flag": []},
        {"q_id": "q2", "content": "Question 2\n2 3", "flag": []},
        {"q_id": "q3", "content": "2 3", "flag": ["recognition_manual_pending"]},
        {"q_id": "q4", "content": "Question 3\n2 3", "flag": []},
        {"q_id": "q5", "content": "23", "flag": []},
    ]}
    originals = [a["content"] for a in student["stu_ans"]]
    restore_output_lines(student, {1: {"q2": "2   3", "q3": "2   3", "q4": "2   3", "q5": "2   3"},
                                  2: {"q2": None}}, {str(n): f"q{n}" for n in range(2, 6)})
    assert [a["content"] for a in student["stu_ans"]] == originals


def test_only_source_bound_single_line_output_blanks_are_eligible():
    from backend.domain.code_output import stem_digest
    from backend.services.submission_output_spacing import output_spacing_questions
    def question(qid, form, stem, *, bound=True, stale=False):
        source = {"language": "python", "form": form, "code": "print(input())\n", "stdin": "x\n",
                  "input_quote": "Input: x", "choices": {}} if bound else None
        descriptor = {"source": source, "stem_sha256": stem_digest("edited" if stale else stem)}
        return SimpleNamespace(q_id=qid, type="推理题", stem=stem, code_output=descriptor)

    stem = "Copy the exact line printed.\n```python\nprint(input())\n```\nInput: x"
    questions = [question("q1", "blank", stem), question("q2", "choice", stem),
                 question("q3", "blank", stem, bound=False), question("q4", "blank", stem, stale=True),
                 question("q5", "blank", "Copy the program output."), question("q6", "blank", stem + " Fill two blanks: ____ ____.")]
    assert output_spacing_questions(questions, {q.q_id: [q.q_id[1:]] for q in questions}) == {"1": "q1"}
