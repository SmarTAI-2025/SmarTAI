"""Owner-only case details reconstructed from the run's immutable execution and prepared suite."""
from collections import Counter
import re

from backend.models import TestCase
from backend.services import programming_runs as runs
from backend.db import grading_repository

VERDICTS = {
    "success": "AC", "wrong_answer": "WA", "syntax_error": "CE", "compile_error": "CE",
    "link_error": "CE", "runtime_error": "RE", "timeout": "TLE", "memory_limit": "MLE",
    "output_limit": "OLE", "pid_limit": "PLE", "target_function_missing": "RE", "signature_mismatch": "RE",
}


_VERDICT_TEXT = {
    "AC": ("通过", "passed"),
    "WA": ("答案错误", "returned incorrect answers"),
    "CE": ("未通过编译或语法检查", "failed compilation or syntax checks"),
    "RE": ("出现运行错误", "failed at runtime"),
    "TLE": ("超出时间限制", "exceeded the time limit"),
    "MLE": ("超出内存限制", "exceeded the memory limit"),
    "OLE": ("超出输出限制", "exceeded the output limit"),
    "PLE": ("超出进程数限制", "exceeded the process limit"),
}


def verdict_summaries(verdicts):
    counts = Counter(verdicts)
    total = counts.total()
    if not total:
        return {"zh": "没有已执行的测试样例。", "en": "No test cases were run."}
    zh, en = [], []
    for code, (chinese, english) in _VERDICT_TEXT.items():
        count = counts[code]
        if not count:
            continue
        if code == "WA" and count == 1:
            english = "returned an incorrect answer"
        if count == total:
            subject = "The test case" if total == 1 else f"All {total} test cases"
            zh_subject = "该测试样例" if total == 1 else f"{total} 个测试样例均"
            return {"zh": f"{zh_subject}{chinese}。", "en": f"{subject} {english}."}
        zh.append(f"{count} 个{chinese}")
        en.append(f"{count} {english}")
    english_list = " and ".join(en) if len(en) == 2 else ", ".join(en[:-1]) + ", and " + en[-1]
    return {"zh": f"{total} 个测试样例中，" + "，".join(zh) + "。",
            "en": f"Of {total} test cases, {english_list}."}


def _record(records, key, kind, owner, assignment):
    row = records.get(key)
    if (row and row.get("key") == key and row.get("kind") == kind and row.get("owner") == owner
            and row.get("assignment") == assignment and row.get("digest") == runs.digest(row.get("value"))):
        return row["value"]
    return None


def _case_rows(records, record, owner, assignment, frozen_question=None):
    execution = _record(records, record["key"], runs.COMPLETED, owner, assignment)
    if not execution:
        return None
    identity = execution["identity"]
    observations = execution["rows"]
    plan_key = identity["plan"]
    plan = _record(records, plan_key, runs.PREPARED, owner, assignment)
    if (not plan or plan["q_id"] != identity["q_id"] or runs.digest(identity) != record["key"]
            or identity["assignment"] != assignment or plan["suite_hash"] != runs.digest(plan["cases"])
            or execution["evidence_id"] != runs.digest([record["origin_run"], identity, observations])):
        return None
    frozen = plan["cases"]
    case_ids = [runs.digest([plan_key, i, case]) for i, case in enumerate(frozen)]
    if (not 1 <= len(frozen) <= 50 or len(observations) != len(frozen) or case_ids != execution["case_ids"]
            or execution["summary"]["total_count"] != len(frozen)
            or execution["summary"]["passed_count"] != sum(row.get("passed") is True for row in observations)):
        return None
    # Interfaces can vary per student. Use only the matching, recorded execution inputs.
    cases = execution.get("bound_cases", frozen)
    if len(cases) != len(frozen) or runs.digest(cases) != identity["cases_sha256"]:
        return None
    audit_key = runs.digest(["input_domain_audit_v1", plan_key])
    audit = _record(records, audit_key, runs.AUXILIARY, owner, assignment)
    if audit_key in records and not audit:
        return None
    # The shared validator checks length, bounds and uniqueness. Source numbers
    # need not increase in execution order after teacher-preferred deduplication.
    positions = runs.prepared_case_positions(plan, audit["summary"] if audit else None, frozen_question=frozen_question)
    result = []
    for i, (raw_case, row) in enumerate(zip(cases, observations, strict=True)):
        case = TestCase.model_validate(raw_case, strict=True)
        if (row.get("case_index") not in (None, i) or row.get("case_id") not in (None, "", f"case-{i+1}")
                or row.get("executed") is not True or type(row.get("passed")) is not bool):
            return None
        raw_reason = row.get("exit_reason", "")
        # Historical reports can lack a process code, or carry success before the output comparison.
        reason = (raw_reason or "success") if row["passed"] else raw_reason
        if not row["passed"] and reason in ("", "success") and not row.get("error"):
            reason = "wrong_answer"
        verdict = VERDICTS.get(reason)
        if not verdict or (verdict == "AC") != row["passed"]:
            return None
        function = case.io_mode == "function" or bool(case.function_name)
        stdout = row.get("stdout")
        if not function and stdout is None:
            stdout = row.get("actual_output")
        # A program may write a prefix before an exception, timeout or output cap.
        # Compile/link failures have no program output, while a successful empty write is observable.
        actual = row.get("return_value") if function else (None if verdict == "CE" and not stdout else stdout)
        result.append({
            "case_id": case_ids[i], "case_number": positions[i], "title": case.title or case.description,
            "visibility": case.visibility, "source": case.source, "io_mode": "function" if function else "stdin",
            "input": case.input, "expected": case.expected_return if function else case.expected_output,
            "actual": actual, "stdout_truncated": row.get("stdout_truncated") is True,
            "passed": row["passed"], "exit_reason": raw_reason, "verdict": verdict,
            **({"stdout": stdout, "function_name": case.function_name, "function_args": case.function_args or [],
                "function_kwargs": case.function_kwargs or {}} if function else {}),
        })
    return {"evidence_id": execution["evidence_id"], "total_count": len(result), "cases": result}


def _executed_evidence(experts):
    return [evidence for expert in experts or [] if isinstance(expert, dict)
            and isinstance(evidence := expert.get("programming_evidence"), dict)
            and evidence.get("execution_status") == "executed" and evidence.get("evidence_id")]


def programming_judge(run_id, result, owner, assignment, *, include_hidden):
    ids = {e["evidence_id"] for e in _executed_evidence(result.ai_expert_results)}
    if len(ids) != 1:
        return None
    evidence_id, = ids
    refs = grading_repository.programming_receipt_refs(run_id)

    def receipt(kind, *, key=None, evidence_id=None):
        if key:
            ref = refs.get(key, {})
            candidates = [ref] if ref.get("kind") == kind else []
        else:
            candidates = (ref for ref in refs.values() if ref.get("kind") == kind)
        sources = {run_id, *(ref["origin_run"] for ref in candidates)}
        rows = grading_repository.programming_receipt(sources, kind, assignment_id=assignment,
            owner_id=owner, key=key, evidence_id=evidence_id)
        for source, row in sorted(rows, key=lambda pair: pair[0] != run_id):
            if row.get("origin_run") != source or row.get("version") != runs.VERSION:
                continue
            ref = refs.get(row.get("key"))
            expected = {"origin_run": source, "kind": kind, "digest": row.get("digest")}
            if kind == runs.PREPARED and ref and "q_id" in ref:
                expected["q_id"] = result.q_id
            if source == run_id or ref == expected:
                return row
        return None

    try:
        execution = receipt(runs.COMPLETED, evidence_id=evidence_id)
        # A fresh retry inherits successful grades but deliberately excludes
        # prior executions from the worker's reusable checkpoints. Follow the
        # exact evidence ID for display only, using its original plan and audit.
        visited = {run_id}
        while not execution:
            run_id = grading_repository.programming_retry_parent(run_id, assignment, owner)
            if not run_id or run_id in visited:
                return None
            visited.add(run_id)
            refs = grading_repository.programming_receipt_refs(run_id)
            execution = receipt(runs.COMPLETED, evidence_id=evidence_id)
        value = execution["value"]
        identity = value["identity"]
        if (value["evidence_id"] != evidence_id or identity["student"] != result.student_id
                or identity["revision"] != result.submission_revision_id or identity["q_id"] != result.q_id):
            return None
        plan_key = identity["plan"]
        plan = receipt(runs.PREPARED, key=plan_key)
        if not plan:
            return None
        records = {execution["key"]: execution, plan_key: plan}
        audit_key = runs.digest(["input_domain_audit_v1", plan_key])
        audit = receipt(runs.AUXILIARY, key=audit_key)
        if audit or audit_key in refs:
            records[audit_key] = audit
        question = (grading_repository.frozen_programming_question(run_id, result.q_id)
                    if "source_positions" not in plan["value"] else None)
        judge = _case_rows(records, execution, owner, assignment, question)
        if judge and not include_hidden:
            judge["cases"] = [case for case in judge["cases"] if case["visibility"] == "example"]
        return judge if judge and judge["cases"] else None
    except (KeyError, TypeError, ValueError):
        return None


def _public_counts(evidence):
    """Counters saved with the expert vote are sufficient to describe the suite in both languages."""
    try:
        groups = [evidence["teacher_tests"], evidence["generated_tests"]]
        if any(type(g[k]) is not int for g in groups for k in ("total", "passed")):
            return None
        if any(not 0 <= g["passed"] <= g["total"] for g in groups):
            return None
        total = sum(g["total"] for g in groups)
        counts = Counter(AC=sum(g["passed"] for g in groups))
        for reason, count in evidence["failure_counts"].items():
            verdict = VERDICTS.get(reason)
            if not verdict or verdict == "AC" or type(count) is not int or count < 0:
                return None
            counts[verdict] += count
        return counts if 1 <= total <= 50 and counts.total() == total else None
    except (KeyError, TypeError, AttributeError):
        return None


def _compact_step(step, counts, summaries, language):
    awards = step.get("awards") or []
    if (len(awards) != counts.total() or not all(isinstance(award, dict) for award in awards)
            or not all(re.fullmatch(r"case-[1-9]\d*", award.get("item_id") or "")
                       and type(award.get("is_correct")) is bool for award in awards)
            or len({award["item_id"] for award in awards}) != len(awards)
            or sum(award["is_correct"] for award in awards) != counts["AC"]):
        return step
    desc = step.get("desc") or ""
    # Edit only text generated by settle_test_award. Teacher or AI prose is independent.
    prefix = re.fullmatch(r"(Tests passed \d+/\d+; awarded [\d.]+/[\d.]+ points\.)(?: Failed cases: .+\.)?", desc)
    if not prefix:
        prefix = re.fullmatch(r"(测试通过 \d+/\d+，本项得 [\d.]+/[\d.]+ 分。)(?: 失败样例：.+)?", desc)
    prior_codes = re.fullmatch(r"[A-Z]{2,3} \d+/\d+(?: · [A-Z]{2,3} \d+/\d+)*", desc)
    if not prefix and not prior_codes and desc not in summaries.values():
        return step
    return {**step, "desc": summaries[language], "programming_test_suite": True, "programming_test_summary": summaries}


def programming_overview(correction, *, language="en"):
    """Use only the saved public vote. Detailed receipts are loaded after expansion."""
    evidence = _executed_evidence(correction.get("expert_results"))
    if len({e["evidence_id"] for e in evidence}) != 1 or not correction.get("result_id"):
        return correction
    result = {**correction, "programming_judge_available": True}
    counts = _public_counts(evidence[0])
    if not counts or any(_public_counts(e) != counts for e in evidence[1:]):
        return result
    summaries = verdict_summaries(counts)
    language = "zh" if language == "zh" else "en"

    def compact(row):
        before = row.get("steps") or []
        after = [_compact_step(step, counts, summaries, language) for step in before]
        comment = row.get("comment") or ""
        for previous, current in zip(before, after):
            if current is not previous:
                comment = comment.replace(previous["desc"], current["desc"])
        return {**row, "steps": after, "comment": comment}

    result = compact(result)
    experts = []
    for expert in result.get("expert_results") or []:
        if not isinstance(expert, dict) or expert.get("programming_evidence") not in evidence:
            experts.append(expert)
            continue
        expert = compact(expert)
        saved = expert["programming_evidence"]
        original = saved.get("safe_summary") or ""
        first, newline, rest = original.partition("\n")
        chunks = first.split(" · ")
        kept = [chunk for chunk in chunks if not chunk.startswith(("Failed cases: case ", "失败示例：样例 "))]
        if len(kept) < len(chunks):
            shorter = " · ".join(kept) + newline + rest
            result["comment"] = result["comment"].replace(original, shorter)
            expert["comment"] = expert["comment"].replace(original, shorter)
            expert["programming_evidence"] = {**saved, "safe_summary": shorter}
        experts.append(expert)
    return {**result, "expert_results": experts}
