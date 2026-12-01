import pytest

from backend.services.rubric_drafts import RubricAllocationError, RubricDefinition, generated_rubric, saved_draft
from backend.tests.test_teacher_frozen_allocations import make_row, proposed


def award_task(target, values, amounts=None, answers=None):
    amount = "1.5"
    sentence = f"{amount} points for each correct {target}, in order: {', '.join(values)}."
    row = make_row("4 points for verifying the method. " + sentence)
    raw = proposed()
    steps = [dict(id="method", criterion="verifying the method", total_pts=4,
                  source_quote="4 points for verifying the method")]
    for n, (value, pts) in enumerate(zip(answers or values, amounts or [1.5] * len(values))):
        steps.append(dict(id=f"t{n}", criterion=f"The {target} is {value}.", total_pts=pts, source_quote=sentence))
    raw["parts"][0]["steps"] = steps
    return row, raw, sentence


@pytest.mark.parametrize("target,values", [
    ("running total", ["-5", "-1", "-4", "-2"]),
    ("root", ["-2.5", "-0.25", "1.5", "4"]),
    ("coordinate", ["2", "1", "4", "3"]),
])
def test_explicit_ordered_teacher_values_freeze_individual_awards(target, values):
    row, raw, sentence = award_task(target, values)
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw))
    frozen = draft.plan.part_rubric.parts[0].steps[1:]
    assert draft.plan.original_criterion == row["criterion"]
    assert [s.total_pts for s in frozen] == [1.5] * 4
    assert [s.source_quote for s in frozen] == [sentence] * 4
    assert [s.criterion for s in frozen] == [f"correct {target} ({n}) = {v}" for n, v in enumerate(values, 1)]
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})


@pytest.mark.parametrize("fault", ["rate", "missing", "swapped", "wrong_sign", "two_targets", "unquoted",
                                   "partial_quote", "unlisted", "duplicate_target", "conditional",
                                   "unfunded_remainder", "exception", "incidental_number"])
def test_ordered_award_requires_the_complete_unambiguous_teacher_list(fault):
    values = ["-5", "-1", "-4", "-2"]
    if fault == "duplicate_target":
        values[1] = values[0]
    row, raw, sentence = award_task("running total", values)
    steps = raw["parts"][0]["steps"]
    if fault == "rate":
        steps[1]["total_pts"], steps[2]["total_pts"] = 1.25, 1.75
    elif fault == "missing":
        steps.pop()
        steps[0]["total_pts"] += 1.5
    elif fault == "swapped":
        steps[1], steps[2] = steps[2], steps[1]
    elif fault == "wrong_sign":
        steps[1]["criterion"] = "The running total is 5."
    elif fault == "two_targets":
        steps[1]["criterion"] = "The running total is -5 or -1."
    elif fault == "incidental_number":
        steps[1]["criterion"] = "Starting with -5, the running total is 17."
    elif fault == "unfunded_remainder":
        row["criterion"] = sentence
        steps[0]["source_quote"] = ""
    elif fault == "exception":
        row["criterion"] += " Except when the initial value is negative."
    elif fault == "unquoted":
        steps[1]["source_quote"] = ""
    elif fault == "partial_quote":
        steps[1]["source_quote"] = "1.5 points for each correct running total"
    elif fault in ("unlisted", "conditional"):
        replacement = ("1.5 points for each correct running total." if fault == "unlisted" else
                       "Only if the proof is complete, " + sentence)
        row["criterion"] = row["criterion"].replace(sentence, replacement)
        for step in steps[1:]:
            step["source_quote"] = replacement
    with pytest.raises(RubricAllocationError):
        generated_rubric(row, RubricDefinition(part_rubric=raw))
