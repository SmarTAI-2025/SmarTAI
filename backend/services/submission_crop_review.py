"""Carry unresolved student formula readings into the matching teacher review."""

from collections import defaultdict
import re

from backend.recognition import math_regions


def _witness_reading(quote, text):
    # A blind recheck may return several neighboring rows in a single display.
    if len(text) > 1800:
        return None
    body = math_regions.crop_body(text)
    group = re.fullmatch(r"\s*\\begin\{(aligned|gathered)\}(.*?)\\end\{\1\}\s*", body or "", re.S)
    if group and not re.search(r"\\(?:begin|end)\{", group[2]):
        text = "\n".join("$" + row.replace("&", " ") + "$" for row in group[2].split(r"\\") if row.strip())
    return math_regions.reading_for(quote, text)


def page_crop_readings(assembly, page):
    """Only attributable, stored local reads that still disagree on this page."""
    if not any("formula_region_conflict" in getattr(span, "issues", ()) for span in page.spans):
        return {}
    batch = assembly.raw.read_batch
    if not batch or batch.plan.purpose != "submissions":
        return {}
    if any(p.storage_error for p in getattr(batch, "provenance", ())):
        return {}
    execution = assembly.repair_execution
    rechecks = {}
    if execution:
        failed = {p.original.unit_id for p in getattr(execution, "provenance", ()) if p.storage_error}
        rechecks = {c.unit_id: c.result for c in execution.calls if c.result and not c.submission_may_exist
                    and c.unit_id not in failed and c.result.context.formula_view == "math_region"}

    readings = defaultdict(list)
    for span in page.spans:
        if "formula_region_conflict" not in span.issues or not span.visual:
            continue
        original = span.model_copy(update={"final_text": span.visual.text})
        for unit_id, (unit, hint) in math_regions.conflicts(batch, page.page_number, original).items():
            recheck = rechecks.get(unit_id)
            if recheck and recheck.decision in {"keep_visual", "replace"}:
                continue
            if not math_regions.interval(span.final_text, hint.quote):
                continue
            reading = math_regions.reading_for(hint.quote, unit.candidate.text)
            if reading:
                readings[hint.quote].append(reading)
                if recheck and math_regions.successful(recheck.candidate):
                    witness = _witness_reading(hint.quote, recheck.candidate.text)
                    if witness and witness != reading:
                        readings[hint.quote].append(witness)
    return dict(readings)


def apply_crop_readings(student, pages):
    """Edit only local unreadable glyphs. Keep the conflict advisory after filling them."""
    if not student or not pages:
        return
    answers = student.get("stu_ans", [])
    by_quote = defaultdict(list)
    for readings in pages.values():
        for quote, alternatives in readings.items():
            by_quote[quote].append(alternatives)
    drafts = defaultdict(set)
    for quote, occurrences in by_quote.items():
        matches = [(index, start, end) for index, answer in enumerate(answers)
                   for start, end in math_regions.review_intervals(answer.get("content") or "", quote)]
        owners = {index for index, _, _ in matches}
        if len(owners) != 1:
            continue
        index, = owners
        answer = answers[index]
        flags = answer.setdefault("flag", [])
        if "formula_crop_review" not in flags:
            flags.append("formula_crop_review")
        if len(matches) != 1 or len(occurrences) != 1:
            continue
        _, start, end = matches[0]
        alternatives, = occurrences
        # One legible crop can supply a draft. Two different values for the
        # same hole keep that hole unresolved.
        content = answer["content"]
        body = content[start:end]
        values = defaultdict(set)
        for reading in alternatives:
            for e in math_regions.tentative_fills(body, reading):
                values[(e.start, e.end)].add(e.replacement)
        for (lo, hi), choices in values.items():
            if len(choices) == 1:
                replacement, = choices
                drafts[index].add(math_regions.Edit(start + lo, start + hi, replacement))
    for index, edits in drafts.items():
        ordered = sorted(edits, key=lambda e: (e.start, e.end))
        if all(left.end <= right.start for left, right in zip(ordered, ordered[1:])):
            answers[index]["content"] = math_regions.splice(answers[index]["content"], ordered)
