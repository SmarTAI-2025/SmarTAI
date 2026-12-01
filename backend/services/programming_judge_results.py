"""Owner-only case details reconstructed from the run's immutable execution and prepared suite."""
from collections import Counter
import re

from backend.models import TestCase
from backend.services import programming_runs as runs
from backend.services.grading_checkpoints import CheckpointWriteError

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


def _case_rows(records, record, owner, assignment):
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
    positions = audit["summary"]["positions"] if audit else list(range(1, len(cases) + 1))
    if (len(positions) != len(cases) or any(type(n) is not int or n < 1 for n in positions)
            or positions != sorted(set(positions))):
        return None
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
            "actual": actual, "stdout": stdout, "stdout_truncated": row.get("stdout_truncated") is True,
            "passed": row["passed"], "exit_reason": raw_reason, "verdict": verdict,
            **({"function_name": case.function_name, "function_args": case.function_args or [],
                "function_kwargs": case.function_kwargs or {}} if function else {}),
        })
    return {"evidence_id": execution["evidence_id"], "total_count": len(result), "cases": result}


def teacher_judges(run_id, manifest, owner, assignment, results):
    """Only the matching student, revision, question and publicly cited evidence may receive details."""
    requested = {}
    for result in results:
        ids = {ev["evidence_id"] for expert in result.ai_expert_results or []
               if isinstance(expert, dict) and isinstance(ev := expert.get("programming_evidence"), dict)
               and ev.get("execution_status") == "executed" and ev.get("evidence_id")}
        if len(ids) == 1:
            requested[(result.student_id, result.submission_revision_id, result.q_id, ids.pop())] = result.id
    if not requested:
        return {}
    try:
        records = runs._saved(run_id, manifest, owner, kinds=(runs.PREPARED, runs.COMPLETED, runs.AUXILIARY))
    except CheckpointWriteError:
        return {}
    judges = {}
    for record in records.values():
        if record.get("kind") != runs.COMPLETED:
            continue
        try:
            saved = record["value"]
            who = saved["identity"]
            result_id = requested.get((who["student"], who["revision"], who["q_id"], saved["evidence_id"]))
            if result_id is not None and (judge := _case_rows(records, record, owner, assignment)):
                judges[result_id] = judge
        except (KeyError, TypeError, ValueError):
            continue  # The original public summary remains available without a verified case list.
    return judges


def _compact_step(step, cases, summaries, language):
    awards = step.get("awards") or []
    if len(awards) != len(cases) or any(
        award.get("item_id") != f"case-{case['case_number']}" or award.get("is_correct") is not case["passed"]
        for case, award in zip(cases, awards)
    ):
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


def with_teacher_judge(correction, judge, *, include_hidden, language="en"):
    if not judge:
        return correction
    summaries = verdict_summaries(case["verdict"] for case in judge["cases"])
    language = "zh" if language == "zh" else "en"

    def compact(row):
        before = row.get("steps") or []
        after = [_compact_step(step, judge["cases"], summaries, language) for step in before]
        comment = row.get("comment") or ""
        for previous, current in zip(before, after):
            if current is not previous:
                comment = comment.replace(previous["desc"], current["desc"])
        return {**row, "steps": after, "comment": comment}
    cases = judge["cases"] if include_hidden else [case for case in judge["cases"] if case["visibility"] == "example"]
    if not cases:
        return correction
    # Only remove generated representative-case lists when the actual cases are available.
    replacements = {}
    for expert in correction.get("expert_results") or []:
        evidence = expert.get("programming_evidence") or {}
        original = evidence.get("safe_summary", "")
        if evidence.get("evidence_id") == judge["evidence_id"] and original:
            first_line, newline, remainder = original.partition("\n")
            chunks = first_line.split(" · ")
            kept = [chunk for chunk in chunks if not chunk.startswith(("Failed cases: case ", "失败示例：样例 "))]
            if len(kept) < len(chunks):
                replacements[original] = " · ".join(kept) + newline + remainder
    result = compact(correction)
    result["expert_results"] = [compact(expert) if isinstance(expert, dict)
        and (expert.get("programming_evidence") or {}).get("evidence_id") == judge["evidence_id"]
        else expert for expert in result.get("expert_results") or []]
    for old, new in replacements.items():
        result["comment"] = result["comment"].replace(old, new)
        for i, expert in enumerate(result["expert_results"]):
            evidence = expert.get("programming_evidence") or {}
            if evidence.get("evidence_id") == judge["evidence_id"] and evidence.get("safe_summary") == old:
                result["expert_results"][i] = {**expert, "comment": expert["comment"].replace(old, new),
                                                "programming_evidence": {**evidence, "safe_summary": new}}
    return {**result, "programming_judge": {**judge, "cases": cases}}
