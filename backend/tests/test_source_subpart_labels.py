import json
from unittest.mock import AsyncMock

import pytest

from backend.agents import incremental_question_preparation as inc
from backend.services.rubric_drafts import source_bound_definition
from backend.tests.test_generated_subpart_budgets import item, problem, reply
from backend.tests.test_incremental_question_preparation import persisted, setup
from backend.tests.test_question_material_format_repair import Provider
from backend.tools.structured_llm import StructuredOutputInvalidError


def unlabeled():
    envelope = json.loads(reply([item(i, 1.25) for i in range(1, 9)]))
    definition = envelope["candidates"][0]["rubric_definition"]
    parts = definition["part_rubric"]["parts"]
    for index, part in enumerate(parts, 1):
        part["id"] = f"sp{index}"
        del part["label"]
        part.pop("stem", None)
    return envelope, definition, parts


@pytest.mark.asyncio
async def test_stable_source_ids_bind_eight_unlabelled_parts_in_durable_generation(monkeypatch):
    owner, _, operation, pipeline = await setup(monkeypatch)
    source = problem(8)
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value={"q1": source}))
    envelope, _, parts = unlabeled()
    parts.reverse()
    pipeline.provider = Provider([json.dumps(envelope)] * 3)
    await pipeline.run()
    state, rows = persisted(owner, operation)
    assert state.checkpoint["preparation_counts"]["rubrics"] == 1
    assert len(pipeline.provider.calls) == 1
    assert rows["q1"]["criterion"]
    for i, part in enumerate(rows["q1"]["rubric_draft"]["plan"]["part_rubric"]["parts"], 1):
        assert (part["id"], part["label"], part["steps"][0]["total_pts"]) == (f"sp{i}", f"({i})", 1.25)
    assert not state.checkpoint["material_repair_feedback"]


@pytest.mark.parametrize("mismatch", ["unknown", "duplicate", "conflicting_label", "conflicting_identity"])
def test_unverified_source_part_names_keep_the_missing_part_diagnostic(mismatch):
    _, definition, parts = unlabeled()
    if mismatch == "conflicting_label":
        parts[0]["label"] = "(2)"
    elif mismatch == "conflicting_identity":
        parts[0]["subpart_id"] = "sp2"
        parts[1]["subpart_id"] = "sp1"
    else:
        parts[0]["id"] = "sp2" if mismatch == "duplicate" else "unknown"
    with pytest.raises(StructuredOutputInvalidError) as error:
        source_bound_definition(definition, problem(8))
    assert "(1)" in error.value.repair_context


@pytest.mark.parametrize("heading,items,expected", [
    ("Classify each (3 marks each, 9 marks total)", "1. Red\n2. Blue\n3. Green", ["(1)", "(2)", "(3)"]),
    ("概述各段（合计14分，每小问7分）", "a. 开篇\nb. 结尾", ["(a)", "(b)"]),
    ("Section 2 (9 marks total)", "1. Red\n2. Blue", []),
    ("Classify (3 points each, 9 points total)", "1. Red\n3. Green", []),
    ("Classify (2 points each, 4 points total)", "1.1 First\n1.2 Second", []),
    ("Classify (2 points each, 4 points total)", "1. Red\n3. Blue", []),
])
def test_dotted_list_requires_a_complete_scored_group(heading, items, expected):
    from backend.services.question_structure import build_major_question_structure
    row = {"number": "B", "stem": heading + "\n" + items}
    structure = build_major_question_structure(row, major_order=0)
    assert [part.label for part in structure.subparts] == expected
    assert row["stem"] == heading + "\n" + items
