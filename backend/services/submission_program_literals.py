"""Recover a printed Python string only where the PDF verifies the complete answer."""

import io
import re
import tokenize
from collections import Counter

from backend.domain.errors import PdfEvidenceError
from backend.tools.pdf_evidence import PdfPagesRequest, read_pdf_evidence

_LABEL = re.compile(
    r"^[ \t]*(?:#{2,6}[ \t]+)?(?:\*\*)?(?:question[ \t]*|problem[ \t]*|q[ \t]*|第[ \t]*)(\d+(?:\.\d+)*)(?:题)?[:：.]?(?:\*\*)?[ \t]*$",
    re.I | re.M,
)
_BLOCK = re.compile(
    r"(?ms)^\s*(?P<mark>`{3,}|~{3,})(?:python|py)?[ \t]*\r?\n(?P<code>.+?)^[ \t]*(?P=mark)[ \t]*\s*$",
    re.I,
)
_PLAIN_STRING = re.compile(r"""(['"])([\x20-\x7e]{1,64})\1""")
_IGNORED = {tokenize.ENCODING, tokenize.NL, tokenize.ENDMARKER}
_MAX_CODE = 12000


def python_answer_targets(questions, aliases):
    from backend.models import is_programming_question_type

    return {
        number: question.q_id
        for question in questions
        if is_programming_question_type(question.type)
        and re.search(r"\bpython(?:3)?\b", question.stem, re.I)
        and not re.search(r"\bc\+\+|\bjava\b|\bc\b", question.stem, re.I)
        for number in aliases[question.q_id]
    }


def _sections(text, targets):
    labels = list(_LABEL.finditer(text))
    return [
        (
            targets[m[1]],
            text[m.end() : labels[i + 1].start() if i + 1 < len(labels) else None].strip("\r\n"),
        )
        for i, m in enumerate(labels)
        if m[1] in targets
    ]


def _code(body):
    wrapped = _BLOCK.fullmatch(body)
    return wrapped["code"] if wrapped else body


def _tokens(code):
    if len(code) > _MAX_CODE:
        return []
    try:
        tokens = [
            t for t in tokenize.generate_tokens(io.StringIO(code).readline) if t.type not in _IGNORED
        ]
        # Student syntax errors are part of the submission. An ambiguous token
        # boundary still prevents the single-glyph comparison.
        return [] if any(t.type == tokenize.ERRORTOKEN for t in tokens) else tokens
    except (SyntaxError, ValueError, tokenize.TokenError, RecursionError):
        return []


def _same_tokens(a, b):
    return a.type == b.type and (a.type in {tokenize.INDENT, tokenize.NEWLINE} or a.string == b.string)


def _literal_correction(native, observed):
    """Compare syntax, indentation depth and every nonliteral token without executing either answer."""
    left, right = _tokens(native), _tokens(observed)
    if not left or len(left) != len(right):
        return None
    change = None
    for a, b in zip(left, right):
        if a.type != b.type:
            return None
        if _same_tokens(a, b):
            continue
        if change or a.type != tokenize.STRING:
            return None
        x, y = _PLAIN_STRING.fullmatch(a.string), _PLAIN_STRING.fullmatch(b.string)
        if (
            not x
            or not y
            or x[1] != y[1]
            or x[1] in x[2]
            or y[1] in y[2]
            or "\\" in x[2] + y[2]
            or len(x[2]) != len(y[2])
            or sum(i != j for i, j in zip(x[2], y[2])) != 1
        ):
            return None
        change = (a, b)
    if not change:
        return None
    a, b = change
    lines = observed.split("\n")
    i = b.start[0] - 1
    lines[i] = lines[i][: b.start[1]] + a.string + lines[i][b.end[1] :]
    return "\n".join(lines)


async def program_page_evidence(raw, pages, targets, reporter):
    if not targets or raw.content_type != "application/pdf" or not raw.content:
        return {}
    evidence = {}
    for page in pages:
        visual = _sections(page["text"], targets)
        native_text = page.get("native_program_page") or ""
        native = _sections(native_text, targets)
        if not (native or visual):
            continue
        number = page["page_number"]
        result = {qid: None for qid, _ in native + visual}
        evidence[number] = result
        originals = dict(native)
        native_counts = Counter(q for q, _ in native)
        visual_counts = Counter(q for q, _ in visual)
        conflicts = {}
        for qid, body in visual:
            if native_counts[qid] != 1 or visual_counts[qid] != 1:
                continue
            original, candidate = _code(originals[qid]), _code(body)
            if _literal_correction(original, candidate) is not None:
                conflicts[qid] = (original, candidate)
        if not conflicts:
            continue
        certified = set()
        try:
            detail = await read_pdf_evidence(
                raw.content,
                PdfPagesRequest(pages=[number], verify_program_text=True),
                progress=reporter,
                wait_for_slot=True,
            )
            if detail.pages[0].native_text == native_text:
                certified.update(detail.pages[0].verified_program_lines)
        except PdfEvidenceError:
            pass  # Independently confirmed disagreement still warrants review.
        for qid, (original, candidate) in conflicts.items():
            verified = all(line.rstrip() in certified for line in original.splitlines() if line.strip())
            result[qid] = (original, candidate, verified)
    return evidence


def restore_program_literals(student, pages, targets):
    if not student:
        return
    counts = Counter(qid for evidence in pages.values() for qid in evidence)
    for answer in student.get("stu_ans", []):
        qid = answer.get("q_id")
        if counts[qid] != 1:
            continue
        evidence = next(group[qid] for group in pages.values() if qid in group)
        if not evidence or any(
            not f.startswith("answer_recognition_confidence:") for f in answer.get("flag", [])
        ):
            continue
        original, candidate, verified = evidence
        content = answer["content"]
        heading = _LABEL.match(content)
        if heading and targets.get(heading[1]) != qid:
            continue
        body = content[heading.end() :] if heading else content
        seen = _code(body)
        fixed = _literal_correction(original, seen)
        actual, visual = _tokens(seen), _tokens(candidate)
        if (
            fixed is None
            or len(actual) != len(visual)
            or not all(_same_tokens(a, b) for a, b in zip(actual, visual))
            or content.count(seen) != 1
        ):
            continue
        if verified:
            answer["content"] = content.replace(seen, fixed, 1)
        else:
            answer.setdefault("flag", []).append("recognition_needs_review")
