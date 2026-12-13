"""Unknown teacher semantics need bounded evidence, never an assumed zero."""
import json
from copy import deepcopy

import pytest

from backend.domain.errors import ValidationError
from backend.llm.providers import LLMResponse
from backend.services.rubric_drafts import compile_parts_draft, saved_draft
from backend.tests.test_teacher_frozen_allocations import make_row, proposed


class PolicyProvider:
    provider_id = "synthetic:policy"
    model = "fixture"
    def __init__(self, candidate, *, verdict="consistent", wrong_quote=False, part_limits=None):
        self.candidate, self.verdict, self.wrong_quote = candidate, verdict, wrong_quote
        self.part_limits = part_limits
        self.calls = []

    async def ainvoke(self, messages, **kwargs):
        self.calls.append(messages)
        request = json.loads(messages[1].content)
        if "policies_to_verify" in request:
            result = {"checks": [{"policy_id": item["policy_id"],
                **({"part_limits": self.part_limits if self.part_limits is not None else
                    {part["id"]: {} for part in item["candidates"]}}
                   if item["type"] == "shared_primary_deductions" else {}),
                "source_quote": "invented quotation" if self.wrong_quote else item.get("source_quote"),
                "verdict": self.verdict, "reason": "The one fifth rule requires an unconditional two point floor."}
                for item in request["policies_to_verify"]]}
        else:
            result = {"part_rubric": self.candidate}
        return LLMResponse(content=json.dumps(result, ensure_ascii=False), model="fixture", provider="synthetic", duration_ms=1)


def unknown_floor():
    row = make_row("非空作答最低分按满分的五分之一计算")
    raw = proposed()
    raw["nonblank_floor"] = {"pts": 2}
    return row, raw


@pytest.mark.asyncio
async def test_unknown_policy_is_verified_once_and_survives_cache_and_run_snapshot():
    from backend.services.math_grading_context import MATH_GRADING_ENGINE_VERSION, plans_from_snapshots
    row, raw = unknown_floor()
    provider = PolicyProvider(raw)
    draft = await compile_parts_draft(row, provider)
    assert len(provider.calls) == 2
    assert draft.plan.part_rubric.nonblank_floor.resolve(10) == 2
    assert len(draft.semantic_policy_checks) == 1
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")}) is not None
    manifest = {"math_grading_engine_version": MATH_GRADING_ENGINE_VERSION,
                "math_rubric_plans": {"q1": draft.plan.model_dump(mode="json")}}
    assert "q1" in plans_from_snapshots(manifest, [], for_grading=True)
    changed = deepcopy(manifest)
    changed["math_rubric_plans"]["q1"]["part_rubric"]["nonblank_floor"] = {"pts": 0}
    assert not plans_from_snapshots(changed, [], for_grading=True)
    assert len(provider.calls) == 2  # Loading a frozen version does no semantic work.


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["inconsistent", "uncertain"])
async def test_audit_cannot_approve_unfaithful_or_uncertain_rule(verdict):
    row, raw = unknown_floor()
    raw["nonblank_floor"] = {"pts": 0}
    provider = PolicyProvider(raw, verdict=verdict)
    with pytest.raises(ValidationError, match="could not be verified"):
        await compile_parts_draft(row, provider)
    assert len(provider.calls) == (3 if verdict == "inconsistent" else 2)


@pytest.mark.asyncio
async def test_fresh_compilation_uses_specific_audit_feedback_and_verifies_new_ledger():
    row, corrected = unknown_floor()
    rejected = deepcopy(corrected)
    rejected["nonblank_floor"] = {"pts": 0}

    class CorrectingProvider(PolicyProvider):
        async def ainvoke(self, messages, **kwargs):
            request = json.loads(messages[1].content)
            if len(self.calls) == 2:
                feedback = request.pop("policy_discrepancies")
                assert feedback == [{"source_quote": row["criterion"],
                                     "reason": "The one fifth rule requires an unconditional two point floor."}]
                assert request.pop("candidate_to_correct")["part_rubric"] == rejected
                assert request == json.loads(self.calls[0][1].content)
                self.candidate = corrected
                self.verdict = "consistent"
            return await super().ainvoke(messages, **kwargs)

    provider = CorrectingProvider(rejected, verdict="inconsistent")
    frozen = await compile_parts_draft(row, provider)
    assert len(provider.calls) == 4
    checked = json.loads(provider.calls[-1][1].content)["candidate"]
    assert checked["part_rubric"]["nonblank_floor"] == {"pts": 2}
    assert frozen.plan.part_rubric.nonblank_floor.resolve(10) == 2
    assert saved_draft({**row, "rubric_draft": frozen.model_dump(mode="json")})


@pytest.mark.asyncio
@pytest.mark.parametrize("final_floor", [2, 1.5])
async def test_latest_semantic_finding_drives_bounded_automatic_correction(final_floor):
    row, raw = unknown_floor()
    raw["nonblank_floor"] = {"pts": 0}

    class RevisingProvider(PolicyProvider):
        async def ainvoke(self, messages, **kwargs):
            request = json.loads(messages[1].content)
            if "policies_to_verify" in request:
                current = request["candidate"]["part_rubric"]["nonblank_floor"]["pts"]
                self.calls.append(messages)
                return LLMResponse(content=json.dumps({"checks": [{
                    "policy_id": request["policies_to_verify"][0]["policy_id"],
                    "verdict": "consistent" if current == 2 else "inconsistent",
                    "reason": f"Floor is {current}; one fifth of ten requires 2.",
                }]}), model="fixture", provider="synthetic", duration_ms=0)
            if "candidate_to_correct" in request:
                old = request["candidate_to_correct"]["part_rubric"]
                current = old["nonblank_floor"]["pts"]
                assert request["criterion"] == json.loads(self.calls[0][1].content)["criterion"]
                assert request["policy_discrepancies"][0]["reason"].startswith(f"Floor is {current};")
                self.candidate = {**old, "nonblank_floor": {"pts": 1 if current == 0 else final_floor}}
            return await super().ainvoke(messages, **kwargs)

    provider = RevisingProvider(raw)
    if final_floor == 2:
        draft = await compile_parts_draft(row, provider)
        assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})
        assert draft.plan.part_rubric.nonblank_floor.resolve(10) == 2
    else:
        with pytest.raises(ValidationError) as rejected:
            await compile_parts_draft(row, provider)
        findings = rejected.value.details["rubric_review_draft"]["findings"]
        assert findings == [{"reason": "Floor is 1.5; one fifth of ten requires 2."}]
    assert len(provider.calls) == 6


@pytest.mark.asyncio
async def test_invalid_audit_quote_uses_only_remaining_shared_attempt():
    row, raw = unknown_floor()
    provider = PolicyProvider(raw, wrong_quote=True)
    with pytest.raises(ValidationError, match="could not be validated"):
        await compile_parts_draft(row, provider)
    assert len(provider.calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_partial", [False, True])
async def test_initial_generation_uses_same_audit_before_sealing_candidate(allow_partial):
    from backend.agents.ingest_agent import generate_missing_question_materials
    row, raw = unknown_floor()

    class InitialProvider(PolicyProvider):
        async def ainvoke(self, messages, **kwargs):
            if not self.calls:
                self.calls.append(messages)
                value = {"candidates": [{"target_id": "q1:criterion", "q_id": "q1", "target": "criterion",
                    "text_value": row["criterion"], "rubric_definition": {"part_rubric": self.candidate}}]}
                return LLMResponse(content=json.dumps(value), model="fixture", provider="synthetic", duration_ms=1)
            return await super().ainvoke(messages, **kwargs)

    provider = InitialProvider(raw)
    candidates = await generate_missing_question_materials({"q1": row},
        [{"target_id": "q1:criterion", "q_id": "q1", "target": "criterion"}], 3, provider,
        allow_partial=allow_partial)
    assert len(provider.calls) == 2 and len(candidates) == 1
    assert candidates[0].rubric_draft["semantic_policy_checks"]
    assert saved_draft({**row, "rubric_draft": candidates[0].rubric_draft}) is not None


@pytest.mark.asyncio
async def test_captured_gemini_policy_response_replays_through_the_compiler():
    from pathlib import Path
    from backend.tests.test_question_material_format_repair import Provider
    fixture = json.loads((Path(__file__).parent / "fixtures" / "part_rubrics" /
                          "gemini-synthetic-policy-20261112.json").read_text())
    provider = Provider(fixture["responses"])
    draft = await compile_parts_draft(fixture["question"], provider)
    assert len(provider.calls) == 2
    assert draft.plan.part_rubric.nonblank_floor.resolve(10) == 2
    assert [s.total_pts for s in draft.plan.part_rubric.parts[0].steps] == [3, 7]
    assert saved_draft({**fixture["question"], "rubric_draft": draft.model_dump(mode="json")}) is not None


@pytest.mark.asyncio
async def test_common_deduction_schedule_survives_frozen_snapshot_and_grading_binding():
    from backend.services.math_grading_context import MATH_GRADING_ENGINE_VERSION, plans_from_snapshots
    from backend.services.rubric_drafts import bind_draft
    quote = "Deduct 1.5 points for a unit error. All primary losses combined are capped at 2 points per part."
    row = make_row(quote)
    row["material_provenance"] = {"criterion": {"scope": "overall"}}
    candidate = {"total_pts": 10, "parts": [{"id": "p", "total_pts": 10,
        "deductions": [{"id": "units", "criterion": "The stated unit does not match the measured quantity.",
                        "deduct_pts": 1.5, "source_quote": "Deduct 1.5 points for a unit error."}],
        "max_primary_loss": {"pts": 2, "source_quote": quote.split(". ", 1)[1]},
        "alternative": {"deduct_per_error": 1}}]}
    provider = PolicyProvider(candidate, part_limits={"p": {"max_primary_loss": 2}})
    draft = await compile_parts_draft(row, provider)
    assert len(provider.calls) == 2 and draft.semantic_policy_checks[0]["policy_type"] == "shared_primary_deductions"
    restored = saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})
    assert restored is not None
    plan = bind_draft(restored, row)
    assert plan.part_rubric.parts[0].max_primary_loss.pts == 2
    manifest = {"math_grading_engine_version": MATH_GRADING_ENGINE_VERSION, "math_rubric_plans": {"q1": plan.model_dump(mode="json")}}
    assert "q1" in plans_from_snapshots(manifest, [], for_grading=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", [
    "例如完成验证后，学生可以使用其他方法表示同一结果。",
    "Once the estimate is justified, an alternative method may be used for the final conversion.",
])
async def test_example_does_not_impose_a_global_method_rate(permission):
    from backend.services.rubric_drafts import bind_draft
    from backend.services.teacher_point_allocations import teacher_awards_match
    from backend.skills.part_scoring import PartDecision, settle_parts

    text = "列式3分、计算结果7分。" + permission
    row = make_row(text)
    provider = PolicyProvider(proposed())
    draft = await compile_parts_draft(row, provider)
    checks = draft.semantic_policy_checks
    assert len(provider.calls) == 2 and [check["policy_type"] for check in checks] == ["method_scope"]
    assert checks[0]["source_quote"] == text
    restored = saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})
    assert restored
    rules = bind_draft(restored, row).part_rubric
    assert rules.teacher_rubric == text and rules.parts[0].alternative.source_quote == ""
    assert rules.parts[0].alternative.deduct_per_error == 2
    vote = PartDecision(part_id="p", target_quote="part:p", student_quote="student:1",
                        relevance="complete", method="alternative", reference_method="Algebra", student_method="Graphical",
                        progress="A valid independent solution.")
    assert settle_parts(rules, [vote], "a valid solution", row["stem"])[0] == 10
    altered = rules.parts[0].alternative.model_copy(update={"deduct_per_error": 5})
    tampered = rules.model_copy(update={"parts": (rules.parts[0].model_copy(update={"alternative": altered}),)})
    assert not teacher_awards_match(tampered, verified_policy_ids=[checks[0]["policy_id"]], verified_policy_checks=checks)


@pytest.mark.asyncio
async def test_method_policy_can_be_identified_by_source_without_a_keyword():
    from backend.services.rubric_drafts import bind_draft
    quote = "走第二条路时，出现一个独立错误便失去两分。"
    row = make_row("列式3分、计算结果7分。" + quote)
    raw = proposed()
    raw["parts"][0]["alternative"].update(source_quote=quote, field_sources={"deduct_per_error": quote})
    draft = await compile_parts_draft(row, PolicyProvider(raw))
    restored = saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})
    assert restored
    approved = bind_draft(restored, row).part_rubric.parts[0].alternative
    assert approved.deduct_per_error == 2 and approved.source_quote == quote
    with pytest.raises(ValidationError):
        await compile_parts_draft(row, PolicyProvider(raw, verdict="uncertain"))


def test_source_addresses_resolve_only_evidence_and_keep_the_teachers_values():
    from backend.services.rubric_drafts import _resolve_teacher_citations
    from backend.services.math_source_evidence import source_catalog
    from backend.tools.structured_llm import StructuredOutputInvalidError
    answer = "Reference statement.\nOne solution."
    rubric = "Treat only independently introduced errors.\nA missing physical unit costs half a point."
    catalog = source_catalog("", "", rubric, reference=answer)
    raw = {"criterion": "Missing unit", "deduct_pts": 0.5, "source_quote": "rubric:1-2",
           "answer_segments": [{"origin": "teacher", "text": "reference:2"}]}
    resolved = _resolve_teacher_citations(raw, catalog, answer, rubric)
    assert resolved == {**raw, "source_quote": rubric, "answer_segments": [{"origin": "teacher", "text": "One solution."}]}
    for alias in ("[rubric:1-2]", " [rubric:1-2]  ", "`rubric:1-2`", "[ Rubric ： 01 – Rubric:02 ]", "(rubric:1-2)"):
        assert _resolve_teacher_citations({**raw, "source_quote": alias}, catalog, answer, rubric) == resolved
    assert _resolve_teacher_citations({"source_quote": "[rubric:2] half a point"}, catalog, answer, rubric) == {
        "source_quote": "half a point"}
    for bad in ("reference:2", "rubric:2-1", "rubric:99", "[rubric:x]", "[rubric:1-reference:2]",
                "rubric:1,2", "[rubric:2] independently introduced"):
        with pytest.raises(StructuredOutputInvalidError):
            _resolve_teacher_citations({**raw, "source_quote": bad}, catalog, answer, rubric)


def test_ranges_trim_only_real_blank_edge_lines():
    from backend.services.rubric_drafts import _resolve_teacher_citations
    from backend.services.math_source_evidence import source_catalog
    from backend.tools.structured_llm import StructuredOutputInvalidError
    source = "Heading\r\n \r\nSubtract two for a missing unit.\r\n\t\r\n\r\nNext condition."
    catalog = source_catalog("", "", source)
    def resolve(address):
        return _resolve_teacher_citations({"source_quote": address}, catalog, "", source)["source_quote"]
    assert resolve("rubric:2-5") == "Subtract two for a missing unit."
    assert resolve("rubric:3-6") == source.split(" \r\n", 1)[1]
    for address in ("rubric:4-5", "rubric:4", "rubric:5-3", "rubric:3-7", "rubric:0-3"):
        with pytest.raises(StructuredOutputInvalidError):
            resolve(address)
    del catalog["rubric:3"]
    with pytest.raises(StructuredOutputInvalidError):
        resolve("rubric:2-4")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,loss,cap,credit", [
    ("overall", 2.5, 4, 7.5), ("group", 5, 3.25, 6.75), ("overall", 0, 2, 10),
    ("question", 2.5, 4, 7.5),
])
async def test_independent_limits_repair_only_missing_fields_and_verify_actual_blank_score(scope, loss, cap, credit):
    from backend.skills.part_scoring import PartDecision, settle_parts
    source = f"Deduct 1 mark for each missing unit. A wholly omitted measurement loses {loss} marks. Total loss is capped at {cap}."
    row = {**make_row(source), "material_provenance": {"criterion": {"scope": scope}}}
    rules = {"total_pts": 10, "parts": [{"id": "measurement", "total_pts": 10,
             "deductions": [{"id": "unit", "criterion": "The unit is missing.", "deduct_pts": 1}],
             "alternative": {"deduct_per_error": 2}}]}
    provider = PolicyProvider(rules, part_limits={"measurement": {"unanswered_loss": loss, "max_primary_loss": cap}})
    draft = await compile_parts_draft(row, provider)
    requests = [json.loads(call[1].content) for call in provider.calls]
    assert len(requests) == 3
    before, after = [r["policies_to_verify"][0]["candidates"][0] for r in requests[1:]]
    assert before["confirmed_unanswered_score"] == 0 and after["confirmed_unanswered_score"] == credit
    assert before["deductions"] == after["deductions"]
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})
    blank = PartDecision(part_id="measurement", target_quote="part:measurement", student_quote="",
                         relevance="unanswered", method="reference", progress="Confirmed absent.")
    assert settle_parts(draft.plan.part_rubric, [blank], "", row["stem"])[0] == credit


@pytest.mark.asyncio
async def test_contradictory_numeric_field_cannot_be_sealed_and_retains_review_reason():
    source = "A missing unit costs one point. An entirely missing answer loses two points."
    row = {**make_row(source), "material_provenance": {"criterion": {"scope": "overall"}}}
    raw = {"total_pts": 10, "parts": [{"id": "material", "total_pts": 10,
        "deductions": [{"id": "unit", "criterion": "Missing unit", "deduct_pts": 1}],
        "unanswered_loss": {"pts": 4}, "alternative": {"deduct_per_error": 1}}]}
    with pytest.raises(ValidationError) as rejected:
        await compile_parts_draft(row, PolicyProvider(raw, part_limits={"material": {"unanswered_loss": 2}}))
    findings = rejected.value.details["rubric_review_draft"]["findings"]
    assert any(f["part"] == "material" and "unanswered_loss" in f["reason"] and "4" in f["reason"] for f in findings)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["question", "overall"])
async def test_revised_limit_with_invalid_second_audit_keeps_only_current_findings(scope):
    source = "Deduct one mark for a missing unit. An entirely missing reading loses three marks."
    row = {**make_row(source), "material_provenance": {"criterion": {"scope": scope}}}
    raw = {"total_pts": 10, "parts": [{"id": "reading", "total_pts": 10,
        "deductions": [{"id": "unit", "criterion": "Missing unit", "deduct_pts": 1}],
        "alternative": {"deduct_per_error": 1}}]}

    class InvalidSecondAudit(PolicyProvider):
        async def ainvoke(self, messages, **kwargs):
            if len(self.calls) >= 2:
                self.wrong_quote = True
            return await super().ainvoke(messages, **kwargs)

    provider = InvalidSecondAudit(raw, part_limits={"reading": {"unanswered_loss": 3}})
    with pytest.raises(ValidationError) as rejected:
        await compile_parts_draft(row, provider)
    second_check = json.loads(provider.calls[2][1].content)["policies_to_verify"][0]
    assert second_check["candidates"][0]["confirmed_unanswered_score"] == 7
    findings = rejected.value.details["rubric_review_draft"]["findings"]
    assert findings and not any("executable setting = None" in f["reason"] for f in findings)


@pytest.mark.asyncio
async def test_matching_fields_cannot_certify_an_incorrect_runtime_blank_score(monkeypatch):
    from backend.services.part_rubric import RubricPart
    source = "A wholly absent measurement loses three marks. A missing unit costs one mark."
    row = make_row(source)
    raw = {"total_pts": 10, "parts": [{"id": "reading", "total_pts": 10,
        "deductions": [{"id": "unit", "criterion": "Missing unit", "deduct_pts": 1}],
        "unanswered_loss": {"pts": 3}, "alternative": {"deduct_per_error": 1}}]}
    monkeypatch.setattr(RubricPart, "unanswered_credit", lambda self: 0)
    provider = PolicyProvider(raw, part_limits={"reading": {"unanswered_loss": 3}})
    with pytest.raises(ValidationError) as rejected:
        await compile_parts_draft(row, provider)
    assert len(provider.calls) == 2
    assert "require 7" in rejected.value.details["rubric_review_draft"]["findings"][0]["reason"]


@pytest.mark.asyncio
async def test_paraphrased_limits_require_document_verification_before_grading():
    from backend.services.teacher_point_allocations import teacher_awards_match
    row = make_row("Measurements use SI units.\nDeduct **1.25 points** for a missing unit.\n"
                   "All losses combined may reach **3 points** per part.")
    row["material_provenance"] = {"criterion": {"scope": "overall"}}
    candidate = {"total_pts": 10, "parts": [{"id": "p", "total_pts": 10,
        "deductions": [{"id": "unit", "criterion": "Unit omitted", "deduct_pts": 1.25,
                        "source_quote": "[rubric:2]"}],
        "max_primary_loss": {"pts": 3, "source_quote": "Combined losses stop at 3 points."},
        "alternative": {"deduct_per_error": 1}}]}
    provider = PolicyProvider(candidate, part_limits={"p": {"max_primary_loss": 3}})
    draft = await compile_parts_draft(row, provider)
    issue, = json.loads(provider.calls[-1][1].content)["policies_to_verify"]
    assert issue["policy_id"] == "check1" and issue["source_field"] == "question.criterion"
    assert "source_quote" not in issue
    rules = draft.plan.part_rubric
    part, = rules.parts
    assert part.deductions[0].source_quote == row["criterion"].splitlines()[1]
    assert part.max_primary_loss.pts == 3 and not part.max_primary_loss.source_quote
    check, = draft.semantic_policy_checks
    assert check["source_quote"] == row["criterion"] and check["policy_id"].startswith("teacher_policy_v1:")
    altered = part.model_copy(update={"max_primary_loss": part.max_primary_loss.model_copy(update={"pts": 4})})
    assert not teacher_awards_match(rules.model_copy(update={"parts": (altered,)}),
        verified_policy_ids=[check["policy_id"]], verified_policy_checks=[check])
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")}) is not None
    with pytest.raises(ValidationError, match="could not be verified"):
        await compile_parts_draft(row, PolicyProvider(candidate, verdict="uncertain"))


@pytest.mark.asyncio
async def test_question_specific_paraphrase_goes_to_audit_with_unchanged_rate():
    row = make_row("Apply a **2.5 point** penalty if the sample is not labelled.")
    candidate = {"total_pts": 10, "parts": [{"id": "sample", "total_pts": 10,
        "deductions": [{"id": "label", "criterion": "Unlabelled sample", "deduct_pts": 2.5,
                        "source_quote": "A missing sample label costs 2.5 points."}],
        "alternative": {"deduct_per_error": 1}}]}
    draft = await compile_parts_draft(row, PolicyProvider(candidate))
    assert draft.plan.part_rubric.parts[0].deductions[0].deduct_pts == 2.5
    assert draft.semantic_policy_checks[0]["source_quote"] == row["criterion"]
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})
    candidate["parts"][0]["deductions"][0]["deduct_pts"] = 4
    with pytest.raises(ValidationError, match="could not be verified"):
        await compile_parts_draft(row, PolicyProvider(candidate, verdict="inconsistent"))


@pytest.mark.asyncio
@pytest.mark.parametrize("selectors", [["check1", "check1"], ["check1", "check3"], ["check1"]])
async def test_audit_checks_cannot_be_duplicated_substituted_or_skipped(selectors):
    from backend.services.rubric_drafts import audit_teacher_policies
    from backend.services.teacher_point_allocations import TeacherPolicyUnresolved, teacher_policy_issue
    from backend.tests.test_question_material_format_repair import Provider
    from backend.tools.structured_llm import StructuredOutputInvalidError
    clauses = ["One point for units.", "Two points for precision."]
    issues = [teacher_policy_issue("per_item_allocation", clause, []) for clause in clauses]
    answer = json.dumps({"checks": [{"policy_id": key, "verdict": "consistent", "reason": "Verified."}
                                    for key in selectors]})
    with pytest.raises(StructuredOutputInvalidError, match="exactly once"):
        await audit_teacher_policies(Provider([answer, answer]), {"criterion": "\n".join(clauses)}, {},
                                     TeacherPolicyUnresolved(issues))


@pytest.mark.asyncio
async def test_shared_method_deductions_keep_independent_errors_and_receipt_after_reload():
    from backend.services.part_rubric import alternative_text
    from backend.services.rubric_display import alternative_display
    from backend.skills.part_scoring import PartDecision, settle_parts
    source = ("Accept any construction. A missing calibration costs 2 points and a missing time scale "
              "costs 3 independently. Cap losses in each instrument reading at 4 points.")
    row = {**make_row(source), "stem": "Construct and label a measuring instrument.",
           "material_provenance": {"criterion": {"scope": "overall"}}}
    candidate = {"total_pts": 10, "parts": [{"id": "instrument", "total_pts": 10,
        "deductions": [{"id": "calibration", "criterion": "Calibration omitted", "deduct_pts": 2},
                       {"id": "time", "criterion": "Time scale omitted", "deduct_pts": 3}],
        "max_primary_loss": {"pts": 4}, "alternative": {"use_primary": True}}]}
    provider = PolicyProvider(candidate, part_limits={"instrument": {"max_primary_loss": 4}})
    draft = await compile_parts_draft(row, provider)
    assert len(provider.calls) == 2
    assert {c.get("policy_type") for c in draft.semantic_policy_checks} >= {"method_scope", "shared_primary_deductions"}
    snapshot = draft.model_dump(mode="json")
    restored = saved_draft({**row, "rubric_draft": snapshot})
    assert restored and not restored.plan.part_rubric.missing_alternative_rates()
    rules = restored.plan.part_rubric
    part, = rules.parts
    assert part.alternative.model_dump() == {"use_primary": True}
    assert "主评分标准" in alternative_display(part) == alternative_text(part)
    work = "I used a digital timer.\nNo calibration.\nScale absent."
    events = [dict(id=code, rule_id=code, evidence=f"student:{line}", origin_quote=f"student:{line}",
                   reason=reason) for code, line, reason in [
                       ("calibration", 2, "No calibration is provided."), ("time", 3, "The time scale is absent.")]]
    for method in ("reference", "alternative"):
        decision = PartDecision(part_id=part.id, target_quote="part:instrument", student_quote="student:1",
                                relevance="partial", progress="The digital timer has two independent omissions.",
                                method=method, reference_method="Pendulum", student_method="Digital timer", errors=events)
        score, rows = settle_parts(rules, [decision], work, row["stem"])
        assert score == 6 and [d.points for d in rows[0].deductions] == [2, 2]
        assert rows[0].is_alternative == (method == "alternative")
    snapshot["semantic_policy_checks"] = [c for c in snapshot["semantic_policy_checks"] if c.get("policy_type") != "method_scope"]
    assert saved_draft({**row, "rubric_draft": snapshot}) is None


@pytest.mark.asyncio
async def test_shared_method_awards_credit_for_equivalent_work_by_a_different_method():
    from backend.skills.part_scoring import PartDecision, settle_parts
    input_rule, output_rule = "Identify the input: 3 points.", "Derive the output: 7 points."
    row = make_row(f"Accept all equivalent methods. {input_rule} {output_rule}")
    rules = {"total_pts": 10, "parts": [{"id": "model", "total_pts": 10, "steps": [
        {"id": "input", "criterion": "Identify the input", "total_pts": 3, "source_quote": input_rule},
        {"id": "output", "criterion": "Derive the output", "total_pts": 7, "source_quote": output_rule}],
        "alternative": {"use_primary": True}}]}
    draft = await compile_parts_draft(row, PolicyProvider(rules))
    part = PartDecision(part_id="model", target_quote="part:model", student_quote="student:1", method="alternative",
        reference_method="Symbolic derivation", student_method="Geometric construction", relevance="partial",
        progress="The diagram identifies the input but has no derived output.",
        steps=[dict(id="input", outcome="earned", evidence="student:1", reason="Input correctly marked."),
               dict(id="output", outcome="missed", evidence="", reason="Output is missing.")])
    assert settle_parts(draft.plan.part_rubric, [part], "I marked the input on the diagram.", row["stem"])[0] == 3


@pytest.mark.asyncio
async def test_explicit_alternative_edit_supersedes_shared_scope_and_unprovided_rubric_keeps_defaults():
    from backend.services.part_rubric import bind_alternative
    from backend.tests.test_alternative_route import material
    source = "Deduct one point per transcription error for all valid methods."
    row = {**make_row(source), "material_provenance": {"criterion": {"scope": "overall"}}}
    candidate = {"total_pts": 10, "parts": [{"id": "p", "total_pts": 10,
        "deductions": [{"id": "transcription", "criterion": "A transcription error", "deduct_pts": 1}],
        "alternative": {"use_primary": True}}]}
    draft = await compile_parts_draft(row, PolicyProvider(candidate))
    part, = draft.plan.part_rubric.parts
    edited = bind_alternative(part, label=None, stem=row["stem"], structure={}, floor=0, question_points=10,
                              teacher=source, override="其他解法每错扣3分。")
    assert not edited.use_primary and edited.deduct_per_error == 3
    _, generated = material(alternative={"deduct_per_error": 1.5})
    assert not generated.plan.part_rubric.parts[0].alternative.use_primary
    with pytest.raises(ValueError, match="Without a supplied teacher rubric"):
        material(alternative={"use_primary": True})


@pytest.mark.asyncio
async def test_method_scope_repair_rechecks_shared_rules_without_adding_a_rate():
    row = make_row("列式3分、计算结果7分。得到等价结果时，其他方法同样给分。")
    rules = proposed(quotes=("列式3分", "计算结果7分"))

    class CorrectingProvider(PolicyProvider):
        async def ainvoke(self, messages, **kwargs):
            if len(self.calls) == 2:
                request = json.loads(messages[1].content)
                assert request["policy_discrepancies"][0]["type"] == "method_scope"
                assert "Check every affected part" in messages[0].content
                self.candidate = deepcopy(rules)
                self.candidate["parts"][0]["alternative"] = {"use_primary": True}
                self.verdict = "consistent"
            return await super().ainvoke(messages, **kwargs)

    provider = CorrectingProvider(rules, verdict="inconsistent")
    draft = await compile_parts_draft(row, provider)
    assert len(provider.calls) == 4
    assert draft.plan.part_rubric.parts[0].alternative.model_dump() == {"use_primary": True}


@pytest.mark.asyncio
async def test_reference_steps_have_a_reviewable_fallback_before_grading_either_strategy():
    from backend.services.part_rubric import TEACHER_METHOD_SCOPE
    from backend.services.rubric_display import accept_display_plan, alternative_display, show_alternative
    from backend.skills.part_scoring import PartDecision, settle_parts
    from backend.tests.test_alternative_route import ANSWER, alternate, error

    row = make_row("配方3分，开方求根7分。")
    row.update(stem="解方程并写出过程。", reference_answer="用配方法解得 1 和 2。")
    rules = proposed(names=("配方", "开方求根"), quotes=("配方3分", "开方求根7分"))
    wrong = deepcopy(rules)
    wrong["parts"][0]["alternative"] = {"use_primary": True}

    class Repair(PolicyProvider):
        async def ainvoke(self, messages, **kwargs):
            assert TEACHER_METHOD_SCOPE in messages[0].content
            if len(self.calls) == 2:
                assert json.loads(messages[1].content)["policy_discrepancies"][0]["type"] == "method_scope"
                self.candidate = rules
            return await super().ainvoke(messages, **kwargs)

    provider = Repair(wrong, verdict="inconsistent")
    draft = await compile_parts_draft(row, provider)
    frozen = saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")}).plan.part_rubric
    part, = frozen.parts
    assert not part.alternative.use_primary and part.alternative.deduct_per_error == 2
    view = accept_display_plan({"parts": [{"part_id": "p", "response": "reasoning",
        "alternative_relevant": False, "evidence": [row["stem"]]}]}, frozen)
    assert view and show_alternative(frozen, part, view)
    assert "每个独立错误扣 2 分" in alternative_display(part)
    same = PartDecision(part_id="p", target_quote="part:p", student_quote="student:1",
        method="minor_variant", relevance="partial", progress="只完成配方。",
        steps=[dict(id="eq", outcome="earned", evidence="student:1", reason="配方正确"),
               dict(id="val", outcome="missed", evidence="", reason="缺少开方求根")])
    assert settle_parts(frozen, [same], "(2x-3)^2=1", row["stem"])[0] == 3
    assert settle_parts(frozen, [alternate(errors=[error()])], ANSWER, row["stem"])[0] == 8
    assert len(provider.calls) == 3
