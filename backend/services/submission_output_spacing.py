"""Keep literal spacing in an explicitly single-line, source-bound stdout blank."""
from collections import Counter
import re

from backend.domain.code_output import CodeOutputQuestion, blank_count, code_output_data, stem_digest

_SINGLE_LINE = re.compile(
    r"\b(?:exact|single|one)\s+line\s+(?:printed|of\s+(?:text\s+)?output)|"
    r"\b(?:output|stdout)\s+(?:on|as|in)\s+(?:a\s+)?(?:single|one)\s+line|"
    r"单行输出|输出的(?:准确|精确)?一行|(?:准确|精确|逐字)(?:填写|写出|抄写).{0,10}一行", re.I)
_HEADING = re.compile(
    r"\s*(?:#{1,6}\s+)?(?:\*\*)?(?:question\s*|problem\s*|q\s*|第\s*)"
    r"(\d+(?:\.\d+)*)(?:\s*题)?\s*[:：.]?(?:\*\*)?\s*", re.I)
_UNCERTAIN = re.compile(r"~~|\[(?:crossed[- ]out|unclear|unreadable|illegible|blank|deleted)\b|"
                        r"<(?:del|s|strike)\b|\[涂改|\[划去", re.I)


def output_spacing_questions(questions, aliases):
    """Only accept a frozen program binding against the unchanged question stem."""
    targets = {}
    for question in questions:
        data = code_output_data(question)
        if not data:
            continue
        descriptor = CodeOutputQuestion.model_validate(data)
        source = descriptor.source
        if not source or source.form != "blank" or descriptor.stem_sha256 != stem_digest(question.stem):
            continue
        prose = re.sub(r"^```[^\n]*\n.*?^```[^\n]*$", "", question.stem, flags=re.M | re.S)
        if not _SINGLE_LINE.search(prose.replace(source.input_quote, "")):
            continue
        try:
            if blank_count(question.stem, source.input_quote) == 1:
                targets.update({number: question.q_id for number in aliases[question.q_id]})
        except ValueError:
            continue  # Conflicting blank counts already have a grading review path.
    return targets


def _sections(text, targets):
    """A standalone label and one written line; duplicate labels stay visible."""
    lines = text.splitlines()
    headings = [(i, match[1]) for i, line in enumerate(lines) if (match := _HEADING.fullmatch(line))]
    sections = []
    for index, (start, number) in enumerate(headings):
        if number not in targets:
            continue
        end = headings[index+1][0] if index+1 < len(headings) else len(lines)
        body = [line for line in lines[start+1:end] if line.strip()]
        sections.append((targets[number], body[0] if len(body) == 1 else None))
    return sections


def _same_tokens(text, original):
    return bool(text and original and text.split() == original.split() and not _UNCERTAIN.search(text))


def page_output_lines(page, targets):
    """Candidate seen by native extraction, visual OCR and final page assembly."""
    native = _sections(page.native_text, targets)
    final = _sections("\n".join(span.final_text for span in page.spans), targets)
    visual = _sections("\n".join(span.visual.text for span in page.spans if span.visual), targets)
    seen = {qid: None for qid, _ in native + visual + final}
    reasons = set(page.selection_reasons)
    if (page.geometry_unit != "points" or "submission_fidelity" not in reasons
            or reasons - {"submission_fidelity", "full_page_context"} or len(page.spans) != 1):
        return seen
    span, = page.spans
    if not span.native or not span.visual or span.visual.status != "ok" or span.visual.safe_error_code:
        return seen
    for qid in seen:
        readings = [[line for key, line in group if key == qid] for group in (native, visual, final)]
        if any(len(rows) != 1 for rows in readings):
            continue
        original, visual_line, final_line = (rows[0] for rows in readings)
        # Require the same token boundaries; OCR cannot turn "23" into "2 3".
        if original and _same_tokens(visual_line, original) and _same_tokens(final_line, original):
            seen[qid] = original
    return seen


def restore_output_lines(student, pages, targets):
    """Restore only a uniquely located, faithfully tokenized single-line answer."""
    if not student or not pages:
        return
    counts = Counter(qid for page in pages.values() for qid in page)
    originals = {qid: text for page in pages.values() for qid, text in page.items() if text and counts[qid] == 1}
    for answer in student.get("stu_ans", []):
        qid = answer.get("q_id")
        original = originals.get(qid)
        if not original or any(not flag.startswith("answer_recognition_confidence:") for flag in answer.get("flag", [])):
            continue
        lines = answer["content"].splitlines(keepends=True)
        substantive = [(i, line.rstrip("\r\n")) for i, line in enumerate(lines) if line.strip()]
        if len(substantive) == 2:
            heading = _HEADING.fullmatch(substantive[0][1])
            if heading and targets.get(heading[1]) == qid:
                substantive = substantive[1:]
        if len(substantive) != 1:
            continue
        index, text = substantive[0]
        if _same_tokens(text, original) and text != original:
            lines[index] = original + lines[index][len(text):]
            answer["content"] = "".join(lines)
