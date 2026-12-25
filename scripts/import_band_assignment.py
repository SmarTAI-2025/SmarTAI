"""Import homework units (作业布置/XX.txt + passing-agent-107 bank) as a band-deduction assignment.

Each 小问 becomes one SmarTAI question with max_score summing to 10, reference_answer
filled from the bank's reference derivations, and workflow grading_setup configured
with scoring_mode="band_deduction".

Example:
  python scripts/import_band_assignment.py \
      --txt "D:/passing-agent-homework-ocr/作业布置/14.txt" \
      --bank "D:/passing-agent-107/data/lecture_exercises/math_analysis_b1" \
      --teacher-id <teacher_user_id> --provider-id <custom_provider_id> --name "第14次作业"
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def load_units(txt_path: Path, bank_dir: Path) -> list[dict]:
    all_items = []
    for p in bank_dir.rglob("*.json"):
        if p.name == "source_manifest.json":
            continue
        try:
            j = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        src = j.get("source", {}) or {}
        all_items.append((str(src.get("section_code", "")), src.get("problem_number"), j.get("source_label", ""), p, j))

    def sub_num(label: str, path: Path):
        m = re.search(r"\((\d+)\)", label)
        if m:
            return int(m.group(1))
        im = re.search(r"_i(\d+)", path.stem)
        return int(im.group(1)) if im else None

    units: list[dict] = []
    for raw_line in txt_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = re.fullmatch(r"(\d+\.\d+)\.(\d+)(.*)", line)
        if not m:
            raise ValueError(f"unrecognized assignment line: {line}")
        sec_code, pnum_s, rest = m.group(1), m.group(2), m.group(3)
        pnum = int(pnum_s)
        sub_idx = [int(x) for x in re.findall(r"\((\d+)\)", rest)]
        cands = [x for x in all_items if x[0] == sec_code and x[1] == pnum]
        if not cands:
            raise ValueError(f"no bank items for {sec_code}.{pnum}")

        chosen = []
        if sub_idx:
            for k in sub_idx:
                found = [x for x in cands if sub_num(x[2], x[3]) == k]
                if len(found) != 1:
                    raise ValueError(f"expected 1 match for {sec_code}.{pnum}({k}), got {len(found)}")
                chosen.append((f"{sec_code}.{pnum}({k})", found[0][4]))
        else:
            sub_cands = [x for x in cands if sub_num(x[2], x[3]) is not None]
            use = sub_cands if sub_cands else cands
            for x in use:
                sn = sub_num(x[2], x[3])
                label = f"{sec_code}.{pnum}({sn})" if (sn and sub_cands) else f"{sec_code}.{pnum}"
                chosen.append((label, x[4]))

        for label, j in chosen:
            routes = (j.get("solution") or {}).get("routes") or []
            ref_parts = []
            for r in routes:
                role = r.get("route_role") or ""
                deriv = r.get("derivation") or ""
                if deriv:
                    ref_parts.append(f"【{role}】\n{deriv}" if role else deriv)
            units.append({
                "label": label,
                "bank_id": j.get("id"),
                "stem": j["statement"]["content"],
                "reference_answer": "\n\n".join(ref_parts),
            })
    return units


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--txt", required=True)
    parser.add_argument("--bank", required=True)
    parser.add_argument("--teacher-id", required=True)
    parser.add_argument("--course-id", default=None, help="omit to create/reuse a course automatically")
    parser.add_argument("--name", required=True)
    parser.add_argument("--provider-id", default=None, help="custom provider id configured in SmarTAI")
    parser.add_argument("--model-name", default="deepseek-band", help="label only; model comes from provider config")
    args = parser.parse_args()

    from backend.db import assignment_repository, workflow_repository
    from backend.db.session import session_scope
    from backend.db.models import CourseRecord
    from sqlalchemy import select
    from backend.models import TaskGradingSetup

    units = load_units(Path(args.txt), Path(args.bank))
    n = len(units)
    if n == 0:
        raise SystemExit("no units loaded")
    base_max = round(10.0 / n, 2)

    course_id = args.course_id
    if not course_id:
        with session_scope() as session:
            course = session.scalar(select(CourseRecord).where(CourseRecord.teacher_id == args.teacher_id).limit(1))
            if course is None:
                course = CourseRecord(
                    id=f"course_{uuid.uuid4().hex[:12]}",
                    teacher_id=args.teacher_id,
                    name="数学分析",
                    code="MATH-BAND",
                    created_at=__import__("time").time(),
                    updated_at=__import__("time").time(),
                )
                session.add(course)
                session.flush()
            course_id = course.id

    assignment = assignment_repository.create_assignment(
        teacher_id=args.teacher_id,
        course_id=course_id,
        name=args.name,
        description=f"band_deduction 模式导入：{args.txt}（{n} 个小问）",
    )
    max_scores = [base_max] * (n - 1) + [round(10.0 - base_max * (n - 1), 2)]
    for i, (u, ms) in enumerate(zip(units, max_scores)):
        assignment_repository.add_question(
            assignment.id,
            teacher_id=args.teacher_id,
            q_id=u["label"],
            order_index=i,
            type="proof",
            stem=f"{u['label']}\n{u['stem']}",
            number=u["label"],
            max_score=ms,
            reference_answer=u["reference_answer"],
            source={"band_bank_id": u["bank_id"], "unit_label": u["label"]},
        )

    workflow_repository.ensure_workflow(assignment_id=assignment.id, owner_id=args.teacher_id)
    setup_dict = None
    if args.provider_id:
        setup = TaskGradingSetup(
            selected_provider_ids=[args.provider_id],
            primary_provider_id=args.provider_id,
            aggregation_method="single",
            multi_sample_n=1,
            knowledge_scope="none",
            feedback_language="zh",
            scoring_mode="band_deduction",
        )
        setup_dict = setup.model_dump(mode="json")
        with session_scope() as session:
            from backend.db.workflow_repository import AssignmentWorkflowRecord
            wf = session.get(AssignmentWorkflowRecord, assignment.id)
            wf.grading_setup = setup_dict

    print(json.dumps({
        "assignment_id": assignment.id,
        "course_id": course_id,
        "unit_count": n,
        "max_score_sum": round(sum(max_scores), 6),
        "band_grading_setup_configured": setup_dict is not None,
        "labels": [u["label"] for u in units],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
