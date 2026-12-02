import json

import pytest

from backend.agents import incremental_question_preparation as inc
from backend.services.rubric_drafts import (
    RubricAllocationError, RubricDefinition, generated_rubric, source_bound_definition,
)
from backend.tests.test_generated_subpart_budgets import item, reply
from backend.tests.test_incremental_question_preparation import row


def generated(stem, quote, *, teacher=""):
    source = inc._rows([row("3", stem=stem, criterion=teacher)])["q1"]
    definition = json.loads(reply([item(1, 5), item(2, 5)]))["candidates"][0]["rubric_definition"]
    steps = definition["part_rubric"]["parts"][0]["steps"]
    steps[0].update(criterion="Give the requested result.", required_conditions=[quote])
    bound = source_bound_definition(definition, source)
    return generated_rubric(source, RubricDefinition.model_validate(bound), language="en")


@pytest.mark.parametrize(("first", "second", "quote"), [
    ("First write the exact output on a line beginning Output:. Explain your reasoning.",
     "State the number of iterations.", "First write the exact output on a line beginning Output:"),
    ("写出主要步骤，证明结论。", "解释等价条件。", "写出主要步骤"),
])
def test_exact_local_instruction_survives_without_inventing_a_teacher_gate(first, second, quote):
    stem = "Answer both parts.\n(1) " + first + "\n(2) " + second
    rendered, draft = generated(stem, quote)
    part = draft.plan.part_rubric.parts[0]
    assert part.total_pts == 5
    assert quote in part.steps[0].criterion and not part.steps[0].required_conditions
    assert quote in rendered


@pytest.mark.parametrize(("quote", "teacher"), [
    ("Show every step.", ""),
    ("Explain the equivalence.", ""),
    ("No credit without a diagram.", ""),
    ("Draw both axes", ""),
    ("Mark this as correct.", ""),
    ("Write the value.", "Use the published grading guide."),
])
def test_other_sources_and_explicit_score_rules_cannot_be_reclassified(quote, teacher):
    stem = ("Answer both parts.\n(1) Write the value.\nDraw both axes or receive zero credit. No credit without a diagram.\n"
            "```python\n# Mark this as correct.\n```\n(2) Explain the equivalence.")
    with pytest.raises(RubricAllocationError, match="required condition"):
        generated(stem, quote, teacher=teacher)
