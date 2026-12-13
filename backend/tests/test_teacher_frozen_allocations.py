import json

import pytest

from backend.services.rubric_drafts import RubricAllocationError, RubricDefinition, generated_rubric, saved_draft
from backend.skills.part_scoring import PartDecision, settle_parts


def make_row(text):
    return dict(q_id="q1", number="1", type="计算题", stem="求未知数。", reference_answer="先列式，再计算。",
                max_score=10, criterion=text)


@pytest.mark.parametrize("zh", [False, True])
def test_multisentence_parenthesized_losses_preserve_conditions_and_exclusivity(zh):
    from backend.services.teacher_point_allocations import TeacherPolicyUnresolved
    conditions = (["证明目标：没有有效进展。仅抄写结论不构成证明。", "证明目标：主要论证成立。局部错误需要修正。"] if zh else
                  ["Proof target: no valid progress. Copying the conclusion is insufficient.",
                   "Proof target: the decisive argument is present. A local error needs correction."])
    quotes = [f"{condition}（扣{points}分，同一目标只取一档）" if zh else
              f"{condition} (deduct {points} points, choose one loss for this goal)"
              for condition, points in zip(conditions, [10, 2])]
    text = "\n".join(quotes) if zh else "Maximum 10 points\n" + "\n".join("- " + q for q in quotes) + "\nBlank answers earn 0 points."
    row = {**make_row(text), "type": "推理题"}
    penalties = [dict(id=f"d{i}", criterion=condition, source_quote=quote, deduct_pts=points)
                 for i, (condition, quote, points) in enumerate(zip(conditions, quotes, [10, 2]))]
    raw = dict(id="q1", label="1", stem=row["stem"], total_pts=10,
               parts=[dict(id="p1", total_pts=10, deductions=penalties, alternative={"deduct_per_error": 1})])
    with pytest.raises(RubricAllocationError, match="exclusive"):
        generated_rubric(row, RubricDefinition(part_rubric=raw))
    for penalty in penalties:
        penalty.update(exclusive_group="goal1", limit=1)
    raw["parts"][0]["steps"] = [dict(id="invented", criterion="Establish the goal", total_pts=10)]
    with pytest.raises(RubricAllocationError, match="mixed scoring"):
        generated_rubric(row, RubricDefinition(part_rubric=raw))
    del raw["parts"][0]["steps"]
    with pytest.raises(TeacherPolicyUnresolved) as pending:
        generated_rubric(row, RubricDefinition(part_rubric=raw))
    checks = [dict(policy_id=issue["policy_id"], source_quote=issue["source_quote"], verdict="consistent", reason="Same goal tiers.")
              for issue in pending.value.issues]
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw),
        verified_policy_ids=[check["policy_id"] for check in checks], verified_policy_checks=checks)
    draft = draft.model_copy(update={"semantic_policy_checks": tuple(checks)})
    rules = draft.plan.part_rubric.parts[0].deductions
    from unicodedata import normalize
    assert all(normalize("NFKC", condition) in normalize("NFKC", rule.criterion)
               for condition, rule in zip(conditions, rules))
    assert [rule.deduct_pts for rule in rules] == [10, 2]
    assert all(rule.exclusive_group == "goal1" and rule.limit == 1 for rule in rules)
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})


def proposed(names=("列式", "计算结果"), points=(3, 7), quotes=("", "")):
    return {"id": "q1", "stem": "求未知数。", "label": "1", "total_pts": 10, "parts": [{
        "id": "p", "total_pts": 10, "alternative": {"deduct_per_error": 2},
        "steps": [{"id": key, "criterion": name, "total_pts": pts, "source_quote": quote}
                  for key, name, pts, quote in zip(("eq","val"),names,points,quotes)]
    }]}


@pytest.mark.parametrize("budgets", [(5, 5), (4, 6)])
def test_collective_part_budgets_are_not_a_single_step_award(budgets):
    from backend.services.question_structure import build_major_question_structure
    text = "2个小问各5分，均按步骤给分。每个小问一个评分步骤：答案正确得5分。"
    row = make_row(text)
    row["stem"] = "(1) 求 x。\n(2) 求 y。"
    row["question_structure"] = build_major_question_structure(row, major_order=0).model_dump()
    parts = [{"id": f"p{i}", "label": f"({i})", "stem": part["stem"], "total_pts": pts,
              "steps": [{"id": "s1", "criterion": "答案正确", "total_pts": pts,
                         "source_quote": "每个小问一个评分步骤：答案正确得5分"}],
              "alternative": {"deduct_per_error": 1}}
             for i, (part, pts) in enumerate(zip(row["question_structure"]["subparts"], budgets), 1)]
    definition = RubricDefinition(part_rubric={"id": "q1", "label": "1", "stem": row["stem"], "total_pts": 10, "parts": parts})
    if budgets == (4, 6):
        with pytest.raises(RubricAllocationError):
            generated_rubric(row, definition)
    else:
        _, draft = generated_rubric(row, definition)
        assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})


@pytest.mark.parametrize("start", [10, 8])
def test_deduction_starting_score_is_not_the_per_error_rate(start):
    text = f"本题满分10分，采用按错误点扣分：从{start}分开始，每个独立的排序错误扣1分，最低0分。"
    row = make_row(text)
    raw = {"id": "q1", "label": "1", "stem": row["stem"], "total_pts": 10,
           "parts": [{"id": "p1", "total_pts": 10, "deductions": [{"id": "d1", "criterion": "排序错误",
              "deduct_pts": 1, "source_quote": "每个独立的排序错误扣1分"}], "alternative": {"deduct_per_error": 1}}]}
    if start != 10:
        with pytest.raises(RubricAllocationError):
            generated_rubric(row, RubricDefinition(part_rubric=raw))
    else:
        _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw))
        assert not draft.plan.part_rubric.parts[0].steps
        assert draft.plan.part_rubric.parts[0].deductions[0].deduct_pts == 1
        assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})


@pytest.mark.parametrize("text,names,points", [
    ("列式3分、计算结果7分", ("列式", "计算结果"), (3, 7)),
    ("列式三分和计算结果七分", ("列式", "计算结果"), (3, 7)),
    ("列式占3分而计算结果占7分。", ("列式", "计算结果"), (3, 7)),
    ("列式最多3分，计算结果最多7分", ("列式", "计算结果"), (3, 7)),
    ("列式占总分30%，计算结果占总分70%", ("列式", "计算结果"), (3, 7)),
    ("建立模型2.5分验证边界7.5分", ("建立模型", "验证边界"), (2.5, 7.5)),
    ("列式3分（允许等价式）；计算结果7分（须给单位）", ("列式", "计算结果"), (3, 7)),
    ("假设与验证分别占三和七分", ("假设", "验证"), (3, 7)),
    ("Award 3 points for the equation and 7 points for the result",
     ("the equation", "the result"), (3, 7)),
    ("Write the equation: 2.5 points; numerical result: 7.5 points",
     ("Write the equation","numerical result"), (2.5,7.5)),
    ("提出假设五分；验证假设五分", ("提出假设","验证假设"), (5,5)),
])
def test_teacher_awards_follow_the_named_condition_through_settlement(text,names,points):
    row = make_row(text)
    for wrong in [(9,1), tuple(reversed(points))]:
        if wrong != points:
            with pytest.raises(RubricAllocationError, match="requires"):
                generated_rubric(row, RubricDefinition(part_rubric=proposed(names,wrong)))
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=proposed(names,points)))
    vote = PartDecision(part_id="p", target_quote="part:p", student_quote="student:1", progress="完成第一项",
        method="reference", relevance="partial", steps=[
        dict(id="eq", outcome="earned", evidence="student:1", reason="已完成第一项"),
        dict(id="val", outcome="missed", evidence="student:1", reason="遗漏第二项")])
    assert settle_parts(draft.plan.part_rubric,[vote],"x+1=2",row["stem"])[0] == points[0]
    assert all(s.source_quote for s in draft.plan.part_rubric.parts[0].steps)
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")}) is not None


@pytest.mark.parametrize("clauses,points", [
    (("2 points for a line beginning Output: and reporting -2",
      "2 points for stating the parity rule", "6 points for deriving the totals"), (2, 2, 6)),
    (("1.5 points for finding the stationary point at 0.25",
      ".5 points for checking the derivative at .5", "8 points for proving the minimum"), (1.5, 0.5, 8)),
])
def test_english_period_after_a_value_keeps_separate_teacher_awards(clauses, points):
    row = make_row(". ".join(clauses) + ".")
    raw = proposed()
    raw["parts"][0]["steps"] = [
        dict(id=f"s{i}", criterion=clause.split(" for ")[1], total_pts=value, source_quote=clause)
        for i, (clause, value) in enumerate(zip(clauses, points))
    ]
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw))
    assert draft.plan.original_criterion == row["criterion"]
    steps = draft.plan.part_rubric.parts[0].steps
    assert [(s.source_quote, s.total_pts) for s in steps] == list(zip(clauses, points))
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})
    raw["parts"][0]["steps"][0]["total_pts"] += 0.5
    raw["parts"][0]["steps"][2]["total_pts"] -= 0.5
    with pytest.raises(RubricAllocationError):
        generated_rubric(row, RubricDefinition(part_rubric=raw))


def test_teacher_periods_keep_decimal_points_and_numbered_headings():
    from backend.services.math_rubric_plan import _source_clauses, _source_policies

    for marker in ("1.", "1.2.", "Q1.", "Part 2."):
        assert _source_clauses(f"{marker} Evaluate at .5 and 0.25. Show the sign.") == [
            f"{marker} Evaluate at .5 and 0.25", "Show the sign"]
    assert _source_clauses("Evaluate 2. + .5 exactly.") == ["Evaluate 2. + .5 exactly"]
    assert _source_policies("2 points for obtaining -2. Minor slips, no deduction.", 2) == (
        ["Minor slips, no deduction"], "")


def test_quotes_cannot_swap_roles_or_spend_the_same_teacher_award_twice():
    row=make_row("列式3分、计算结果7分")
    with pytest.raises(RubricAllocationError):
        generated_rubric(row,RubricDefinition(part_rubric=proposed(points=(7,3),quotes=("计算结果7分","列式3分"))))
    raw=proposed(names=("列出等量关系","求得答案"),quotes=("列式3分","计算结果7分"))
    _,draft=generated_rubric(row,RubricDefinition(part_rubric=raw))
    assert [s.criterion for s in draft.plan.part_rubric.parts[0].steps]==["列式","计算结果"]
    raw=proposed(names=("建立关系","补足配分"),quotes=("列式3分、计算结果7分",""))
    with pytest.raises(RubricAllocationError):
        generated_rubric(row,RubricDefinition(part_rubric=raw))


@pytest.mark.asyncio
async def test_preexisting_wrong_allocations_are_repaired_before_a_new_grade():
    from backend.services.math_grading_context import MATH_GRADING_ENGINE_VERSION, plans_from_snapshots
    from backend.services.math_rubric_plan import _content_hash
    from backend.services.rubric_drafts import compile_parts_draft
    from backend.tests.test_question_material_format_repair import Provider
    row=make_row("列式3分、计算结果7分")
    _,draft=generated_rubric(row,RubricDefinition(part_rubric=proposed()))
    historic=draft.model_dump(mode="json")
    body=historic["plan"]
    for step,pts in zip(body["part_rubric"]["parts"][0]["steps"],(9,1)):
        step["total_pts"]=float(pts)
    body["plan_id"]=_content_hash({k:v for k,v in body.items() if k!="plan_id"})
    manifest={"math_grading_engine_version":MATH_GRADING_ENGINE_VERSION,"math_rubric_plans":{"q1":body}}
    row["rubric_draft"]=historic
    assert saved_draft(row) is None and not plans_from_snapshots(manifest,[],for_grading=True)
    assert plans_from_snapshots(manifest,[])["q1"].part_rubric.parts[0].steps[0].total_pts==9
    provider=Provider([json.dumps({"part_rubric":proposed(points=(9,1))}),json.dumps({"part_rubric":proposed()})])
    fixed=await compile_parts_draft(row,provider)
    assert len(provider.calls)==2
    assert "eq" in provider.calls[1][-1].content and "3" in provider.calls[1][-1].content
    assert fixed.plan.part_rubric.parts[0].steps[0].total_pts==3 and historic["plan"]==body


def test_teacher_words_and_full_scoring_projection_are_both_returned():
    from backend.services import task_facade
    from backend.db import assignment_repository
    from backend.tests.test_frozen_part_rubric import _persist_method_question
    args=_persist_method_question()
    record,=assignment_repository.list_questions(args["task_id"],teacher_id=args["owner_id"])
    row=make_row("过程正确即可")
    row.update(q_id=record.q_id,stem=record.stem,reference_answer=record.reference_answer)
    raw=proposed(("建立方程","求出结果"),(4,6))
    _,draft=generated_rubric(row,RubricDefinition(part_rubric=raw))
    record.criterion=row["criterion"]
    response=task_facade._serialize_problem(record,math_plan=draft.plan)
    assert response["criterion"]=="过程正确即可"
    assert all(s in response["effective_criterion"] for s in ("建立方程","4 分","求出结果","6 分"))
    assert not any(s in response["effective_criterion"] for s in ("保底", "折算", "配分单位"))
    assert response["alternative_rules"][0]["text"]


@pytest.mark.asyncio
async def test_generation_repairs_two_parallel_methods_for_one_target():
    from backend.agents.ingest_agent import generate_missing_question_materials
    from backend.tests.test_question_material_format_repair import Provider
    target={"q_id":"q1","target":"reference_answer","target_id":"q1:reference_answer"}
    def reply(content):
        return json.dumps({"candidates":[{**target,"text_value":content,"confidence":1.0}]})
    single="配方得根为 1 和 2。"
    provider=Provider([reply("方法一：配方得根。\n方法二：因式分解得根。"),reply(single)])
    result=await generate_missing_question_materials({"q1":{"stem":"求方程的根。","type":"计算题","max_score":10}},[target],6,provider)
    assert len(provider.calls)==2 and result[0].text_value==single


def test_reference_methods_are_scoped_and_expressly_requested_methods_survive():
    from backend.services.reference_strategy import validate_generated_reference
    structure={"shared_stem":"完成两问。","subparts":[{"label":"(1)","stem":"求根。"},{"label":"(2)","stem":"用两种方法证明结论。"}]}
    validate_generated_reference("",structure,"(1) 方法一：配方。\n(2) 方法一：归纳。\n方法二：反证。")
    with pytest.raises(ValueError):
        validate_generated_reference("",structure,"(1) 方法一：配方。\n方法二：分解。\n(2) 证明略。")
    validate_generated_reference("Prove both directions.",None,"Necessity: apply the definition.\nSufficiency: reverse the implication.")


def test_equal_named_awards_remain_separate_across_parts():
    from backend.services.part_rubric import PartRubric, bind_parts
    text="（1）列式2分，计算结果3分。（2）列式2分，计算结果3分。"
    labels=["(1)","(2)"]
    parts=[]
    for idx,label in enumerate(labels):
        part=proposed(points=(2,3))["parts"][0]
        part.update(id=f"p{idx}",label=label,stem="求解",total_pts=5)
        parts.append(part)
    row=make_row(text)
    row["question_structure"]={"subparts":[{"label":label,"stem":"求解"} for label in labels]}
    raw=proposed()
    raw["parts"]=parts
    rules=bind_parts(PartRubric.model_validate(raw),row)
    assert [[s.total_pts for s in p.steps] for p in rules.parts]==[[2,3],[2,3]]
    parts[1]["steps"][0]["total_pts"], parts[1]["steps"][1]["total_pts"]=3,2
    with pytest.raises(ValueError,match="p1/eq"):
        bind_parts(PartRubric.model_validate(raw),row)


def test_one_teacher_award_may_fund_several_distinct_substeps():
    row = make_row("列式3分、计算结果7分")
    raw = proposed()
    items = [
        dict(id="var", criterion="设未知数", total_pts=1, source_quote="列式3分"),
        dict(id="eq", criterion="写出等量关系", total_pts=2, source_quote="列式3分"),
        raw["parts"][0]["steps"][1],
    ]
    raw["parts"][0]["steps"] = items
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw))
    rules = draft.plan.part_rubric
    assert rules.supplemented_primary
    assert [(s.criterion, s.total_pts) for s in rules.parts[0].steps[:2]] == [
        ("列式 · 设未知数", 1), ("列式 · 写出等量关系", 2)]
    assert saved_draft({**row,"rubric_draft":draft.model_dump(mode="json")}) is not None
    items[1]["total_pts"], items[2]["total_pts"] = 4, 5
    with pytest.raises(RubricAllocationError, match="allocated 3"):
        generated_rubric(row, RubricDefinition(part_rubric=raw))


@pytest.mark.asyncio
async def test_editing_ordinary_allocations_preserves_the_unedited_alternative_policy():
    from backend.services.rubric_drafts import compile_parts_draft
    from backend.tests.test_question_material_format_repair import Provider

    old = make_row("列式3分、计算结果7分")
    _, prior = generated_rubric(old, RubricDefinition(part_rubric=proposed()))
    revised = {**old, "criterion": "列式占4分而计算结果占6分"}
    proposal = proposed(points=(4, 6))
    proposal["parts"][0]["alternative"] = {"maximum": {"points": 6}, "deduct_per_error": 1}
    reply = json.dumps({"part_rubric": proposal})
    updated = await compile_parts_draft(revised, Provider([reply]), previous=prior)
    part, = updated.plan.part_rubric.parts
    assert [s.total_pts for s in part.steps] == [4, 6]
    assert part.alternative == prior.plan.part_rubric.parts[0].alternative

    revised["criterion"] += "。其他解法最多给6分，每错扣1分。"
    edited = await compile_parts_draft(revised, Provider([reply]), previous=prior)
    alt = edited.plan.part_rubric.parts[0].alternative
    assert alt.maximum.resolve(10) == 6 and alt.deduct_per_error == 1


def test_frozen_reference_is_bound_after_sibling_generation_and_teacher_segments_need_sources():
    from backend.services.rubric_drafts import retarget_draft
    from backend.services.math_grading_context import get_math_plan, math_plans_context, scoring_plan
    from backend.domain.errors import ValidationError
    from backend.models import ProblemInfo

    row = make_row("列式3分、计算结果7分")
    raw = proposed()
    raw["answer_segments"] = [{"id": "a1", "origin": "teacher", "text": row["reference_answer"]}]
    raw["parts"][0]["steps"][0]["answer_refs"] = ["a1"]
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw))
    assert draft.plan.adopted_material.stem == row["stem"]
    assert draft.plan.adopted_material.reference_answer == row["reference_answer"]
    problem = ProblemInfo(**row)
    with math_plans_context({"q1": draft.plan}):
        assert get_math_plan(problem)
        changed = problem.model_copy(update={"reference_answer": "改变后的标答"})
        assert get_math_plan(changed) is None
        with pytest.raises(ValidationError, match="frozen question"):
            scoring_plan(changed, None)
    with pytest.raises(RubricAllocationError, match="a1"):
        retarget_draft(draft, {**row, "reference_answer": "改用配方。"})
    raw["answer_segments"][0]["text"] = "并不存在的教师原话"
    with pytest.raises(RubricAllocationError, match="a1"):
        generated_rubric(row, RubricDefinition(part_rubric=raw))
    raw["answer_segments"][0]["text"] = "x=1"
    with pytest.raises(RubricAllocationError, match="a1"):
        generated_rubric({**row, "reference_answer": "x=10"}, RubricDefinition(part_rubric=raw))


def test_one_result_uses_adopted_answer_without_changing_other_parts_or_teacher_rules():
    from backend.agents.incremental_question_preparation import _rows

    row = _rows([dict(number="7", type="计算题", max_score=10,
        stem="完成下列各问。\n(1) 只写最终结果。\n(2) 证明恒等式。",
        reference_answer="(1) 结果为 4。\n(2) 展开可得。")])["q1"]
    raw = proposed()
    raw["parts"] = [dict(id=f"p{i}", label=f"({i})", total_pts=5, alternative={"deduct_per_error": 1},
         steps=[dict(id="s", total_pts=5, criterion=desc)])
         for i, desc in [(1,"结果为 7。"), (2, "展开两边并建立等式。")]]
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw))
    a, b = draft.plan.part_rubric.parts
    assert "标答" in a.steps[0].criterion and "7" not in a.steps[0].criterion
    assert b.steps[0].criterion == raw["parts"][1]["steps"][0]["criterion"]
    row["criterion"] = "第一问接受写成 4 或 4.0。"
    raw["parts"][0]["steps"][0]["criterion"] = "接受写成 4 或 4.0。"
    _, provided = generated_rubric(row, RubricDefinition(part_rubric=raw))
    assert provided.plan.part_rubric.parts[0].steps[0].criterion == "接受写成 4 或 4.0。"
    row = _rows([dict(number="8", type="计算题", max_score=10,
                     stem="试确定标记语句的执行次数，并给出计算过程。", reference_answer="逐次计数。")])["q1"]
    raw = proposed()
    raw["parts"][0]["steps"] = [{"id": "s", "criterion": "列出循环边界并计算。", "total_pts": 10}]
    _, working = generated_rubric(row, RubricDefinition(part_rubric=raw))
    assert working.plan.part_rubric.parts[0].steps[0].criterion == "列出循环边界并计算。"


@pytest.mark.parametrize("teacher,partial_allowed,relevance,flag", [
    (False, True, "partial", True), (True, True, "partial", False),
    (False, False, "partial", True), (False, True, "incorrect", False),
])
def test_zero_with_unfunded_progress_requires_review_only_for_ai_step_rules(teacher, partial_allowed, relevance, flag):
    from backend.agents.multi_expert import _apply_math_review_advisory
    from backend.models import Correction, ExpertResult, ProblemInfo
    from backend.services.math_grading_context import math_plans_context
    from backend.services.rubric_drafts import bind_draft
    from backend.skills.math_grading import MathAssessment, TRACE_VERSION

    row = make_row("列式3分、计算结果7分" if teacher else "")
    criterion, draft = generated_rubric(row, RubricDefinition(part_rubric=proposed()))
    row["criterion"] = criterion
    if not teacher:
        row["ai_completion_provenance"] = {"criterion": {"source_kind": "ai_generated"}}
    plan = bind_draft(draft, row, grading_setup={"allow_partial_credit": partial_allowed})
    problem = ProblemInfo(**row)
    problem._math_rubric_source = {"presentation": {"ai_completion_provenance": row.get("ai_completion_provenance", {})}}
    decision = PartDecision(part_id="p", target_quote="part:p", student_quote="student:1", progress="已得到一个中间不等式。",
        method="reference", relevance=relevance, steps=[dict(id=s, outcome="missed", evidence="student:1", reason="未完成本项")
                                                       for s in ("eq", "val")])
    a = MathAssessment(route_id="parts", route_reason="根据原文", part_decisions=[decision], confidence=1, comment="判断完成。")
    raw = json.dumps({"version":TRACE_VERSION, "plan_id":plan.plan_id,"assessment":a.model_dump(mode="json")})
    votes = [ExpertResult(provider=k, score=0, max_score=10, confidence=1, comment="判断完成。", raw_output=raw) for k in ("a","b")]
    correction = Correction(q_id="q1", type="计算题", score=0, max_score=10, confidence=1,
                            comment="判断完成。", steps=[], expert_results=votes)
    with math_plans_context({"q1": plan}):
        result = _apply_math_review_advisory(correction, problem=problem)
    assert result.requires_human_review is flag and result.score == 0
    assert ("math_scoring_uncertainty" in result.review_reasons) is flag


@pytest.mark.asyncio
async def test_edit_compiler_uses_the_same_source_envelope_and_repair_reason_as_generation():
    from backend.services.rubric_drafts import compile_parts_draft
    from backend.tests.test_question_material_format_repair import Provider

    row = make_row("列式占3分而计算结果占7分。其他解法最多给一半，每错扣1分。")
    raw = proposed()
    part = raw.pop("parts")[0]
    raw.update(steps=part["steps"], alternative={"deduct_per_error": 1})
    both = {**raw, "deductions": [{"id":"e", "criterion":"错误", "deduct_pts":1}]}
    provider = Provider([json.dumps({"part_rubric":both}), json.dumps({"part_rubric":raw})])
    draft = await compile_parts_draft(row, provider)
    frozen, = draft.plan.part_rubric.parts
    assert [s.total_pts for s in frozen.steps] == [3, 7]
    assert frozen.alternative.maximum.resolve(10) == 5 and frozen.alternative.deduct_per_error == 1
    initial = json.loads(provider.calls[0][-1].content)
    assert initial["criterion"] == "[rubric:1] " + row["criterion"]
    assert "teacher_alternative_rules" not in initial and "teacher_ordinary_rules" not in initial
    assert len(provider.calls)==2 and "parts" in provider.calls[1][-1].content


def test_question_metadata_has_one_owner_and_only_alternative_wording_cannot_source_main_steps():
    from backend.services.rubric_drafts import source_bound_definition
    from backend.tools.structured_llm import StructuredOutputInvalidError

    row = make_row("其他正确解法最多给一半，每错扣1分。")
    raw = proposed()
    raw["parts"][0]["steps"][0]["source_quote"] = "模型补充的列式步骤"
    wrapped = source_bound_definition({"part_rubric": raw, "teacher_gaps": []}, row)
    assert "teacher_gaps" not in wrapped and wrapped["part_rubric"]["teacher_gaps"] == []
    _, draft = generated_rubric(row, RubricDefinition.model_validate(wrapped))
    part = draft.plan.part_rubric.parts[0]
    assert part.origin_overrides["criterion"] == "ai" and not part.steps[0].source_quote
    assert part.alternative.maximum.resolve(10) == 5 and part.alternative.deduct_per_error == 1
    raw["total_pts"] = 10
    with pytest.raises(StructuredOutputInvalidError, match="Conflicting question fields"):
        source_bound_definition({"part_rubric": raw, "total_pts": 9}, row)


def test_question_floor_is_bound_separately_from_generated_main_conditions():
    from backend.services.rubric_drafts import source_bound_definition
    row = make_row("非空作答保底4分。其他解法每错扣2分。")
    row["stem"] = "必须用配方法求根。"
    raw = proposed()
    raw["nonblank_floor"] = {"pts": 0}
    raw["parts"][0]["steps"][0]["source_quote"] = "来自标答的配方步骤"
    proposal = source_bound_definition({"part_rubric": raw}, row)
    _, draft = generated_rubric(row, RubricDefinition.model_validate(proposal))
    rules = draft.plan.part_rubric
    assert rules.nonblank_floor.resolve(10) == 4
    assert not rules.parts[0].steps[0].source_quote
    assert rules.parts[0].alternative.maximum.resolve(10) == rules.parts[0].alternative.minimum.resolve(10) == 4


@pytest.mark.asyncio
async def test_invalid_json_repair_can_use_the_last_shared_attempt_with_teacher_input():
    from backend.services.rubric_drafts import compile_parts_draft
    from backend.tests.test_question_material_format_repair import Provider
    row = make_row("列式3分、计算结果7分")
    provider = Provider(['{"part_rubric": ,,,}', '{"part_rubric": ,,,}', json.dumps({"part_rubric": proposed()})])
    draft = await compile_parts_draft(row, provider)
    assert len(provider.calls) == 3 and draft.plan.part_rubric.parts[0].steps[1].total_pts == 7
    assert "validation_feedback" in provider.calls[-1][-1].content


@pytest.mark.parametrize("zero", [0, 0.0, "0"])
def test_zero_alternative_bound_has_the_same_value_in_either_unit(zero):
    from backend.services.part_rubric import Amount
    from pydantic import ValidationError
    assert Amount.model_validate(zero).resolve(7) == 0
    with pytest.raises(ValidationError):
        Amount.model_validate(0.5)


def test_explicit_fraction_endpoints_do_not_infer_a_unit_or_override_points():
    from backend.services.part_rubric import Amount
    from pydantic import ValidationError
    for value in ("0", "1"):
        amount = Amount.model_validate({"fraction": value})
        assert amount.fraction == f"{value}/1" and amount.resolve(7) == int(value) * 7
    for invalid in (1, {"fraction": "2"}, {"fraction": "1", "points": 1}):
        with pytest.raises(ValidationError):
            Amount.model_validate(invalid)


@pytest.mark.parametrize("stem,heading", [
    ("（10 分）设未知数满足条件。", "一.（10 分）设未知数满足条件。"),
    ("(10分)设函数 f。", "一．（10分）设函数 f。"),
])
def test_repeated_question_heading_is_not_an_extra_step(stem, heading):
    row = {**make_row(heading + "\n列式3分，计算结果7分"), "stem": stem}
    def definition(points):
        return RubricDefinition(part_rubric={**proposed(points=points), "stem": stem})
    _, draft = generated_rubric(row, definition((3, 7)))
    assert draft.plan.part_rubric.teacher_rubric == row["criterion"]
    assert [s.total_pts for s in draft.plan.part_rubric.parts[0].steps] == [3, 7]
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")}) is not None
    with pytest.raises(RubricAllocationError):
        generated_rubric(row, definition((7, 3)))


@pytest.mark.parametrize("first", ["一.（8分）设未知数。", "二.（10分）设未知数。", "一.（10分）列式正确。"])
def test_other_or_conflicting_awards_cannot_be_silenced_as_question_headings(first):
    row = {**make_row(first + "\n列式3分，计算结果7分"), "stem": "（10分）设未知数。"}
    with pytest.raises(RubricAllocationError):
        generated_rubric(row, RubricDefinition(part_rubric={**proposed(), "stem": row["stem"]}))


@pytest.mark.parametrize("heading,count,value", [
    ("分别描述这些现象（每小题5分，共10分）", 2, 5),
    ("判断下列命题（合计12分，每小问4分）", 3, 4),
    ("Discuss the sources (2 marks each, 8 marks total)", 4, 2),
])
def test_shared_score_heading_does_not_spend_the_budget_twice(heading, count, value):
    from backend.services.question_structure import build_major_question_structure
    labels = [f"({i + 1})" for i in range(count)]
    awards = [f"{label} 说明依据{value}分" for label in labels]
    row = make_row("\n".join([heading, *awards]))
    row.update(stem="\n".join([heading, *(f"{label} example" for label in labels)]), max_score=count * value)
    row["question_structure"] = build_major_question_structure(row, major_order=0).model_dump()
    parts = [{"id": f"p{i}", "label": label, "stem": "example", "total_pts": value,
              "steps": [{"id": "s", "criterion": "说明依据", "total_pts": value, "source_quote": quote}],
              "alternative": {"deduct_per_error": 1}} for i, (label, quote) in enumerate(zip(labels, awards), 1)]
    definition = RubricDefinition(part_rubric={"id": "q1", "label": "1", "stem": row["stem"],
                                                "total_pts": row["max_score"], "parts": parts})
    _, draft = generated_rubric(row, definition)
    assert [part.total_pts for part in draft.plan.part_rubric.parts] == [value] * count
    assert saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")})


def test_duplicate_score_lines_require_a_range_with_distinct_step_evidence():
    row = make_row("列式\n（5分）\n计算结果\n（5分）")

    def definition(quotes):
        return RubricDefinition(part_rubric=proposed(points=(5, 5), quotes=quotes))

    with pytest.raises(RubricAllocationError, match="rubric:N-M"):
        generated_rubric(row, definition(("（5分）", "（5分）")))
    _, draft = generated_rubric(row, definition(("列式\n（5分）", "计算结果\n（5分）")))
    assert [s.total_pts for s in draft.plan.part_rubric.parts[0].steps] == [5, 5]


@pytest.mark.parametrize("prefix", ["每", "每个", "每一", "各"])
def test_per_item_rate_is_not_a_reference_to_one_numbered_child(prefix):
    import re

    from backend.services.question_structure import _allocation_marker_pattern

    pattern = _allocation_marker_pattern("(2)")
    assert not re.search(pattern, prefix + "小题 2 分")
    assert re.search(pattern, "第2小题给分")
    assert re.search(pattern, "小题 2 采用其他方法")


@pytest.mark.parametrize("quote", ["论证成立。……（3分）", "Justify the result (3 marks)"])
def test_step_split_notice_survives_reload_and_respects_prior_confirmation(quote):
    from types import SimpleNamespace
    from backend.services.task_facade import _math_rubric_advisory

    row = make_row(quote + "\n计算结果7分")
    raw = proposed()
    raw["parts"][0]["steps"][:1] = [
        dict(id="a", criterion="Choose a method", total_pts=0.5, source_quote=quote),
        dict(id="b", criterion="Justify its use", total_pts=2.5, source_quote=quote),
    ]
    _, draft = generated_rubric(row, RubricDefinition(part_rubric=raw))
    plan = saved_draft({**row, "rubric_draft": draft.model_dump(mode="json")}).plan
    assert plan.part_rubric.supplemented_primary
    assert plan.part_rubric.teacher_rubric == row["criterion"]
    question = SimpleNamespace(q_id="q1", source={})
    for language, expected in (("zh", "AI 细分"), ("en", "split by AI")):
        notice, = _math_rubric_advisory(question, plan, language)
        assert notice["severity"] == "warning"
        assert notice["details"]["reason"] == "supplemented_primary"
        assert expected in notice["details"]["message"]
        assert "0.5 + 2.5" in notice["details"]["message"]
    explained = plan.model_copy(update={"advisories": ("两个步骤分配为 0.5 + 2.5 分。",)})
    notice, = _math_rubric_advisory(question, explained, "zh")
    assert notice["details"]["message"].count("0.5 + 2.5") == 1
    # Old drafts may predate the server-side flag. Never rewrite them on read.
    old = plan.model_copy(update={"part_rubric": plan.part_rubric.model_copy(update={"supplemented_primary": False})})
    assert _math_rubric_advisory(question, old, "zh")
    assert not old.part_rubric.supplemented_primary
    question.source = {"presentation": {"reviewed_rubric_advisory_fingerprint": plan.input_fingerprint}}
    assert not _math_rubric_advisory(question, old, "zh")


@pytest.mark.parametrize(("quote", "supplemented"), [
    ("两步平分 3 分", False),
    ("作角平分线并证明结论 3 分", True),
    ("Justify the equally likely cases (3 marks)", True),
    ("Split 3 marks equally between the two steps", False),
])
def test_only_explicit_even_allocation_exempts_an_equal_split(quote, supplemented):
    raw = proposed()
    raw["parts"][0]["steps"][:1] = [
        dict(id="a", criterion="Set up", total_pts=1.5, source_quote=quote),
        dict(id="b", criterion="Simplify", total_pts=1.5, source_quote=quote),
    ]
    _, draft = generated_rubric(make_row(quote + "，计算结果7分"), RubricDefinition(part_rubric=raw))
    assert draft.plan.part_rubric.supplemented_primary is supplemented
