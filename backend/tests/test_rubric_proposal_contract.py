"""Synthetic regression for observed misplaced metadata; no saved raw response."""
import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from backend.agents.ingest_agent import generate_missing_question_materials
from backend.services.rubric_drafts import (
    RubricDefinition, generated_rubric, source_bound_definition, written_proposal_schema,
)
from backend.tests.test_rubric_missing_points import sample, accepted
from backend.tests.test_question_material_format_repair import Provider


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [True, False])
async def test_misplaced_source_metadata_keeps_scores_without_regeneration(partial):
    row, raw = sample()
    raw["part_rubric"]["parts"][0].update(rubric_origin="teacher", teacher_gaps=[])
    before = deepcopy(raw)
    provider = Provider([json.dumps({"candidates": [{"target_id": "q1:criterion", "rubric_definition": raw}]})])
    result = await generate_missing_question_materials({"q1": row},
        [dict(target_id="q1:criterion", q_id="q1", target="criterion")], 6, provider, allow_partial=partial)
    assert len(result) == len(provider.calls) == 1
    rules = result[0].rubric_draft["plan"]["part_rubric"]
    assert rules["rubric_origin"] == "ai"
    assert [s["total_pts"] for s in rules["parts"][0]["steps"]] == [2, 1, 2]
    assert raw == before
    sent = json.loads(provider.calls[0][0].content.split("Rubric definition schema:\n")[1])
    expected = written_proposal_schema(teacher_rubric=False)
    assert "use_primary" not in sent["$defs"]["Alternative"]["properties"]
    assert "use_primary" in written_proposal_schema()["$defs"]["Alternative"]["properties"]
    expected["$defs"]["PartRubric"]["properties"]["parts"].update(minItems=1, maxItems=1)
    assert sent == expected
    for name, fields in {"PartRubric": ["rubric_origin", "teacher_rubric", "id", "stem"],
                         "RubricPart": ["origin_overrides", "subpart_id"]}.items():
        assert not set(fields) & sent["$defs"][name]["properties"].keys()


def test_advisories_move_to_question_without_overwriting_or_mutating_fields():
    row, raw = sample()
    raw["part_rubric"]["teacher_gaps"] = ["First advisory"]
    raw["part_rubric"]["parts"][0]["teacher_gaps"] = ["First advisory", "Second advisory"]
    before = deepcopy(raw)
    bound = source_bound_definition(raw, row)
    assert bound["part_rubric"]["teacher_gaps"] == ["First advisory", "Second advisory"]
    assert raw == before
    assert generated_rubric(row, RubricDefinition.model_validate(bound))[1]


@pytest.mark.parametrize("damage", [
    {"rubric_origin": {"unexpected": "object"}}, {"teacher_gaps": "not a list"},
    {"teacher_gaps": [3]}, {"teacher_gaps": [str(i) for i in range(21)]},
    {"score": 5}, {"total_pts": 4}, {"alternative": {"deduct_per_error": -1}},
])
def test_metadata_recovery_does_not_hide_bad_types_unknown_scores_or_budget_conflicts(damage):
    row, raw = sample()
    raw["part_rubric"]["parts"][0].update(damage)
    with pytest.raises(ValueError):
        accepted(row, raw)


def test_conflicting_wrapper_rules_still_fail():
    row, raw = sample()
    raw["total_pts"] = 9
    with pytest.raises(ValueError):
        accepted(row, raw)


@pytest.mark.asyncio
async def test_repair_reuses_the_simplified_contract_and_does_not_ignore_scoring_errors():
    row, raw = sample()
    broken = deepcopy(raw)
    broken["part_rubric"]["parts"][0]["steps"][0]["total_pts"] = -1
    responses = [json.dumps({"candidates": [{"target_id": "q1:criterion", "rubric_definition": r}]})
                 for r in (broken, raw)]
    provider = Provider(responses)
    candidates = await generate_missing_question_materials({"q1": row},
        [dict(target_id="q1:criterion", q_id="q1", target="criterion")], 6, provider)
    assert len(candidates) == 1 and len(provider.calls) == 2
    repair = provider.calls[1][-1].content
    assert '"rubric_origin"' not in repair and '"origin_overrides"' not in repair
    assert '"deduct_per_error"' in repair and '"alternative"' in repair
    assert '"minItems": 1' in repair and '"maxItems": 1' in repair
    repair_schema, _ = json.JSONDecoder().raw_decode(repair, repair.index("{"))
    assert repair_schema["$defs"]["Amount"] == written_proposal_schema()["$defs"]["Amount"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repair_succeeds", [True, False])
async def test_alternative_bounds_repair_only_the_units_of_the_existing_part(monkeypatch, repair_succeeds):
    from backend.agents import incremental_question_preparation as inc
    from backend.tests.test_incremental_question_preparation import setup

    _, _, _, pipeline = await setup(monkeypatch)
    row, definition = sample(total=10, amounts=(4, 2, 4))
    reference = row.pop("reference_answer")
    monkeypatch.setattr(inc, "_extract_problems_call", AsyncMock(return_value=inc._rows([row])))
    alternative = definition["part_rubric"]["parts"][0]["alternative"]
    alternative.update(maximum={"fraction": "1/1"}, minimum={"points": 0})
    rubric = {"target_id": "q1:criterion", "rubric_definition": definition}
    broken = deepcopy(rubric)
    broken["rubric_definition"]["part_rubric"]["parts"][0]["alternative"].update(
        maximum={"fraction": "1/1", "points": 7}, minimum={})
    pipeline.provider = Provider([
        json.dumps({"candidates": [broken, {"target_id": "q1:reference_answer", "text_value": reference}]}),
        *[json.dumps({"candidates": [r]}) for r in ([rubric] if repair_succeeds else [broken, broken])],
    ])
    rows = await pipeline.run()
    result = rows["q1"]
    assert result["reference_answer"] == reference
    assert bool(result["criterion"]) == repair_succeeds
    assert any(i["code"] == "generation_failed" and i["severity"] == "blocking"
               for i in result["preparation_issues"]) == (not repair_succeeds)
    assert len(pipeline.provider.calls) == (2 if repair_succeeds else 3)
    for messages in pipeline.provider.calls:
        schema = json.loads(messages[0].content.split("Rubric definition schema:\n")[1])
        assert schema["$defs"]["Amount"]["oneOf"] == [
            {"required": ["points"], "properties": {"points": {"type": "number"}}},
            {"required": ["fraction"], "properties": {"fraction": {"type": "string"}}},
        ]
    for retry in pipeline.provider.calls[1:]:
        request = json.loads(retry[1].content.split("[Generation request]\n")[1])
        assert [t["target_id"] for t in request["requested_targets"]] == ["q1:criterion"]
        assert request["known_problems"][0]["existing_reference_answer"] == reference
        feedback = request["validation_feedback"]["q1:criterion"]
        assert "alternative.maximum" in feedback and "Both points and fraction" in feedback
        assert "alternative.minimum" in feedback and "Neither points nor fraction" in feedback
        assert "after validation, not 0" not in feedback


def test_candidate_feedback_preserves_a_genuinely_short_list():
    from pydantic import ValidationError
    from backend.agents.ingest_agent import _candidate_field_feedback
    from backend.services.part_rubric import PartRubric

    _, definition = sample()
    with pytest.raises(ValidationError) as failure:
        PartRubric.model_validate({**definition["part_rubric"], "parts": []})
    assert "parts: Tuple should have at least 1 item" in _candidate_field_feedback(failure.value)
