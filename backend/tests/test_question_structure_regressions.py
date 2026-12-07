"""Scoped regression tests preserved from PR 79."""
import pytest
from backend.services.question_structure import build_major_question_structure, summarize_rubric_points


@pytest.mark.parametrize("stem", [
    "Let f(a)=a and f(b)=b. Prove continuity.",
    "Let f (a) = a and f (b) = b. Prove continuity.",
    "Compute g(1) + g(2).",
])
def test_function_arguments_are_not_subpart_labels(stem):
    structure = build_major_question_structure({"number": "1", "stem": stem}, major_order=0)
    assert structure.subparts == []
    assert structure.shared_stem == stem


@pytest.mark.parametrize("criterion", [
    "(a) 4分，漏步骤扣1分；(b) 6分",
    "(a) 4 points; deduct 1 point for a missing step. (b) 6 points",
    "(a) 方法2分、结果2分，错误减去1分；(b) 证明6分",
    "(a) 4 points, subtract 0.5 points for a missing unit; (b) 6 points",
])
def test_penalties_do_not_increase_subpart_maximum(criterion):
    structure = build_major_question_structure(
        {"number": "1", "stem": "(a) Calculate. (b) Prove."}, major_order=0)
    summary = summarize_rubric_points(criterion, 10, structure)
    assert summary.is_valid
    assert summary.total_points == "10"
    assert [item.points for item in summary.items] == ["4", "6"]


@pytest.mark.parametrize("criterion", [
    "(a) 方法2分，结果2分；第(a)小问若沿用前一步错值但本步正确，得1分。其他正确解法最高4分，最低0分；(b) 6分",
    "(a) method 2 points + result 2 points; Part (a): following an earlier error earns 1 point. Alternative methods receive at most 4 points; (b) 6 points",
])
def test_conditional_awards_do_not_increase_or_duplicate_part_budgets(criterion):
    structure = build_major_question_structure(
        {"number": "1", "stem": "(a) Calculate. (b) Prove."}, major_order=0)
    summary = summarize_rubric_points(criterion, 10, structure)
    assert summary.is_valid and summary.total_points == "10"
    assert [item.points for item in summary.items] == ["4", "6"]


def test_unitemized_follow_through_rule_defers_to_semantic_compilation():
    structure = build_major_question_structure(
        {"number": "1.8", "stem": "\n".join(f"({i}) Calculate." for i in range(1, 9))}, major_order=0)
    criterion = ("本题满分10分，8个小问各1.25分，均按步骤给分：正确分析循环次数得0.5分，得出正确语句频度得0.75分。"
                 "第(1)小问第二步若方法正确但沿用前一步错值，得0.25分。"
                 "其他正确解法每小问最高1.25分，每个独立错误扣0.5分，最低0分。")
    summary = summarize_rubric_points(criterion, 10, structure)
    assert summary.is_valid and not summary.has_explicit_subpart_points


def test_repository_edit_rebuilds_stale_structure_without_discarding_other_source_metadata():
    from backend.db.assignment_repository import _normalise_question_source
    original = build_major_question_structure(
        {"number": "1", "stem": "(a) Calculate. (b) Prove."}, major_order=0)
    source = _normalise_question_source(
        {"origin": "uploaded", "presentation": {
            "question_structure": original.model_dump(),
            "recognition_evidence": {"artifact_file_id": "synthetic-artifact"},
        }},
        number="2", order_index=3, stem="One new question without subparts.",
        criterion="Correct reasoning earns credit.", max_score=10)
    metadata = source["presentation"]["question_structure"]
    assert metadata["major_number"] == "2"
    assert metadata["major_order"] == 3
    assert metadata["subparts"] == []
    assert metadata["shared_stem"] == "One new question without subparts."
    assert metadata["review_status"] == "needs_review"
    assert source["origin"] == "uploaded"
    assert source["presentation"]["recognition_evidence"]["artifact_file_id"] == "synthetic-artifact"


@pytest.mark.parametrize("numbers", [("1(a)", "1(b)"), ("(a)", "(b)")])
def test_collapsing_subparts_preserves_first_uploaded_material_label(numbers):
    from backend.services.question_structure import annotate_major_question_structures
    rows = {
        "q1": {"number": numbers[0], "stem": "Calculate.", "type": "计算题",
               "criterion": "4分", "reference_answer": "first solution"},
        "q2": {"number": numbers[1], "stem": "Prove.", "type": "推理题",
               "criterion": "6分", "reference_answer": "second solution"},
        "q3": {"number": "2", "stem": "Explain.", "type": "概念题"},
    }
    result = annotate_major_question_structures(rows)
    assert list(result) == ["q1", "q2"]
    first = result["q1"]
    assert first["criterion"].startswith("(a)")
    assert first["reference_answer"].startswith("(a)")
    summary = summarize_rubric_points(first["criterion"], 10, first["question_structure"])
    assert summary.is_valid and summary.total_points == "10"


def test_selected_printed_parts_can_omit_intervening_or_initial_labels():
    from backend.services.question_structure import build_major_question_structure
    for stem, expected in [
        ("Measure the following:\n(b) Width.\n(d) Height.", ["(b)", "(d)"]),
        ("Differentiate the following:\n（3）$f(x)=x^2$.", ["(3)"]),
        ("Evaluate f(a) and compare it to (3) times the input.", []),
        ("Compare (a) width,\n(b) height,\n(c) depth.", ["(a)", "(b)", "(c)"]),
    ]:
        structure = build_major_question_structure({"number": "2", "stem": stem}, major_order=0)
        assert [part.label for part in structure.subparts] == expected
