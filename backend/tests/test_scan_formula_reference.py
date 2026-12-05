import pytest

from backend.recognition.formula_panel import conflicting_heading
from backend.recognition.models import NormalizedRegionV1, RecognitionPolicyV1
from backend.recognition.planner import (
    EngineCapabilitiesV1,
    PageObservationV1,
    RecognitionPlanRequestV1,
    plan_recognition,
)
from backend.services.count_witnesses import (
    marked_counts,
    counterexample,
    reference_error,
    submitted_count_checks,
)
from backend.services.growth_order import ordered_growth_classes


@pytest.mark.parametrize("text,stem,withdrawn", [
    ("得 a=b。等等，让我们仔细推导这一关系。", "求 a。", True),
    ("得 a=b。我们刚才算错了。重新算，得到 a=c。", "求 a。", True),
    ("有同学写 a=b。不对。我们重新算，得到 a=c。", "求 a。", False),
    ("This gives 7. Wait, let me recalculate the derivative.", "Find the slope.", True),
    ("乘积不对易，故该群非交换。", "证明结论。", False),
    ("Assume the claim is false. This gives a contradiction.", "Prove the claim.", False),
    ("得 a=b。等等，让我们仔细推导。", "分析下列推导中的错误。", False),
])
def test_only_unrequested_self_retractions_in_generated_work_are_flagged(text, stem, withdrawn):
    from backend.agents.ingest_agent import _withdrawn_derivation
    assert bool(_withdrawn_derivation(text, {"type": "推理题", "stem": stem})) == withdrawn


def test_narrow_panel_only_when_selected_without_displacing_the_page():
    panel = NormalizedRegionV1(x0=0.1, y0=0.5, x1=0.8, y1=0.6)
    observations = [
        PageObservationV1(page_number=1, formula_panels=[panel], risks=["diagram"])
    ]
    engine = EngineCapabilitiesV1(
        route_id="reader",
        fingerprint="reader",
        visual_inputs=["page_image"],
        region_reads=True,
    )

    def plan(purpose, cap, version="printed-formula-panels-v1"):
        request = RecognitionPlanRequestV1(
            purpose=purpose,
            scope="pages",
            total_pages=1,
            requested_pages=[1],
            observations=observations,
        )
        return plan_recognition(
            request,
            engine=engine,
            policy=RecognitionPolicyV1(version=version, max_initial_calls=cap),
        )

    assert plan("problems", 2).decisions[0].regions == [NormalizedRegionV1(), panel]
    for old in (
        plan("problems", 1),
        plan("submissions", 2),
        plan("problems", 2, "faithful-v2"),
    ):
        assert old.initial_calls == 1 and old.decisions[0].regions == [
            NormalizedRegionV1()
        ]


def test_formula_comparison_and_unaffected_neighbour():
    whole = r"1. 10② 函数：$n^n$, $2^n$, $n/\log_{2}2$, $n^2$" + "\n1.12 判断下列结论。"
    crop = r"1.10(2) 函数：$n^{n},2^{n},n/\log_{n}{2},n^2$"
    assert conflicting_heading(whole, crop) == "1.10"
    assert conflicting_heading(whole, crop.replace("_{n}{2}", "_2 2")) is None
    assert conflicting_heading(whole, crop.replace("1.10", "1.09")) is None
    assert conflicting_heading(whole + "\n" + whole, crop) is None


def test_loop_boundaries_and_source_dependent_checks_are_bounded():
    stem = """设 n 为正整数。求 @ 语句执行次数。
(1) i=1; while (i<n) { @ i++; }
(2) $i=1$; do { @ $i++$; } while ($i<n$);
(3) i=2; j=3; while(j>0){ @ if (i>3) {i-=2; j--;} else i++;}
(4) while(external) { @ x++; }
(5) while(1) { @ x++; }"""
    result = marked_counts(stem)
    assert set(result) == {"(1)", "(2)", "(3)"}
    assert result["(1)"]["samples"]["1"] == 0 and result["(2)"]["samples"]["1"] == 1
    assert result["(3)"]["exact"] == 9
    assert "n=1" in counterexample("n-1", result["(2)"])
    assert counterexample("max(1,n-1)", result["(2)"]) is None
    assert marked_counts("写出证明过程。") == {}
    assert set(
        marked_counts(stem.replace("n 为正整数", "n 为正整数且 n>2"))["(2)"]["samples"]
    ) == {"4", "5"}
    assert reference_error("(1) n-1\n(2) n-1\n(3) 9", result).startswith("(2) n=1")


def test_graded_count_expression_needs_a_located_closed_answer():
    answers = "(1) n-1\n(2) 3*4=12\n(3) 未作答"
    result = submitted_count_checks(
        answers, {"(1)": {"samples": {"1": 1, "4": 3}}, "(2)": {"exact": 12}}
    )
    assert "n=1" in result["(1)"]["counterexample"]
    assert result["(2)"]["confirmed_exact_count"] == 12


def test_growth_equivalence_and_factorial_and_quasipolynomial():
    stem = r"按增长率由小到大排列：$n^{\log_2 n}$, $n!$, $(3/2)^n$, $n^n$, $n\log_2 n$, $n/\log_n 2$, $\sqrt{n}$, $n$。"
    groups = ordered_growth_classes(stem)
    assert groups == [
        [r"\sqrt{n}"],
        ["n"],
        [r"n\log_2 n", r"n/\log_n 2"],
        [r"n^{\log_2 n}"],
        ["(3/2)^n"],
        ["n!"],
        ["n^n"],
    ]
    assert not ordered_growth_classes(stem.replace("n!", "arbitrary(n)"))
    assert not ordered_growth_classes(stem.replace("小到大", "大到小"))


@pytest.mark.parametrize(("left", "right"), [("$$", "$$"), (r"\[", r"\]")])
def test_growth_evidence_for_split_display_lists_requires_a_separator(left, right):
    quotient = r"\frac{n}{\log_2 n}"
    stem = f"按增长率由小到大排列：{left}n, n^2,{right}\n{left}{quotient}.{right}"
    assert ordered_growth_classes(stem) == [[quotient], ["n"], ["n^2"]]
    assert not ordered_growth_classes(stem.replace("n^2,", "n^2"))
    assert not ordered_growth_classes(stem.replace("n^2,", "n^2 +"))
    assert not ordered_growth_classes(stem.replace(quotient, "unknown(n)"))


def test_monotone_invariants_and_restricted_domain_do_not_establish_unrelated_formulas():
    stem = """设 n 为正整数。求 @ 语句频度。
(1) i=1;j=0;while(i+j<=n){ @ if(i>j)j++;else i++; }
(2) bound=n;c=0;while(bound>=(c+1)*(c+1)){ @ c++; }
(3) bound=n;c=0;while(bound>=(c+1)*(c+1)){ @ c++; bound--; }"""
    witnesses = marked_counts(stem)
    assert witnesses["(1)"]["formula"] == "n"
    assert witnesses["(2)"]["formula"] == "isqrt(n)"
    assert "formula" not in witnesses["(3)"]
    evidence = submitted_count_checks(
        r"(1) $n$" + "\n" + r"(2) $[\sqrt{n}]$", witnesses
    )
    assert evidence["(2)"] == {"proven_formula": "isqrt(n)"}
    assert not marked_counts(stem.replace("正整数。", "正整数，且为偶数。"))
    assert not submitted_count_checks("(1) 0=12", {"(1)": {"exact": 12}})


@pytest.mark.asyncio
async def test_actual_scanned_page_reserves_whole_page_and_keeps_disagreement_local():
    import io
    import pymupdf
    from PIL import Image
    from backend.tests.test_recognition_agent import Engine, request
    from backend.agents.recognition_agent import RecognitionAgent

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=640)
        for box in [(25, 20, 350, 260), (25, 290, 350, 330)]:
            buf = io.BytesIO()
            Image.new("RGB", (600, 80), color="#333333").save(buf, format="PNG")
            page.insert_image(box, stream=buf.getvalue(), keep_proportion=False)
        data = pdf.tobytes()

    class Reader(Engine):
        async def recognize(self, unit):
            self.reads.append(unit)
            whole = unit.region == NormalizedRegionV1()
            return self.candidate(
                r"1.10 Formulas: $n^n,2^n,n/\log_2 2,n^2$" + "\n1.12 Statements."
                if whole
                else r"1.10 Formulas: $n^n,2^n,n/\log_n 2,n^2$"
            )

    from backend.recognition.runtime import RecognitionCapacity

    reader = Reader()
    batch = await RecognitionAgent(reader, capacity=RecognitionCapacity()).recognize(
        request(
            data,
            scope="pages",
            pages=[1],
            policy=RecognitionPolicyV1(version="printed-formula-panels-v1"),
        ),
        data,
        authorized_owner_id="owner",
        prompt_version="faithful-reader-v2",
    )
    assert len(reader.reads) == 2
    assert batch.document.coverage.processed_pages == [1]
    assert batch.document.pages[0].formula_conflicts == ["1.10"]
    assert not batch.document.unaligned_units


def test_single_fenced_program_and_reference_to_the_wrong_algebra_are_distinct():
    stem = "求 @ 语句的执行次数。\n```c\nx=0; while(x<3) { @ x++; }\n```"
    assert marked_counts(stem) == {"question": {"exact": 3}}
    assert (
        conflicting_heading(r"1.8 A: $2^n,n^n,n^2,3^n$", r"1.8 A: $2^n,n^\pi,n^2,3^n$")
        == "1.8"
    )
    assert (
        conflicting_heading(r"1.8 A: $2^n,n^n,n^2,3^n$", r"1.8 A: $2^n,n^2,3^n$")
        == "1.8"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,corrected", [("replace", True), ("still_unknown", False), ("unrelated_edit", False)])
async def test_formula_conflict_gets_one_image_recheck_without_losing_other_questions(outcome, corrected):
    import io
    import json
    import pymupdf
    from PIL import Image
    from backend.tests.test_recognition_agent import Engine, request
    from backend.agents.recognition_agent import RecognitionAgent
    from backend.recognition.runtime import RecognitionCapacity

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=640)
        for box in [(25, 20, 350, 260), (25, 290, 350, 330)]:
            buf = io.BytesIO()
            Image.new("RGB", (600, 80), color="#333333").save(buf, format="PNG")
            page.insert_image(box, stream=buf.getvalue(), keep_proportion=False)
        data = pdf.tobytes()
    whole = r"1.10 Formulas: $n^n,2^n,n/\log_2 2,n^2$" + "\n1.12 Statements."
    panel = r"1.10 Formulas: $n^n,2^n,n/\log_n 2,n^2$"

    class Reader(Engine):
        def __init__(self):
            super().__init__()
            self.caps = self.caps.model_copy(update={"semantic_repair": True, "response_recheck": True})
            self.rechecks = []

        async def recognize(self, unit):
            self.reads.append(unit)
            return self.candidate(whole if unit.region == NormalizedRegionV1() else panel)

        async def repair(self, unit):
            self.rechecks.append(unit)
            assert unit.repair_context.formula_headings == ["1.10"]
            assert unit.repair_context.formula_comparisons == [panel]
            replacement = panel + "\n1.12 Statements."
            if outcome == "unrelated_edit":
                replacement = panel + "\n1.12 Different question."
            return self.candidate(json.dumps({"decision": "still_unknown" if outcome == "still_unknown" else "replace",
                "text": "" if outcome == "still_unknown" else replacement,
                "source_evidence": "The printed logarithm has subscript n."}))

    reader = Reader()
    result = await RecognitionAgent(reader, capacity=RecognitionCapacity()).recognize(
        request(data, scope="pages", pages=[1], policy=RecognitionPolicyV1(version="printed-formula-panels-v2")),
        data, authorized_owner_id="owner", prompt_version="faithful-reader-v2")
    assert len(reader.reads) == 2 and len(reader.rechecks) == 1
    assert result.safe_error_code is None
    assert result.document.coverage.processed_pages == [1]
    assert not result.document.coverage.failed_pages
    assert result.document.final_markdown == (panel + "\n1.12 Statements." if corrected else whole)
    assert result.document.pages[0].formula_conflicts == ["1.10"]


def test_formula_recheck_cannot_change_neighbouring_code_indentation():
    from backend.recognition.formula_panel import isolated_formula_update
    before = "1.10 Formulas: $n^n$\n1.12 Code:\nif x:\n    y()"
    after = "1.10 Formulas: $n^2$\n1.12 Code:\nif x:\ny()"
    assert not isolated_formula_update(before, after, ["1.10"])


def test_formula_summary_binds_to_the_disputed_number_and_is_idempotent():
    from backend.services.question_sources import attach_recognition_review

    rows = {"qa": {"number": "1.10"}, "qb": {"number": "1.12"}}
    source = {"recognition": {"operation_id": "op", "formula_conflicts": ["1.10"]}}
    attach_recognition_review(rows, [source])
    attach_recognition_review(rows, [source])
    assert [i["code"] for i in rows["qa"]["preparation_issues"]] == [
        "recognition_needs_review"
    ]
    assert not rows["qb"].get("preparation_issues")


@pytest.mark.asyncio
@pytest.mark.parametrize("printed_number", ["1.10", "1.10②", "1．10②"])
async def test_formula_disagreement_warns_without_skipping_question_materials(
    monkeypatch, printed_number,
):
    from unittest.mock import AsyncMock
    from backend.agents import incremental_question_preparation as inc
    from backend.tests.test_incremental_question_preparation import (
        setup,
        row,
        generated,
        persisted,
    )
    from backend.domain.errors import ValidationError

    page_text = (
        f"{printed_number} Order the functions.\n1.12 Judge these statements."
    )
    owner, _, op, pipeline = await setup(monkeypatch, text=page_text)

    async def read(source, *, on_pages):
        await on_pages(
            [dict(page_number=1, text=page_text, formula_conflicts=["1.10"],
                  formula_disputes={"1.10": [{"position": 12, "readings": ["a^n", "a^m"]}]})]
        )
        draft, text, payload = source
        return (
            draft,
            text,
            {
                **payload,
                "recognition": {
                    "coverage": {"requested_pages": [1], "processed_pages": [1]}
                },
            },
        )

    pipeline.read_source = read
    monkeypatch.setattr(
        inc,
        "_extract_problems_call",
        AsyncMock(return_value=inc._rows([row(printed_number), row("1.12")])),
    )
    attempted = []

    async def complete(data, targets, *args, **kwargs):
        attempted.append(data["q1"]["number"])
        return [
            generated(t["target"], "Complete neighbouring material.") for t in targets
        ]

    monkeypatch.setattr(inc, "generate_missing_question_materials", complete)
    await pipeline.run()
    _, rows = persisted(owner, op)
    by_number = {r["number"]: r for r in rows.values()}
    assert set(attempted) == {printed_number, "1.12"}
    assert by_number["1.12"]["criterion"] and by_number[printed_number]["criterion"]
    assert any(
        i["details"].get("reason") == "conflicting_printed_formula"
        and i["severity"] == "warning" and i["code"] == "recognition_needs_review"
        and i["details"]["formula_items"] == [{"position": 12, "readings": ["a^n", "a^m"]}]
        for i in by_number[printed_number]["preparation_issues"]
    )
    progress = await pipeline.reporter.snapshot()
    assert progress.total_questions == 2
    assert len(progress.completed_question_ids) == 2
    assert not progress.failed_question_ids


@pytest.mark.parametrize(
    "qualifier", ["且 n≠1", r"，且 $n\ne 1$", " where n != 1", "，n 不等于 1"]
)
def test_count_samples_obey_the_complete_stated_domain(qualifier):
    stem = f"设 n 为正整数{qualifier}。求 @ 语句执行次数。\n(1) i=1; do {{ @ i++; }} while(i<n);\n(2) i=0;while(i<n){{ @ i++; }}"
    checks = marked_counts(stem)
    assert checks and all(set(w["samples"]) == {"2", "4", "5"} for w in checks.values())
    assert reference_error("(1) n-1\n(2) n", checks) is None
    assert not submitted_count_checks("(1) n-1\n(2) n", checks)


def test_single_program_accepts_worked_answers_and_rejects_wrong_result():
    from types import SimpleNamespace
    from backend.services.count_witnesses import require_consistent_count_grades

    stem = "求 @ 语句的执行次数。\n```c\nx=0; while(x<3){ @ x++; }\n```"
    checks = marked_counts(stem)
    assert reference_error("4", checks)
    assert not reference_error("因此执行次数为 3。", checks)
    results = submitted_count_checks("4", checks)
    assert "counterexample" in results["question"]
    rule = SimpleNamespace(
        teacher_rubric=None,
        parts=[
            SimpleNamespace(
                label=None,
                id="singleton",
                steps=[SimpleNamespace(criterion="给出执行次数")],
            )
        ],
    )
    draft = SimpleNamespace(
        part_decisions=[
            SimpleNamespace(
                part_id="singleton", relevance="complete", method="reference", steps=[]
            )
        ]
    )
    with pytest.raises(ValueError, match="counterexample|cannot be complete"):
        require_consistent_count_grades(
            results, SimpleNamespace(part_rubric=rule), draft, "4", stem
        )


@pytest.mark.parametrize(
    "qualification",
    ["，只取斐波那契数列第十项", " that is a power of three", " 且 n mod 3 = 2"],
)
def test_unparsed_domain_is_never_assumed_to_contain_test_inputs(qualification):
    source = (
        "设 n 为正整数"
        + qualification
        + "。求 @ 语句频度。\n(1) i=0;while(i<n){ @ i++; }\n(2) i=0;while(i<3){ @ i++; }"
    )
    assert "(1)" not in marked_counts(source)
    assert marked_counts(source)["(2)"] == {"exact": 3}


def test_unrecognized_local_domain_only_disables_that_parts_parametric_samples():
    stem = "设 n 为正整数。求 @ 语句频度。\n(1) i=0; // only when n is a square\nwhile(i<n){ @ i++; }\n(2) i=0;while(i<n){ @ i++; }"
    assert set(marked_counts(stem)) == {"(2)"}
    assert not counterexample("n", {"exact": 3})


def test_plain_singleton_uses_full_program_and_english_restricted_domain():
    stem = "Let n be a positive integer and n != 1. Determine the execution count of the marked statement:\ni=1; while(i<n) { @ i++; }"
    witnesses = marked_counts(stem)
    assert set(witnesses["question"]["samples"]) == {"2", "4", "5"}
    assert not reference_error("n-1", witnesses)
    assert reference_error("n", witnesses)
    assert not marked_counts(stem + "\nOnly consider prime n.")
    assert not counterexample(None, {"exact": 3})


@pytest.mark.parametrize("base", [".5", "0.5", "(.5)", "(0.5)", "(1/2)", r"\frac{1}{2}"])
def test_decay_keeps_the_exact_source_expression(base):
    term = f"{base}^n"
    assert ordered_growth_classes(f"按增长率由小到大排列：${term}$, $2^n$, $n$.") == [
        [term],
        ["n"],
        ["2^n"],
    ]


@pytest.mark.parametrize(
    "scope",
    [
        "n趋于0+",
        r"n\to0^{+}",
        "n → 1",
        "n → −∞",
        "as n tends to zero from above",
        "in a neighbourhood of the origin",
        "n→∞ 或 n→0",
        "0<n<1",
    ],
)
def test_unproved_limit_never_reuses_infinity_order(scope):
    assert ordered_growth_classes(f"按增长率由小到大排列（{scope}）：n、n^2、n^3") == []


@pytest.mark.parametrize("scope", [r"当 $n\to +\infty$ 时", "as n tends to infinity", "n→∞"])
def test_explicit_positive_infinity_keeps_ordinary_growth_order(scope):
    assert ordered_growth_classes(f"按增长率由小到大排列（{scope}）：n^3、n、n^2") == [
        ["n"],
        ["n^2"],
        ["n^3"],
    ]


@pytest.mark.parametrize("term", ["-.5^n", "2(3)^n", "1.2.3^n", "1 2^n", "2^(3)4", "log_(2)3n", "log_2(3)n"])
def test_unsupported_tokens_cannot_turn_into_different_supported_terms(term):
    assert ordered_growth_classes(f"按增长率由小到大排列：{term}, n, 2^n") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("按增长率由小到大排列：.5^n、n、2^n", [[".5^n"], ["n"], ["2^n"]]),
        ("按增长率由小到大排列（n趋于0+）：n、n^2、n^3", None),
        ("按增长率由小到大排列：n^2/3、n^(2/3)、n", [["n^(2/3)"], ["n"], ["n^2/3"]]),
        ("按增长率由小到大排列：3/2^n、(3/2)^n、n", [["3/2^n"], ["n"], ["(3/2)^n"]]),
    ],
)
async def test_generator_and_grader_receive_only_supported_growth_evidence(stem, expected):
    import json
    from backend.agents.ingest_agent import generate_missing_question_materials
    from backend.models import ProblemInfo, StudentAnswerInfo
    from backend.services.math_rubric_plan import fallback_math_rubric_plan
    from backend.skills.math_grading import MathGradingSkill
    from backend.tests.test_question_material_format_repair import Provider, valid

    p = ProblemInfo(
        q_id="q1",
        number="1",
        type="计算题",
        stem=stem,
        criterion="排序正确给满分",
        reference_answer="按题意排序",
    )
    answer = StudentAnswerInfo(q_id=p.q_id, number=p.number, type=p.type, content="见排序")
    grading = MathGradingSkill(None)._prompt(p, answer, fallback_math_rubric_plan(p), "")
    grade_context = json.loads(grading.split("INPUT DATA:\n")[-1])
    provider = Provider([valid()])
    await generate_missing_question_materials(
        {"q1": p.model_dump()},
        [{"target_id": "q1:reference_answer", "q_id": "q1", "target": "reference_answer"}],
        6,
        provider,
    )
    text = provider.calls[0][-1].content
    generator_context = json.JSONDecoder().raw_decode(text[text.index("{") :])[0]
    for context in (grade_context, generator_context["known_problems"][0]):
        assert context.get("source_growth_order") == expected
        assert ("growth_order_instruction" in context) == (expected is not None)


def test_textbook_heading_and_tex_orders_keep_supported_equivalences():
    stem = r"1.10② 按增长率由小至大的顺序排列下列各函数：$2^{100}$, $n^{2/3}$, $n\log_{2}{n}$, $n/\log_{n}{2}$, $n^{n}$"
    assert ordered_growth_classes(stem) == [
        ["2^{100}"],
        ["n^{2/3}"],
        [r"n\log_{2}{n}", r"n/\log_{n}{2}"],
        ["n^{n}"],
    ]


@pytest.mark.asyncio
async def test_generated_reference_repair_rechecks_the_withdrawn_step():
    import json
    from backend.agents.ingest_agent import generate_missing_question_materials
    from backend.tests.test_question_material_format_repair import Provider

    target = dict(q_id="q1", target="reference_answer", target_id="q1:reference_answer")
    def answer(text):
        return json.dumps({"candidates": [{**target, "text_value": text}]}, ensure_ascii=False)
    fixed = "代入定义得到等式两边均为 4。"
    provider = Provider([answer("左侧为 7。等等，让我们重新算一遍。得到 4。"), answer(fixed)])
    material, = await generate_missing_question_materials({"q1": {
        "type": "推理题", "stem": "验证等式。", "max_score": 10}}, [target], 1, provider)
    assert material.text_value == fixed and len(provider.calls) == 2
    assert "Recompute" in provider.calls[1][-1].content


def test_changed_script_survives_a_merged_expression_elsewhere_in_an_aligned_list():
    whole = r"2.7 排列：$1,a^r,b,c,d,x_2y_2,e,f$"
    panel = r"2.7 排列：$1,a^n,b,c,d,x_n,y^2,e,f$"
    assert conflicting_heading(whole, panel) == "2.7"
    assert conflicting_heading(r"2.7 排列：$1,a,b,c,d,x_2y_2,e,f$",
                               r"2.7 排列：$1,a,b,c,d,x_2,y_2,e,f$") is None
    assert conflicting_heading(whole, r"2.7 排列：$b,c,d,x_n,y^2,e$") is None
    assert conflicting_heading(r"2.7 排列：$1,x^2,a,b,f$", r"2.7 排列：$1,p,q,r^3,t,f$") is None


@pytest.mark.parametrize(("first", "second", "expected"), [
    (r"\log_2 n", r"\log_2^2 n", True),
    (r"v_i^k", r"v_i", True),
    (r"n/\log_2 n", r"n/\log_2 2", True),
    (r"\log_2(n)", r"\log_2 n", False),
    (r"v_i^k", r"v^k_i", False),
    (r"\log_{2}n", r"\log_2 n", False),
    (r"x^{2i}", r"x^{2j}", True),
])
def test_script_presence_on_the_same_atom(first, second, expected):
    def section(term):
        return "4.7  Compare: $a,b," + term + ",c,d$"
    assert bool(conflicting_heading(section(first), section(second))) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["agrees", "third_read", "unknown", "budget", "window_limit", "token_limit"])
async def test_recheck_uses_the_disputed_source_panel_and_preserves_raw_neighbours(decision):
    import io
    import pymupdf
    from PIL import Image
    from backend.agents.recognition_agent import RecognitionAgent
    from backend.recognition.runtime import RecognitionCapacity
    from backend.services.question_sources import attach_recognition_review
    from backend.skills.recognition_reader import faithful_repair_prompt
    from backend.tests.test_recognition_agent import Engine, request

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=640)
        for box in [(25, 20, 350, 260), (25, 290, 350, 330)]:
            buf = io.BytesIO()
            Image.new("RGB", (600, 80), color="#333333").save(buf, format="PNG")
            page.insert_image(box, stream=buf.getvalue(), keep_proportion=False)
        data = pdf.tobytes()

    prefix = "Header\n3.1 Preserve:  a  +  b\n\n4.7② Compare: "
    original = r"$a,b,v_i,c,d$"
    corrected = r"$a,b,v_i^k,c,d$"
    suffix = "\nDo not omit this condition.\n4.8 Code:\nif x:\n    y()\n"
    whole = prefix + original + suffix
    panel = "4.7② Compare: " + corrected
    class Reader(Engine):
        def __init__(self):
            super().__init__()
            self.caps = self.caps.model_copy(update={"semantic_repair": True, "response_recheck": True})
            self.rechecks = []

        async def recognize(self, unit):
            self.reads.append(unit)
            return self.candidate(whole if unit.region == NormalizedRegionV1() else panel)

        async def repair(self, unit):
            self.rechecks.append(unit)
            assert unit.region == self.reads[1].region != NormalizedRegionV1()
            assert unit.payload == self.reads[1].payload
            assert unit.max_output_tokens == (94 if decision == "token_limit" else 6144)
            prompt = faithful_repair_prompt(unit)
            assert "Do not omit this condition." not in prompt and "if x:" not in prompt
            return self.candidate({"agrees": corrected, "third_read": r"$a,b,v_i^j,c,d$",
                                   "unknown": "[unclear]", "token_limit": "[unclear]"}[decision])

    reader = Reader()
    policy = RecognitionPolicyV1(version="printed-formula-panels-v3", max_patches=0 if decision == "budget" else 1,
                                 max_output_tokens=96 if decision == "token_limit" else 32768)
    async def reserve(kind):
        assert kind == "patch"
        return decision != "window_limit"

    result = await RecognitionAgent(reader, capacity=RecognitionCapacity(), repair_admission=reserve).recognize(
        request(data, scope="pages", pages=[1], policy=policy), data,
        authorized_owner_id="owner", prompt_version="faithful-reader-v3")
    assert len(reader.reads) == 2 and len(reader.rechecks) == (0 if decision in {"budget", "window_limit"} else 1)
    assert result.document.final_markdown == (prefix + corrected + suffix if decision == "agrees" else whole)
    page, = result.document.pages
    assert page.formula_conflicts == ["4.7"] and page.spans[0].confidence == "low"
    if decision == "window_limit":
        assert "repair_patch_limit" in result.repair_execution.stop_codes
    if decision not in {"budget", "window_limit"}:
        assert page.spans[0].patch.status == ("applied" if decision == "agrees" else "still_unknown")
    rows = {"qa": {"number": "4.7"}, "qb": {"number": "4.8"}}
    attach_recognition_review(rows, [{"recognition": {"operation_id": "capture", "formula_conflicts": page.formula_conflicts}}])
    assert any(i["details"]["reason"] == "conflicting_printed_formula" for i in rows["qa"]["preparation_issues"])
    assert not rows["qb"].get("preparation_issues")


@pytest.mark.parametrize("danger", [
    r"$a,b,x_i^2,c+d$",
    r"$a,b,x_i^2,c-d$" + "\nA new instruction.",
    r"$a,b,x_i^2,c.d$",
    r"$a,b,x_i^2,c^d$",
    r"$a,b,x_i^2,c$ $-d$",
    r"$a,b,x_i^2,c$.$-d$",
])
def test_an_unwitnessed_operator_decimal_or_extra_prose_cannot_replace_source(danger):
    from backend.recognition.formula_panel import confirmed_formula_list
    before = r"2.7 Constants: $a,b,x_i,c-d$"
    crop = r"2.7 Constants: $a,b,x_i^2,c-d$"
    assert confirmed_formula_list(before, crop, "2.7", danger) is None


def test_only_one_locatable_math_list_may_be_spliced():
    from backend.recognition.formula_panel import confirmed_formula_list
    crop = r"2.7 Compare: $a,x_i^2,c$"
    observed = r"$a,x_i^2,c$"
    for source in (
        r"2.7 First $a,b,c$. Now consider $a,x_i,c$",
        r"2.7 Values: $a,x_i,c$" + "\n" + r"2.7 Other values: $a,b,c$",
        r"3.7 Values: $a,x_i,c$",
    ):
        assert confirmed_formula_list(source, crop, "2.7", observed) is None


@pytest.mark.parametrize("target, expected", [("1.10", ["circle"]), ("1.102", ["digits"])])
def test_printed_circle_does_not_change_a_decimal_question_identity(target, expected):
    from backend.services.question_sources import attach_recognition_review
    rows = {"circle": {"number": "1.10②"}, "digits": {"number": "1.102"}}
    attach_recognition_review(rows, [{"recognition": {"operation_id": "scan", "formula_conflicts": [target]}}])
    assert [key for key, row in rows.items() if row.get("preparation_issues")] == expected
    assert [row["number"] for row in rows.values()] == ["1.10②", "1.102"]


@pytest.mark.parametrize("rows, target, expected", [
    ({"a": {"number": "1.10①"}, "b": {"number": "1.10②"}}, "1.10", []),
    ({"a": {"number": "1.10②"}}, "1.102", []),
    ({"a": {"number": "1.102", "source_display_number": "1.10②"}}, "1.102", []),
    ({"a": {"number": "1.102", "source_display_number": "1.10②"}}, "1.10", ["a"]),
    ({"a": {"number": "1.102"}}, "1.10", []),
])
def test_ambiguous_or_unwitnessed_printed_labels_do_not_acquire_formula_warnings(rows, target, expected):
    from backend.services.question_sources import attach_recognition_review
    attach_recognition_review(rows, [{"recognition": {"operation_id": "scan", "formula_conflicts": [target]}}])
    assert [key for key, row in rows.items() if row.get("preparation_issues")] == expected


@pytest.mark.parametrize("separator", [r",\ ", r",\,", r",\;", r",\!"])
def test_tex_spacing_cannot_hide_an_exponent_conflict_in_the_source_list(separator):
    whole = r"4.7 Compare: \(x^7\), \(x^{1/3}\), \(a_2\), \(b^4\), \(c\), \(d\)"
    terms = ["x^7", "x^{2/3}", "a_2", "b^4", "c", "d"]
    crop = "4.7 Compare: " + r"\(" + separator.join(terms) + r"\)"
    assert conflicting_heading(whole, crop) == "4.7"
    assert conflicting_heading(whole.replace("1/3", "2/3"), crop) is None
    assert conflicting_heading(whole, crop.replace("4.7", "4.70")) is None


def test_explicit_tex_spacing_preserves_other_commands_and_decimal_operators():
    from backend.recognition.formula_panel import _items
    source = r"$-1.5,\ 2 + 3,\ x\neq y,\ \frac{1}{2},\ x \\ y$"
    terms = _items(source, explicit_tex_spacing=True)
    assert terms == ["-1.5", "2+3", r"x\neq y", r"\frac12", r"x\\y"]
    assert _items(r"$0,\ n^2,\ 3,\ 4$") != _items(r"$0,n^2,3,4$")


@pytest.mark.parametrize("command,argument", [("sin", "h"), ("tan", "h"), ("log", "a"), ("max", "x")])
@pytest.mark.parametrize("layout", [" ", r"\,", r"\quad "])
def test_printed_formula_adoption_preserves_tex_control_word_boundaries(command, argument, layout):
    from backend.recognition.formula_panel import confirmed_formula_list
    divided = "\\" + command + layout + argument
    merged = "\\" + command + argument
    whole = r"2.7 Compare: $a,b,x_i," + divided + ",c$"
    crop = r"2.7 Compare: $a,b,x_i^2," + merged + ",c$"
    fresh = r"$a,b,x_{i}^{2}," + "\\" + command + "   " + argument + ",c$"
    assert confirmed_formula_list(whole, crop, "2.7", fresh) is None
    assert confirmed_formula_list(whole, crop, "2.7", fresh.replace(command + "   " + argument, command + argument)) == crop


def test_script_braces_cannot_change_the_extent_of_a_control_word():
    from backend.recognition.formula_panel import confirmed_formula_list
    whole = r"2.7 Compare: $a,x_i,\sin h_{i},c,d$"
    crop = r"2.7 Compare: $a,x_i^2,\sinh_{i},c,d$"
    assert confirmed_formula_list(whole, crop, "2.7", r"$a,x_i^2,\sin h_i,c,d$") is None


@pytest.mark.parametrize("reading,adopt", [
    (r"$a,b,x_{i}^{2},\sin h,c$", False),
    (r"$a,\, b,\; x_{i}^{2},\sinh , c$", True),
    (r"$ a , b , x_i^2, \sin   h , c$", False),
    (r"$a,b,x_i^2,\text{not equal},c$", False),
    (r"$a,b,x_i^2,\operatorname{sin h},c$", False),
])
@pytest.mark.asyncio
async def test_three_independent_formula_reads_write_only_a_wholly_confirmed_candidate(reading, adopt):
    import io
    import pymupdf
    from PIL import Image
    from backend.agents.recognition_agent import RecognitionAgent
    from backend.recognition.runtime import RecognitionCapacity
    from backend.tests.test_recognition_agent import Engine, request

    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=640)
        for box in [(25, 20, 350, 260), (25, 290, 350, 330)]:
            buf = io.BytesIO()
            Image.new("RGB", (600, 80), color="#333333").save(buf, format="PNG")
            page.insert_image(box, stream=buf.getvalue(), keep_proportion=False)
        data = pdf.tobytes()

    prefix = "3.1 Preserve:  a  +  b\n4.7 Compare: "
    suffix = "\n4.8 Code:\nif x:\n    print('a  b')"
    before_term, alternate_term = r"\sin h", r"\sinh"
    if r"\text{" in reading:
        before_term, alternate_term = r"\text{not equal}", r"\text{notequal}"
    elif r"\operatorname{" in reading:
        before_term, alternate_term = r"\operatorname{sin h}", r"\operatorname{sinh}"
    original = "$a,b,x_i," + before_term + ",c$"
    alternative = "$a,b,x_i^2," + alternate_term + ",c$"
    class Reader(Engine):
        async def recognize(self, unit):
            self.reads.append(unit)
            return self.candidate(prefix + original + suffix if unit.region == NormalizedRegionV1()
                                  else "4.7 Compare: " + alternative)
        async def repair(self, unit):
            self.reads.append(unit)
            assert unit.region == self.reads[1].region != NormalizedRegionV1()
            return self.candidate(reading)

    reader = Reader()
    reader.caps = reader.caps.model_copy(update={"semantic_repair": True, "response_recheck": True})
    result = await RecognitionAgent(reader, capacity=RecognitionCapacity()).recognize(
        request(data, scope="pages", pages=[1], policy=RecognitionPolicyV1(version="printed-formula-panels-v4")), data,
        authorized_owner_id="owner", prompt_version="faithful-reader-v3")
    assert len(reader.reads) == 3
    document = result.model_dump(mode="json")["document"]
    assert document["final_markdown"].encode() == (prefix + (alternative if adopt else original) + suffix).encode()
    page, = document["pages"]
    assert page["formula_conflicts"] == ["4.7"]
    assert page["spans"][0]["patch"]["status"] == ("applied" if adopt else "still_unknown")


@pytest.mark.parametrize("first,second", [
    (r"\text{not equal}", r"\text{notequal}"),
    (r"\operatorname{sin h}", r"\operatorname{sinh}"),
    (r"\operatorname*{sin h}", r"\operatorname*{sinh}"),
    (r"\mbox{not  equal}", r"\mbox{not equal}"),
    (r"\text{a {b c}, d}", r"\text{a {bc}, d}"),
])
def test_text_mode_spacing_is_source_content_across_all_three_formula_reads(first, second):
    from backend.recognition.formula_panel import confirmed_formula_list
    whole = "3.6 Original.\n4.7 Match: $a,b,x_i," + first + ",d$\n4.8 Done."
    alternative = "$a,b,x_i^2," + second + ",d$"
    panel = "4.7 Match: " + alternative
    mixed = "$a,b,x_i^2," + first + ",d$"
    assert confirmed_formula_list(whole, panel, "4.7", mixed) is None
    fully_observed = r"$ a,\, b, x_{i}^{2}, " + second + ", d $"
    assert confirmed_formula_list(whole, panel, "4.7", fully_observed) == "3.6 Original.\n4.7 Match: " + alternative + "\n4.8 Done."
