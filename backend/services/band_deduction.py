"""Band-deduction scoring mode (方案B: whole-assignment deduction ledger).

Isolated optional mode selected by ``TaskGradingSetup.scoring_mode ==
"band_deduction"``. Default SmarTAI grading is untouched.

Rules:
  * Per 小问 deduction in {0, 0.2, 0.4, 0.6, 0.8}, decided by math facts and minimal
    repair scope (``repair_scope``); root-cause dedup; per-小问 cap 0.8.
  * Total deduction D = sum of 小问 deductions. Total score S = min(10, max(0, B - D)).
  * B is not preset: after the first batch finishes, P30 (30th percentile, linear
    interpolation) of its students' D gives B = 10 + P30. Later runs reuse B.
  * S is allocated back to per-question scores so sum(question scores) == S.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from typing import Any, Sequence

from sqlalchemy import select

from backend.db.session import session_scope
from backend.db.grading_repository import (
    add_teacher_review,
    list_results_for_run,
)
from backend.db.models import GradingRunRecord
from backend.db.workflow_repository import AssignmentWorkflowRecord
from backend.domain import education

GradingRunStatus = education.GradingRunStatus
GradeResultStatus = education.GradeResultStatus

logger = logging.getLogger(__name__)

SCOPE_DEDUCTION = {
    "linked_local_changes": 0.2,
    "bounded_section_rewrite": 0.4,
    "central_route_rebuild": 0.6,
    "complete_answer_required": 0.6,
}
PROTECTED_SCOPES = {"none", "isolated_substitution"}
BAND_GRID = (0.0, 0.2, 0.4, 0.6, 0.8)
UNIT_DEDUCTION_CAP = 0.8
AUTO_REVIEW_TAG = "[band_base_score]"

UNIT_SYSTEM_PROMPT = """你是数学分析课程的助教，负责批改学生作业的其中一道题（一个独立评分单元）。
只依据题目、参考答案与学生的作答内容判断数学事实与所需的最小修改范围，给出结构化的错因清单。不要给出总分或扣分数字。

【判定流程】
1. 先定位该生本题的作答（located）。完全未作答、只抄题干、空白，或内容与题目无关：located=false，findings 留空。注意：学生可能写错题号、写在别的题号下或跨页续写，请在本份转写文本里尽力寻找本题的真实作答，确实找不到才 located=false。
2. 在脑中先独立做出本题（或核对参考答案的关键结论与关键步骤），再逐项核对学生答案。
3. 把错误拆成互不重叠的独立错因，每条错因给出：
   - root_cause_group：若多条错因源于同一个根源错误（例如一处极限值算错导致后面连锁出错），给它们相同的简短标识；独立错误给不同标识。
   - observation：客观描述学生写了什么、错在哪里（用纯中文描述，数学符号用简单写法如 x^2、积分、极限，避免复杂反斜杠 LaTeX 宏）。
   - math_fact_wrong：该处是否确实违背数学事实。结论碰巧正确但过程有漏洞也算违背；跳步但结论正确且易补的不算硬错。
   - repair_scope：只针对“修好这一处错”本身所需的最小修改，不要把下游连锁修改算进来（下游影响另写在 downstream_effect）：
     * none：无需修改（正确步骤）。
     * isolated_substitution：局部替换一两个符号/数字/极限值即可，其余推导不变。
     * linked_local_changes：需要连带修改附近 2–4 处相互关联的局部推导。
     * bounded_section_rewrite：需要重写本题中一个有界的小段（约 3–8 行或一个小步骤块）。
     * central_route_rebuild：核心方法/路线选错，需要推倒重建主要证明路线。
     * complete_answer_required：基本未做、完全错误方法或无法修补。
   - downstream_effect：该错误对后文的影响（none / local / cascading）。
   - confidence：high / medium / low（拿不准是否真错时给 low 并在 observation 说明疑点，宁缺毋滥，不要把看不清的字迹当成错误）。
4. 判定口径：
   - 纯书写/笔误（字母潦草、记号笔误但含义清楚）若不影响数学理解，math_fact_wrong=false 且 repair_scope 为 none 或 isolated_substitution。
   - 真正影响数学结论或论证成立性的错误，math_fact_wrong=true，repair_scope 至少为 linked_local_changes。
   - 等价的正确方法、与参考答案不同的正确路线都算正确，不得因与参考答案不同而判错。
   - 转写文本中的数学符号可能有识别误差（例如 \\uppi 表示 π、\\e 表示 e、\\dfrac 是分数、根号/上下标偶有错位）。若某处“错误”很可能只是 OCR 把原本正确的符号识别错了，请结合上下文合理性判断：上下文自洽时优先相信学生写对；只有上下文明显矛盾或明确违背数学事实时才判错。
5. 输出纯 JSON（不要 markdown 代码块），格式：
{"located": true, "student_summary": "一句话概括学生本题的作答情况", "findings": [{"root_cause_group": "r1", "observation": "...", "math_fact_wrong": true, "repair_scope": "...", "downstream_effect": "none", "confidence": "high"}]}
若没有错误，findings 为 []。"""

UNIT_USER_TEMPLATE = """【题目编号】{label}
【题干】
{stem}

【参考答案要点】
{reference}

【学生整份作业转写（共 {pages} 页）】
{transcript}

请只评价【{label}】这一道题。若参考答案为空，请自己先严格解出本题再核对。只输出 JSON。"""


def _scope_base(scope: Any) -> float:
    return SCOPE_DEDUCTION.get(str(scope or ""), 0.2)


def _snap_band(value: float) -> float:
    snapped = min(BAND_GRID, key=lambda b: (abs(b - value), b))
    return float(snapped)


def compute_unit_deduction(unit_result: dict[str, Any]) -> tuple[float, list[dict[str, Any]]]:
    """Map one unit's grader JSON to (deduction in {0,.2,.4,.6,.8}, counted groups)."""
    if not unit_result.get("located", True):
        return UNIT_DEDUCTION_CAP, [{"key": "__missing__", "deduction": UNIT_DEDUCTION_CAP, "missing": True}]
    findings = unit_result.get("findings")
    if not isinstance(findings, list):
        findings = []
    groups: dict[str, dict[str, Any]] = {}
    for idx, f in enumerate(findings):
        if not isinstance(f, dict):
            continue
        if f.get("disposition") and f.get("disposition") != "counted":
            continue
        scope = str(f.get("repair_scope") or "none")
        downstream = str(f.get("downstream_effect") or "none")
        math_wrong = f.get("math_fact_wrong")
        if math_wrong is None:
            math_wrong = scope not in PROTECTED_SCOPES
        if (not math_wrong) or (scope in PROTECTED_SCOPES and downstream == "none"):
            continue
        key = str(f.get("root_cause_group") or "").strip() or str(f.get("observation") or f"g{idx}")[:12]
        amount = max(_scope_base(scope), 0.2)
        if key not in groups or amount > groups[key]["deduction"]:
            groups[key] = {
                "key": key,
                "deduction": amount,
                "repair_scope": scope,
                "observation": str(f.get("observation") or "")[:200],
            }
    raw_sum = sum(g["deduction"] for g in groups.values())
    total = min(UNIT_DEDUCTION_CAP, _snap_band(raw_sum))
    return round(total, 2), sorted(groups.values(), key=lambda g: g["key"])


def percentile_linear(sorted_values: Sequence[float], p: float) -> float:
    """Linear-interpolated percentile (numpy default method), p in [0, 100]."""
    vals = sorted(float(v) for v in sorted_values)
    if not vals:
        raise ValueError("empty sequence")
    pos = (len(vals) - 1) * (p / 100.0)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return vals[lo] * (1 - frac) + vals[hi] * frac


def compute_base_score(first_batch_deductions: Sequence[float], percentile: float = 30.0) -> float:
    return round(10.0 + percentile_linear(first_batch_deductions, percentile), 2)


def total_score_from_deduction(deduction_sum: float, base_score: float) -> float:
    return round(min(10.0, max(0.0, base_score - deduction_sum)), 4)


def allocate_total_score(
    target_total: float,
    max_scores: Sequence[float],
    fixed: dict[int, float] | None = None,
) -> list[float]:
    """Allocate target_total over slots summing to target_total.

    ``fixed`` maps slot index -> fixed score (reused or teacher-adjusted items).
    Free slots are water-filled proportionally to max_score (capped by max_score),
    rounded to 2 decimals, with exact residual reconciled onto slots with headroom.
    """
    n = len(max_scores)
    fixed = {i: float(v) for i, v in (fixed or {}).items() if 0 <= i < n}
    result = [0.0] * n
    for i, v in fixed.items():
        result[i] = min(float(max_scores[i]), max(0.0, round(v, 2)))
    free_idx = [i for i in range(n) if i not in fixed]
    target_cents = int(round(target_total * 100))
    fixed_cents = sum(int(round(result[i] * 100)) for i in fixed)
    budget_cents = max(0, target_cents - fixed_cents)

    caps_cents = {i: max(0, int(math.floor(float(max_scores[i]) * 100 + 1e-6))) for i in free_idx}
    active = [i for i in free_idx if caps_cents[i] > 0]
    alloc_cents = {i: 0 for i in free_idx}
    remaining = budget_cents
    while active and remaining > 0:
        cap_sum = sum(caps_cents[i] for i in active)
        if remaining >= cap_sum:
            for i in active:
                alloc_cents[i] = caps_cents[i]
            break
        ideal = {i: remaining * caps_cents[i] / cap_sum for i in active}
        base = {i: int(math.floor(ideal[i])) for i in active}
        leftover = remaining - sum(base.values())
        order = sorted(active, key=lambda i: ideal[i] - base[i], reverse=True)
        for k in range(leftover):
            base[order[k]] += 1
        over = [i for i in active if base[i] > caps_cents[i]]
        if not over:
            alloc_cents.update(base)
            break
        for i in over:
            alloc_cents[i] = caps_cents[i]
            remaining -= caps_cents[i]
        active = [i for i in active if i not in over]

    for i in free_idx:
        result[i] = round(alloc_cents[i] / 100.0, 2)
    return result


def extract_json_object(text: str) -> dict[str, Any]:
    """Robustly parse the first balanced JSON object from model output."""
    if not text:
        raise ValueError("empty model output")
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", cleaned):
        try:
            obj, _ = decoder.raw_decode(cleaned[m.start():])
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    raise ValueError(f"no valid JSON object in model output (len={len(text)})")


def question_unit_label(q: Any) -> str:
    number = str(getattr(q, "number", "") or "")
    q_id = str(getattr(q, "q_id", "") or "")
    return number or q_id


def build_transcript(revision: Any) -> tuple[str, int]:
    answers = list(getattr(revision, "answers", None) or [])
    parts = []
    for a in answers:
        head = f"题号 {a.q_id}" + (f"（{a.number}）" if getattr(a, "number", None) and a.number != a.q_id else "")
        parts.append(f"—— {head} ——\n{a.content}")
    pages = len(answers) if answers else 0
    return "\n\n".join(parts), pages


async def grade_single_unit(
    provider: Any,
    *,
    unit_label: str,
    stem: str,
    reference: str,
    transcript: str,
    pages: int,
    max_attempts: int = 3,
    max_output_tokens: int = 12000,
) -> dict[str, Any]:
    from langchain_core.messages import HumanMessage, SystemMessage

    user = UNIT_USER_TEMPLATE.format(
        label=unit_label,
        stem=stem,
        reference=reference or "（未提供参考答案，请自行推导）",
        transcript=transcript,
        pages=pages,
    )
    messages = [SystemMessage(content=UNIT_SYSTEM_PROMPT), HumanMessage(content=user)]
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            response = await provider.ainvoke(messages, max_output_tokens=max_output_tokens)
            text = response if isinstance(response, str) else str(getattr(response, "content", "") or "")
            data = extract_json_object(text)
            data.setdefault("located", True)
            data.setdefault("findings", [])
            data["_attempt"] = attempt
            return data
        except Exception as exc:  # noqa: BLE001 - retried below
            last_err = exc
            logger.warning("band_deduction unit %s attempt %d failed: %s", unit_label, attempt, exc)
            await asyncio.sleep(min(2 * attempt, 8))
    raise RuntimeError(f"unit {unit_label} grading failed after {max_attempts} attempts: {last_err}")


def _natural_key(s: str) -> list[Any]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]


def _read_workflow_state(workflow: AssignmentWorkflowRecord | None) -> dict[str, Any]:
    import copy

    state = copy.deepcopy(getattr(workflow, "band_deduction_state", None) or {}) if workflow else {}
    state.setdefault("base_score", None)
    state.setdefault("auto_p30_base_score", None)
    state.setdefault("base_score_source", None)
    state.setdefault("history", [])
    state.setdefault("runs", {})
    return state


def _write_workflow_state(workflow: AssignmentWorkflowRecord, state: dict[str, Any]) -> None:
    from sqlalchemy.orm.attributes import flag_modified

    workflow.band_deduction_state = state
    flag_modified(workflow, "band_deduction_state")


def compute_base_score_for_run(
    *,
    assignment_id: str,
    run_id: str,
    candidate_deductions: dict[str, float],
) -> tuple[float, dict[str, float]]:
    """Return (B, per-student effective B) under workflow row lock.

    The first completed batch to reach this sets B from P30 of its students' D;
    later runs reuse the stored B. ``candidate_deductions`` maps student_id -> D
    for students whose units all completed.
    """
    with session_scope() as session:
        wf = session.scalar(
            select(AssignmentWorkflowRecord)
            .where(AssignmentWorkflowRecord.assignment_id == assignment_id)
            .with_for_update()
        )
        if wf is None:
            raise ValueError(f"assignment workflow not found: {assignment_id}")
        state = _read_workflow_state(wf)
        run_entry = dict(state["runs"].get(run_id) or {})
        run_entry["candidate_deductions"] = dict(candidate_deductions)
        state["runs"][run_id] = run_entry
        if state["base_score"] is None:
            if not candidate_deductions:
                raise RuntimeError("no fully graded students to compute P30 base score")
            state["auto_p30_base_score"] = compute_base_score(list(candidate_deductions.values()))
            state["base_score"] = state["auto_p30_base_score"]
            state["base_score_source"] = "auto_p30_first_batch"
            state["p30_meta"] = {
                "first_batch_run_id": run_id,
                "student_count": len(candidate_deductions),
                "percentile": 30.0,
                "sorted_deductions": sorted(candidate_deductions.values()),
            }
            state["history"].append({
                "at": time.time(), "action": "auto_init_base_score",
                "base_score": state["base_score"], "run_id": run_id,
            })
        base_score = float(state["base_score"])
        frozen_b = dict(run_entry.get("student_base_scores") or {})
        per_student_b = {sid: float(frozen_b.get(sid, base_score)) for sid in candidate_deductions}
        run_entry["student_base_scores"] = {**(run_entry.get("student_base_scores") or {}), **per_student_b}
        run_entry["student_deductions"] = {
            **(run_entry.get("student_deductions") or {}), **candidate_deductions
        }
        state["runs"][run_id] = run_entry
        _write_workflow_state(wf, state)
    return base_score, per_student_b


def save_run_allocation(
    *,
    assignment_id: str,
    run_id: str,
    unit_deductions: dict[str, dict[str, float]],
    scores_by_student: dict[str, dict[str, float]],
    unit_deduction_details: dict[str, dict[str, Any]] | None = None,
) -> None:
    with session_scope() as session:
        wf = session.scalar(
            select(AssignmentWorkflowRecord)
            .where(AssignmentWorkflowRecord.assignment_id == assignment_id)
            .with_for_update()
        )
        if wf is None:
            return
        state = _read_workflow_state(wf)
        entry = dict(state["runs"].get(run_id) or {})
        entry["unit_deductions"] = {**(entry.get("unit_deductions") or {}), **unit_deductions}
        entry["applied_scores"] = scores_by_student
        entry["total_scores"] = {s: round(sum(m.values()), 4) for s, m in scores_by_student.items()}
        if unit_deduction_details is not None:
            entry["unit_details"] = unit_deduction_details
        state["runs"][run_id] = entry
        _write_workflow_state(wf, state)


async def run_band_deduction_grading(
    *,
    run_id: str,
    assignment_id: str,
    teacher_id: str,
    questions: list[Any],
    frozen_revisions: list[tuple[Any, str]],
    registry: Any,
    reporter: Any = None,
    grading_setup: Any = None,
    reused_pairs: set[tuple[str, str]] | None = None,
) -> list[Any]:
    """Adapter-compatible band-deduction runner returning AdapterOutcome list."""
    from backend.services.grading_adapter import AdapterOutcome

    provider_id = getattr(grading_setup, "primary_provider_id", None)
    provider = registry.get(provider_id)
    concurrency = int(os.environ.get("SMARTAI_BAND_CONCURRENCY", "8"))
    max_output_tokens = int(os.environ.get("SMARTAI_BAND_MAX_OUTPUT_TOKENS", "12000"))
    sem = asyncio.Semaphore(max(1, concurrency))
    reused_pairs = reused_pairs or set()
    ordered_questions = sorted(questions, key=lambda q: (getattr(q, "order_index", 0), _natural_key(q.q_id)))

    existing = { (r.student_id, r.q_id): r for r in list_results_for_run(run_id) }

    async def one_unit(student_id: str, revision: Any, transcript: str, pages: int, q: Any):
        async with sem:
            data = await grade_single_unit(
                provider,
                unit_label=question_unit_label(q),
                stem=str(getattr(q, "stem", "") or ""),
                reference=str(getattr(q, "reference_answer", None) or getattr(q, "criterion", "") or ""),
                transcript=transcript,
                pages=pages,
                max_output_tokens=max_output_tokens,
            )
        if reporter is not None:
            try:
                await reporter.increment_completed()
            except Exception:
                logger.debug("reporter increment failed", exc_info=True)
        return student_id, q.q_id, data

    tasks = []
    transcripts: dict[str, tuple[str, int]] = {}
    for revision, student_id in frozen_revisions:
        transcripts[student_id] = build_transcript(revision)
        transcript, pages = transcripts[student_id]
        for q in ordered_questions:
            if (revision.id, q.q_id) in reused_pairs:
                continue
            tasks.append(asyncio.create_task(one_unit(student_id, revision, transcript, pages, q)))

    unit_results: dict[str, dict[str, dict[str, Any]]] = {sid: {} for _, sid in frozen_revisions}
    unit_errors: dict[tuple[str, str], str] = {}
    for fut in asyncio.as_completed(tasks):
        try:
            sid, qid, data = await fut
            unit_results[sid][qid] = data
        except Exception as exc:  # noqa: BLE001
            logger.error("band_deduction unit task failed: %s", exc)

    unit_deductions: dict[str, dict[str, float]] = {}
    unit_details: dict[str, dict[str, Any]] = {}
    failed_students: set[str] = set()
    candidate_ded: dict[str, float] = {}
    for revision, student_id in frozen_revisions:
        ded_map: dict[str, float] = {}
        det_map: dict[str, Any] = {}
        complete = True
        for q in ordered_questions:
            if (revision.id, q.q_id) in reused_pairs:
                continue
            data = unit_results[student_id].get(q.q_id)
            if data is None:
                complete = False
                unit_errors[(student_id, q.q_id)] = "unit_grading_failed"
                continue
            d, groups = compute_unit_deduction(data)
            ded_map[q.q_id] = d
            det_map[q.q_id] = {
                "deduction": d,
                "located": bool(data.get("located", True)),
                "summary": str(data.get("student_summary") or "")[:300],
                "groups": groups,
            }
        unit_deductions[student_id] = ded_map
        unit_details[student_id] = det_map
        if complete:
            candidate_ded[student_id] = round(sum(ded_map.values()), 4)
        else:
            failed_students.add(student_id)

    base_score, per_student_b = compute_base_score_for_run(
        assignment_id=assignment_id,
        run_id=run_id,
        candidate_deductions=candidate_ded,
    )

    max_by_qid = {q.q_id: float(q.max_score) for q in ordered_questions}
    qids_sorted = [q.q_id for q in ordered_questions]
    max_list = [max_by_qid[qid] for qid in qids_sorted]

    outcomes: list[Any] = []
    all_scores: dict[str, dict[str, float]] = {}
    for revision, student_id in frozen_revisions:
        fixed: dict[int, float] = {}
        for idx, qid in enumerate(qids_sorted):
            if (revision.id, qid) in reused_pairs:
                prior = existing.get((student_id, qid))
                if prior is not None and prior.ai_score is not None:
                    fixed[idx] = float(prior.ai_score)
        d_sum = sum(unit_deductions[student_id].values())
        b_s = float(per_student_b.get(student_id, base_score))
        target = total_score_from_deduction(d_sum, b_s)
        alloc = allocate_total_score(target, max_list, fixed=fixed)
        results = []
        for idx, q in enumerate(ordered_questions):
            if (revision.id, q.q_id) in reused_pairs:
                continue
            data = unit_results[student_id].get(q.q_id)
            score = float(alloc[idx])
            if data is None:
                results.append(_make_result_dto(
                    run_id=run_id, revision=revision, q=q, student_id=student_id,
                    score=None, status=GradeResultStatus.FAILED.value,
                    comment="本题批改调用失败，请重试或人工评分。",
                    steps=[], requires_review=True, review_reasons=["llm_failed"],
                ))
                continue
            d_u, _groups = compute_unit_deduction(data)
            detail = unit_details[student_id][q.q_id]
            comment = f"【扣分 {d_u:.1f} / 上限 0.8】{detail['summary'] or '已完成批改'}"
            if not detail["located"]:
                comment = "【未找到本题作答，按缺失扣 0.8】" + detail["summary"]
            steps = [{"part_id": q.q_id, "band_deduction": d_u, "located": detail["located"], "groups": detail["groups"]}]
            results.append(_make_result_dto(
                run_id=run_id, revision=revision, q=q, student_id=student_id,
                score=score, status=GradeResultStatus.GRADED.value,
                comment=comment, steps=steps, requires_review=False, review_reasons=[],
            ))
        outcomes.append(AdapterOutcome(student_id=student_id, results=results))
        all_scores[student_id] = {q.q_id: float(alloc[i]) for i, q in enumerate(ordered_questions) if (revision.id, q.q_id) not in reused_pairs}

    save_run_allocation(
        assignment_id=assignment_id,
        run_id=run_id,
        unit_deductions=unit_deductions,
        scores_by_student=all_scores,
        unit_deduction_details=unit_details,
    )
    return outcomes


def _make_result_dto(*, run_id, revision, q, student_id, score, status, comment, steps, requires_review, review_reasons):
    from backend.domain import education

    return education.GradeResultDTO(
        id="",
        grading_run_id=run_id,
        submission_revision_id=revision.id,
        question_id=q.id,
        student_id=student_id,
        q_id=q.q_id,
        ai_score=score,
        ai_max_score=float(q.max_score),
        ai_comment=comment,
        ai_steps=steps,
        ai_confidence=0.9 if not requires_review else 0.0,
        ai_expert_results=[],
        ai_synthesis_method="band_deduction",
        requires_review=requires_review,
        review_reasons=list(review_reasons),
        initial_requires_review=False,
        initial_review_reasons=[],
        result_status=status,
        created_at=time.time(),
        updated_at=time.time(),
    )


def _teacher_adjusted_pairs(results: Sequence[Any]) -> set[tuple[str, str]]:
    out = set()
    for r in results:
        review = getattr(r, "teacher_review", None)
        if review and not str(review.get("new_comment") or "").startswith(AUTO_REVIEW_TAG):
            out.add((r.student_id, r.q_id))
    return out


def _apply_auto_reviews(
    *,
    run_id: str,
    teacher_id: str,
    scores_by_student: dict[str, dict[str, float]],
    unit_deductions_by_student: dict[str, dict[str, float]],
    base_score: float,
    manual_pairs: set[tuple[str, str]],
) -> dict[str, int]:
    results = list_results_for_run(run_id)
    by_pair = {(r.student_id, r.q_id): r for r in results}
    updated = 0
    skipped_manual = 0
    for sid, qmap in scores_by_student.items():
        for qid, score in qmap.items():
            if (sid, qid) in manual_pairs:
                skipped_manual += 1
                continue
            res = by_pair.get((sid, qid))
            if res is None or res.ai_score is None:
                continue
            d_unit = unit_deductions_by_student.get(sid, {}).get(qid, 0.0)
            comment = f"{AUTO_REVIEW_TAG} 扣分 {d_unit:.1f}，起扣分 B={base_score:.2f}，本题得分 {score:.1f}"
            if res.teacher_review and abs(float(res.effective_score or 0) - float(score)) < 1e-6:
                continue
            add_teacher_review(
                res.id,
                teacher_id=teacher_id,
                new_score=round(float(score), 2),
                new_comment=comment,
                confirm=True,
            )
            updated += 1
    return {"updated": updated, "skipped_manual": skipped_manual}


def adjust_base_score(
    *,
    assignment_id: str,
    new_base_score: float,
    actor_id: str,
) -> dict[str, Any]:
    """助教/教师调整起扣分 B：重算未发布批次成绩，不覆盖人工复核分数。"""
    if not (math.isfinite(new_base_score) and new_base_score > 0):
        raise ValueError("base_score must be a positive finite number")
    new_base_score = round(float(new_base_score), 4)
    with session_scope() as session:
        wf = session.scalar(
            select(AssignmentWorkflowRecord)
            .where(AssignmentWorkflowRecord.assignment_id == assignment_id)
            .with_for_update()
        )
        if wf is None:
            raise ValueError(f"assignment workflow not found: {assignment_id}")
        state = _read_workflow_state(wf)
        old_b = state.get("base_score")
        state["base_score"] = new_base_score
        state["base_score_source"] = "manual_adjusted"
        state["history"] = state["history"] + [{
            "at": time.time(), "action": "adjust_base_score",
            "old_base_score": old_b, "new_base_score": new_base_score, "actor_id": actor_id,
        }]
        _write_workflow_state(wf, state)
        run_ids = sorted(state["runs"].keys())
        stored_ud = {rid: (state["runs"][rid].get("unit_deductions") or {}) for rid in run_ids}

    run_summaries = []
    for run_id in run_ids:
        with session_scope() as session:
            run = session.get(GradingRunRecord, run_id)
            if run is None or run.released_at is not None:
                continue
            if run.status not in (GradingRunStatus.COMPLETED.value, GradingRunStatus.PARTIAL_FAILED.value):
                continue
            teacher_id = run.teacher_id
        results = list_results_for_run(run_id)
        max_by_q: dict[str, float] = {}
        for r in results:
            max_by_q[r.q_id] = float(r.ai_max_score)
        manual_pairs = _teacher_adjusted_pairs(results)
        ud_map = stored_ud.get(run_id) or {}
        q_ids = sorted(max_by_q.keys(), key=_natural_key)
        max_list = [max_by_q[q] for q in q_ids]
        scores_by_student: dict[str, dict[str, float]] = {}
        for sid in sorted({r.student_id for r in results}):
            ud = ud_map.get(sid) or {}
            d_sum = sum(float(v) for v in ud.values()) if ud else _ded_sum_from_results(results, sid)
            target = total_score_from_deduction(d_sum, new_base_score)
            fixed = {
                idx: float(r.ai_score)
                for idx, qid in enumerate(q_ids)
                for r in results
                if r.student_id == sid and r.q_id == qid and (sid, qid) in manual_pairs and r.ai_score is not None
            }
            fixed = {idx: float(next(r.effective_score for r in results if r.student_id == sid and r.q_id == q_ids[idx])) for idx in fixed}
            alloc = allocate_total_score(target, max_list, fixed=fixed)
            scores_by_student[sid] = {qid: alloc[i] for i, qid in enumerate(q_ids)}
        stats = _apply_auto_reviews(
            run_id=run_id,
            teacher_id=teacher_id,
            scores_by_student=scores_by_student,
            unit_deductions_by_student=ud_map,
            base_score=new_base_score,
            manual_pairs=manual_pairs,
        )
        with session_scope() as session:
            wf = session.scalar(select(AssignmentWorkflowRecord).where(AssignmentWorkflowRecord.assignment_id == assignment_id))
            if wf is not None:
                st = _read_workflow_state(wf)
                if run_id in st["runs"]:
                    st["runs"][run_id]["applied_scores"] = scores_by_student
                    st["runs"][run_id]["total_scores"] = {
                        s: round(sum(m.values()), 4) for s, m in scores_by_student.items()
                    }
                    st["runs"][run_id]["student_base_scores"] = {s: new_base_score for s in scores_by_student}
                _write_workflow_state(wf, st)
        run_summaries.append({"run_id": run_id, **stats})
    return {"base_score": new_base_score, "previous_base_score": old_b, "runs": run_summaries}


def _ded_sum_from_results(results: Sequence[Any], student_id: str) -> float:
    total = 0.0
    for r in results:
        if r.student_id == student_id and r.ai_steps:
            for step in r.ai_steps:
                if isinstance(step, dict) and "band_deduction" in step:
                    total += float(step["band_deduction"])
    return round(total, 4)


def get_band_state(assignment_id: str) -> dict[str, Any]:
    with session_scope() as session:
        wf = session.scalar(select(AssignmentWorkflowRecord).where(AssignmentWorkflowRecord.assignment_id == assignment_id))
        state = _read_workflow_state(wf)
    compact_runs = {}
    for rid, entry in state.get("runs", {}).items():
        compact_runs[rid] = {
            "student_deductions": entry.get("student_deductions") or {},
            "total_scores": entry.get("total_scores") or {},
            "student_base_scores": entry.get("student_base_scores") or {},
        }
    return {
        "base_score": state.get("base_score"),
        "auto_p30_base_score": state.get("auto_p30_base_score"),
        "base_score_source": state.get("base_score_source"),
        "p30_meta": state.get("p30_meta"),
        "history": state.get("history", [])[-20:],
        "runs": compact_runs,
    }


def assistant_user_ids() -> set[str]:
    raw = os.environ.get("SMARTAI_BAND_ASSISTANT_USER_IDS", "")
    return {x.strip() for x in raw.split(",") if x.strip()}


def can_manage_base_score(*, user_id: str, user_role: str, assignment_owner_id: str, assignment_teacher_id: str | None = None) -> bool:
    if user_role == "admin" or user_id in {assignment_owner_id, assignment_teacher_id}:
        return True
    return user_id in assistant_user_ids()
