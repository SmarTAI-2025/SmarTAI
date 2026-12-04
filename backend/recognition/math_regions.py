"""Source coordinates for blind cross-reads of printed or handwritten mathematics."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import re

from backend.recognition.models import MathRegion, NormalizedRegionV1

from backend.recognition.formula_panel import (
    LOCAL_EVIDENCE_POLICY as POLICY,
    ITEM_CONFIRMATION_POLICIES,
    MATH_REGION_POLICIES,
)

CROP_PROMPT = (
    "Copy the visible math into LaTeX. Preserve the writer's symbols and mistakes. "
    "Use [unclear] for unreadable or crossed-out ink. Do not reconstruct it or solve the problem. "
    "Return only the transcription in math delimiters."
)
# Never use the order of matches in the full page as a substitute for a unique location.
_MATH = re.compile(
    r"\$\$(.+?)\$\$|(?<!\\)\$(?!\$)([^$]+?)(?<!\\)\$|\\\((.+?)\\\)|\\\[(.+?)\\\]", re.S
)
_CODE = re.compile(r"```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|`[^`\n]*`")
_TOKEN = re.compile(r"\\[a-zA-Z]+|\\.|[^\s]", re.S)


def interval(text, quote):
    if not quote or text.count(quote) != 1:
        return None
    start = text.index(quote)
    end = start + len(quote)
    if any(m.start() < end and start < m.end() for m in _CODE.finditer(text)):
        return None
    for span in _MATH.finditer(text):
        low, high = span.span(span.lastindex)
        if low <= start < end <= high:
            return start, end
    return None


def review_intervals(text, quote):
    """Locate the same source math after the answer parser changes display layout."""
    def signature(body):
        return [t.key if t.key != "<opaque>" else body[t.start:t.end]
                for t in tokens(body) if t.key != r"\displaystyle"]
    wanted = signature(quote)
    code = list(_CODE.finditer(text))
    result = []
    for match in _MATH.finditer(text):
        if any(c.start() < match.end() and match.start() < c.end() for c in code):
            continue
        body = match[match.lastindex]
        if quote in body:
            start = match.start(match.lastindex)
            result.extend((start + m.start(), start + m.end()) for m in re.finditer(re.escape(quote), body))
        elif len(body) <= 1800 and signature(body) == wanted:
            result.append(match.span(match.lastindex))
    return result


# OCR can render a deletion as either text or struck-out TeX. Never use
# the contents of such a mark as an anchor or as replacement material.
_OPAQUE = re.compile(
    r"\\(?:text\w*|mbox|operatorname|cancel(?:to)?|bcancel|xcancel|sout|hbox)\s*\{|\[(?:unclear|illegible|unreadable|crossed[- ]out)\b",
    re.I,
)
_LAYOUT = {r"\,", r"\!", r"\;", r"\:", r"\ ", r"\quad", r"\qquad", r"\left", r"\right"}
_CONTROL = re.compile(
    r"\\(?:input|include|href|url|html\w*|style|class|write\w*|def|newcommand|csname|begin|end)\b"
)
_SEPARATOR = {",", "，", ";", "；", "&", r"\\"}


def crop_body(text):
    span = _MATH.fullmatch(text.strip())
    return span[span.lastindex] if span else None


@dataclass(frozen=True)
class Edit:
    start: int
    end: int
    replacement: str


@dataclass(frozen=True)
class Token:
    key: str
    start: int
    end: int


def tokens(text):
    result = []
    position = 0
    for match in _TOKEN.finditer(text):
        if match.start() < position or match[0] in _LAYOUT:
            continue
        mark = _OPAQUE.match(text, match.start())
        if mark:
            if text[mark.end() - 1] == "{":
                depth = 1
                position = mark.end()
                for brace in _TOKEN.finditer(text, position):
                    depth += (brace[0] == "{") - (brace[0] == "}")
                    if depth == 0:
                        position = brace.end()
                        break
                if depth:
                    position = len(text)
            else:
                end = text.find("]", mark.end())
                position = len(text) if end < 0 else end + 1
            label = text[match.start() : position]
            unknown = re.fullmatch(
                r"(?:\\text\s*\{)?\[(?:unclear|illegible|unreadable)\]\}?", label, re.I
            )
            result.append(
                Token("<unknown>" if unknown else "<opaque>", match.start(), position)
            )
        elif (
            match[0] == "}"
            and len(result) >= 3
            and result[-3].key in {"_", "^"}
            and result[-2].key == "{"
            and re.fullmatch(r"[a-zA-Z0-9]", result[-1].key)
        ):
            # Keep the raw braces at their source offsets for any eventual edit.
            atom = result.pop()
            opening = result.pop()
            result.append(Token(atom.key, opening.start, match.end()))
        else:
            result.append(Token(match[0], match.start(), match.end()))
    return result


def balanced(text):
    depth = 0
    for token in _TOKEN.finditer(text):
        depth += (token[0] == "{") - (token[0] == "}")
        if depth < 0:
            return False
    return depth == 0


def splice(text, edits):
    for edit in reversed(edits):
        text = text[: edit.start] + edit.replacement + text[edit.end :]
    return text


def math_edits(quote, reading):
    """Interior token edits supported by matching ink on both sides.

    A crop can clip the start/end of its quoted interval or pick up part
    of an adjacent expression. Neither observation can delete a page edge.
    """
    body = crop_body(reading)
    if (
        not body
        or len(body) > 1800
        or any(c in body for c in ("$", "`", "\x00", "%", "#"))
    ):
        return None
    a, b = tokens(quote), tokens(body)
    left, right = [t.key for t in a], [t.key for t in b]
    if not left or not right or max(len(a), len(b)) > 512:
        return None
    if left == right:
        return []
    ops = SequenceMatcher(None, left, right, autojunk=False).get_opcodes()
    shared = sum(v - u for tag, u, v, _, _ in ops if tag == "equal")
    if shared < 2 or shared * 2 < max(len(left), len(right)):
        return None
    edits = []
    expected = left.copy()
    for tag, u, v, j, k in reversed(ops):
        if tag == "equal" or not u or not j or v == len(a) or k == len(b):
            continue
        changed = set(left[u:v] + right[j:k])
        if (
            "<opaque>" in left[max(0, u - 1) : v + 1] + right[max(0, j - 1) : k + 1]
            or changed.intersection(_SEPARATOR)
            or "<unknown>" in right[j:k]
        ):
            continue
        # The token on either side pins an interior change to this interval.
        if left[u - 1] != right[j - 1] or left[v] != right[k]:
            return None
        lo = a[u].start
        hi = a[v - 1].end if v > u else lo
        new = body[b[j].start : b[k - 1].end] if k > j else ""
        if (
            v - u == k - j == 1
            and re.fullmatch(r"[A-Za-z0-9]", left[u])
            and re.fullmatch(r"[A-Za-z0-9]", right[j])
        ):
            new = quote[lo:hi].replace(left[u], right[j], 1)
        if _CONTROL.search(new) or any(c in new for c in ("[", "]")):
            return None
        edits.append(Edit(lo, hi, new))
        expected[u:v] = right[j:k]
    edits.reverse()
    rebuilt = splice(quote, edits)
    if (
        not edits
        or not balanced(rebuilt)
        or [t.key for t in tokens(rebuilt)] != expected
    ):
        return None
    return edits


def _review_atoms(text):
    """Align script positions even when one reading has a braced, multi-token value."""
    atoms = tokens(text)
    result = []
    i = 0
    while i < len(atoms):
        atom = atoms[i]
        i += 1
        if atom.key not in {"^", "_"} or i == len(atoms):
            result.append(atom)
            continue
        start = i
        i += 1
        if atoms[start].key == "{":
            depth = 1
            while i < len(atoms) and depth:
                depth += (atoms[i].key == "{") - (atoms[i].key == "}")
                i += 1
            if depth:
                return []
        result.append(Token(atom.key, atoms[start].start, atoms[i - 1].end))
    return result


def tentative_fills(quote, reading):
    """Project actual crop glyphs only into explicit holes, without approving the result."""
    def hole(value):
        inner = value[1:-1] if value.startswith("{") and value.endswith("}") else value
        return balanced(value) and re.fullmatch(
            r"(?:\\text\s*\{\[(?:unclear|illegible|unreadable)\]\}|\[(?:unclear|illegible|unreadable)\])",
            inner, re.I)

    edits = []
    body = crop_body(reading)
    if not body:
        return edits
    source, local = _review_atoms(quote), _review_atoms(body)
    a, b = [t.key for t in source], [t.key for t in local]
    for block in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        if block.size < 3:
            continue
        context = a[block.a:block.a + block.size]
        if any(i != block.a and a[i:i + block.size] == context for i in range(len(a) - block.size + 1)):
            continue
        starts = [j for j in range(len(b) - block.size + 1) if b[j:j + block.size] == context]
        for offset in range(1, block.size - 1):
            x, y = block.a + offset, block.b + offset
            slot, seen = source[x], local[y]
            if slot.key not in {"_", "^"} or not hole(quote[slot.start:slot.end]):
                continue
            # A repeated base/slot can refer to distinct terms. Demand a unique
            # shared context, or the same literal value at every possible match.
            values = {body[local[j+offset].start:local[j+offset].end] for j in starts}
            if len(values) != 1:
                continue
            value = body[seen.start:seen.end]
            # Only literal, bounded TeX math. Never introduce a deletion, an
            # instruction, another placeholder, or a clipped expression.
            if (len(value) <= 80 and re.fullmatch(r"(?:[a-zA-Z0-9{}+*/(). \t-]|\\(?:log|ln|sqrt|frac|pi|omega|alpha|beta)\b)+", value)
                    and balanced(value)):
                # Unbraced control words must not absorb the next source letter.
                argument = value if value.startswith("{") else "{" + value + "}"
                edits.append(Edit(slot.start, slot.end, argument))
    # The ordinary literal alignment can recover an isolated glyph even when
    # surrounding script shapes repeat. Do not accept edits that span operands.
    script_slots = [t for t in source if t.key in {"_", "^"}]
    for edit in math_edits(quote, reading) or ():
        if not hole(quote[edit.start:edit.end]) or not re.fullmatch(r"\d{1,8}|[a-zA-Z]", edit.replacement):
            continue
        slot = next((t for t in script_slots if t.start < edit.end and edit.start < t.end), None)
        if slot is None:
            edits.append(edit)
        elif hole(quote[slot.start:slot.end]) and not any(e.start == slot.start for e in edits):
            edits.append(Edit(slot.start, slot.end, "{" + edit.replacement + "}"))
    return sorted(edits, key=lambda edit: edit.start)


def _aligned_reading(quote, raw):
    """Locate a unique literal interval inside a crop returned as an aligned display."""
    body = crop_body(raw)
    block = re.fullmatch(r"\s*\\begin\{aligned\}(.*?)\\end\{aligned\}\s*", body or "", re.S)
    if not block or re.search(r"\\(?:begin|end)\{", block[1]):
        return None
    body = re.sub(r"\\\\|(?<!\\)&", " ", block[1])
    source = [t.key for t in tokens(quote)]
    scanned = tokens(body)
    if not 8 <= len(source) <= 512 or len(scanned) > 1024:
        return None
    keys = [t.key for t in scanned]
    first = [i for i in range(len(keys)-3) if keys[i:i+4] == source[:4]]
    last = [i+3 for i in range(len(keys)-3) if keys[i:i+4] == source[-4:]]
    if len(first) != 1 or len(last) != 1 or last[0]-first[0] < 7:
        return None
    return "$" + body[scanned[first[0]].start:scanned[last[0]].end] + "$"


def reading_for(quote, raw):
    """Allow a panel to include a heading or several displays; require a unique match."""
    matches = []
    for match in _MATH.finditer(raw or ""):
        if any(c.start() < match.end() and match.start() < c.end() for c in _CODE.finditer(raw)):
            continue
        reading = _aligned_reading(quote, match[0]) or match[0]
        if math_edits(quote, reading) is not None:
            matches.append(reading)
    return matches[0] if len(matches) == 1 else None


def attributed_quote(page_text, raw, hint=None):
    if (
        len(page_text) > 6000
        or len(raw) > 1800
        or page_text.count("$") > 96
        or raw.count("$") > 32
    ):
        return None
    if hint is not None:
        raw = reading_for(hint, raw)
        if not raw or not interval(page_text, hint):
            return None
    matched = []
    for span in _MATH.finditer(page_text):
        whole = span[span.lastindex].strip()
        if not 1 <= len(whole) <= 1200:
            continue
        candidate = hint if hint and hint in whole else whole
        if reading_for(candidate, raw):
            matched.append(candidate)
    if (
        len(matched) == 1
        and interval(page_text, matched[0])
        and (hint is None or matched[0] == hint)
    ):
        return matched[0]
    return None


def confirmed(before, quote, comparison, witness):
    if _MATH.sub("", witness).strip():
        return None
    bounds = interval(before, quote)
    local = reading_for(quote, comparison)
    check = reading_for(quote, witness)
    if not local or not check or attributed_quote(before, witness, quote) is None:
        return None
    first = math_edits(quote, local)
    second = math_edits(quote, check)
    if not bounds or not first or second is None:
        return None
    if not second:
        return before
    if first != second:
        return None
    start, end = bounds
    revised = splice(quote, first)
    return before[:start] + revised + before[end:]


def mode(plan, decision, region):
    caps = plan.engine_capabilities
    if (
        plan.policy.version not in MATH_REGION_POLICIES
        or plan.purpose not in {"problems", "submissions"}
        or not decision.repair_allowed
        or not caps
        or caps.candidate_kind != "vision"
        or not caps.region_reads
        or decision.input_mode != "page_image"
    ):
        return None
    if region == NormalizedRegionV1():
        return "index"
    return "crop" if region in decision.math_regions else None


def successful(candidate):
    return (
        candidate.status == "ok"
        and not candidate.safe_error_code
        and not candidate.warning_codes
        and candidate.finish_reason not in {"length", "refused"}
    )


async def extend_plan(plan, decision, candidate, admission=None):
    """Reserve optional image reads after retaining space for all planned baseline reads."""
    if mode(plan, decision, NormalizedRegionV1()) != "index" or not successful(
        candidate
    ):
        return []
    policy = plan.policy
    free = min(
        policy.max_initial_calls - plan.initial_calls,
        policy.max_calls - plan.initial_calls - plan.reserved_extra_calls,
        policy.max_regions - sum(len(d.regions) for d in plan.decisions),
        policy.max_patches - sum(len(d.math_regions) for d in plan.decisions),
    )
    added = []
    for item in candidate.math_regions:
        if len(added) >= free:
            break
        if item.region in decision.regions or not interval(candidate.text, item.quote):
            continue
        if admission is not None:
            from backend.recognition.runtime import region_budget_key

            key = region_budget_key(decision.page_number, item.region)
            if not await admission("math_region:" + key):
                continue
        decision.math_regions.append(item.region)
        decision.regions.append(item.region)
        decision.initial_calls += 1
        plan.initial_calls += 1
        added.append(item.region)
    plan.reserved_extra_calls = min(
        plan.initial_calls,
        policy.max_patches + policy.max_empty_recoveries,
        policy.max_calls - plan.initial_calls,
    )
    return added


def conflicts(batch, page, span):
    """Find independent, attributable full/region discrepancies on one page."""
    if (
        batch.plan.policy_version not in MATH_REGION_POLICIES
        or not span.visual
        or span.final_text != span.visual.text
    ):
        return {}
    result = {}
    seen = set()
    for unit in batch.units:
        if (
            unit.page_numbers != [page]
            or unit.region == NormalizedRegionV1()
            or unit.submission_may_exist
            or not successful(unit.candidate)
        ):
            continue
        hint = next(
            (h for h in span.visual.math_regions if h.region == unit.region), None
        )
        if not hint:
            # Existing PDF panel comparisons get the same alignment even without
            # an uncertainty mark. A list with an exact old locator keeps it.
            decision = next(d for d in batch.plan.decisions if d.page_number == page)
            if (
                "scan_formula_crosscheck" not in decision.reason_codes
                or unit.region not in decision.regions
                or any(w.panel_id == unit.unit_id for w in batch.formula_windows)
            ):
                continue
        quote = attributed_quote(
            span.final_text, unit.candidate.text, hint.quote if hint else None
        )
        if quote:
            edits = math_edits(quote, reading_for(quote, unit.candidate.text))
            if edits and (quote, tuple(edits)) not in seen:
                result[unit.unit_id] = unit, MathRegion(region=unit.region, quote=quote)
                seen.add((quote, tuple(edits)))
    return result


_UNCERTAIN = re.compile(
    r"\[(?:unclear|illegible|unreadable|crossed[- ]out)\b|\\(?:cancel(?:to)?|bcancel|xcancel|sout)\s*\{|�",
    re.I,
)


def native_difference(text, native):
    """Only attribute a text-layer disagreement when all surrounding content agrees."""
    if not native or len(native) > 6000 or len(text) > 6000 or text == native:
        return None
    visual = list(_MATH.finditer(text))
    other = list(_MATH.finditer(native))
    if (
        not 0 < len(visual) == len(other) <= 24
        or _MATH.sub("$", text).split() != _MATH.sub("$", native).split()
    ):
        return None
    changed = []
    for v, n in zip(visual, other):
        quote = v[v.lastindex].strip()
        alternate = n[n.lastindex].strip()
        if [t.key for t in tokens(quote)] != [t.key for t in tokens(alternate)]:
            if math_edits(quote, n[0]) and interval(text, quote):
                changed.append(quote)
            else:
                return None
    return changed[0] if len(changed) == 1 else None


_MARK = re.compile(
    r"\[(?:(?:unclear|illegible|unreadable|crossed[- ]out|uncertain|ambiguous|blurr(?:ed|y))\b"
    r"|不清(?:楚|晰)?|模糊|无法辨认|疑似|看不清|不可辨|涂改)[^\]\n]{0,30}\]", re.I,
)
_MARK_BEFORE = re.compile(_MARK.pattern + r"$", _MARK.flags)


def _marked_formula(quote, before, after):
    """Bind an adjacent OCR annotation to at most one formula on the same line."""
    if _UNCERTAIN.search(quote) or _MARK.search(quote):
        return True
    leading = _MARK_BEFORE.search(before)
    if leading and not before[:leading.start()].rstrip().endswith(("$", r"\)", r"\]")):
        return True
    trailing = _MARK.match(after)
    return bool(trailing and not after[trailing.end():].lstrip().startswith(("$", r"\(", r"\[")))


def source_rows(payload, text, native=""):
    """Pair suspect, line-local math with plausible source rows, without changing the primary prompt.

    Line wrapping varies, so the rectangle alone never licenses a correction.
    Only completed blind readings uniquely attributable to the quoted formula do.
    """
    from io import BytesIO
    import numpy as np
    from PIL import Image
    from backend.recognition.formula_focus import _bands

    if len(text) > 6000:
        return []
    native_quote = native_difference(text, native)
    if not (native_quote or _UNCERTAIN.search(text) or _MARK.search(text)):
        return []
    lines = [
        (m.start(), m.end())
        for m in re.finditer(r"[^\n]+", text)
        if m[0].strip() and m[0].strip() not in {r"\[", r"\]", "$$"}
    ]
    items = []
    for match in _MATH.finditer(text):
        quote = match[match.lastindex].strip()
        after = text[match.end():].split("\n", 1)[0].lstrip()
        before = text[:match.start()].rsplit("\n", 1)[-1].rstrip()
        marked = _marked_formula(quote, before, after)
        if (
            not (marked or quote == native_quote)
            or len(quote) > 1200
            or not interval(text, quote)
        ):
            continue
        row = next(
            (i for i, (a, b) in enumerate(lines) if a <= text.index(quote) < b), None
        )
        if row is not None and len(tokens(quote)) >= 5:
            last = next(
                (
                    i
                    for i, (a, b) in enumerate(lines)
                    if a <= text.index(quote) + len(quote) - 1 < b
                ),
                row,
            )
            items.append((row, last, quote, marked))
    if not items:
        return []
    with Image.open(BytesIO(payload)) as image:
        image.thumbnail((1800, 1800))
        rgb = np.asarray(image.convert("RGB"))
    height, width = rgb.shape[:2]
    if min(height, width) < 24:
        return []
    dark = rgb.max(axis=2)
    ink = (dark < 150) & (dark - rgb.min(axis=2) < 80)
    ink[ink.sum(axis=1) > width * 0.6] = False
    active = ink.sum(axis=1) >= max(2, round(width * 0.003))
    gap = max(3, min(11, round(height * 0.0065)))
    bands = [
        (t, b)
        for t, b in _bands(np.convolve(active, np.ones(gap), mode="same") > 0)
        if b - t >= gap + 2 and ink[t:b].sum() >= max(8, width * 0.015)
    ]
    # Grossly different layouts (e.g. two columns) cannot be placed by row.
    aligned = abs(len(bands) - len(lines)) <= max(1, min(3, len(lines) // 5))
    if not bands or (not aligned and (len(bands) < 3 or not 0.45 <= len(bands) / len(lines) <= 2)):
        return []
    result = []
    for row, last, quote, _ in sorted(items, key=lambda item: not item[3]):
        if not aligned:
            # OCR may wrap one physical line into several lines of Markdown.
            # Include neighboring bands. Exact quotation and two independent
            # crop readings still fence every write into the transcript.
            scale = len(bands) / len(lines)
            row, last = max(0, int(row * scale) - 1), min(len(bands) - 1, int(last * scale) + 2)
        if last >= len(bands):
            continue
        top, bottom = bands[row][0], bands[last][1]
        columns = np.flatnonzero(ink[top:bottom].any(axis=0))
        if not len(columns):
            continue
        pad = max(2, (bottom - top) // 10)
        left, right = max(0, columns[0] - pad), min(width, columns[-1] + 1 + pad)
        # A long line can exceed a model's usable visual field. Keep generous
        # surrounding context on either side of the transcribed uncertainty.
        atoms = tokens(quote)
        if row == last and len(atoms) > 32 and (right - left) > 9 * (bottom - top):
            left, right, quote = readable_context(
                ink[top:bottom], left, right, quote, atoms
            )
        region = NormalizedRegionV1(
            x0=left / width, x1=right / width, y0=top / height, y1=bottom / height
        )
        if region != NormalizedRegionV1() and not any(
            h.region == region for h in result
        ):
            result.append(MathRegion(region=region, quote=quote))
        if len(result) == 4:
            break
    return result


def readable_context(row, left, right, quote, atoms):
    """Keep legible neighbors of an edge deletion instead of enlarging the deletion itself."""
    import numpy as np
    from backend.recognition.formula_focus import _bands

    opaque = [i for i, atom in enumerate(atoms) if atom.key == "<opaque>"]
    if len(opaque) != 1:
        return left, right, quote
    mark = opaque[0]
    position = mark / len(atoms)
    edge = 1 if position >= 0.7 else -1 if position <= 0.3 else 0
    if not edge:
        return left, right, quote
    operators = {
        "<",
        ">",
        "=",
        ",",
        ";",
        "+",
        "-",
        r"\le",
        r"\leq",
        r"\ge",
        r"\geq",
        r"\approx",
    }
    boundaries = [
        i for i, t in enumerate(atoms) if t.key in operators and (i - mark) * edge < 0
    ]
    if len(boundaries) < 3:
        return left, right, quote
    start, end = (
        (boundaries[-3], boundaries[-1])
        if edge == 1
        else (boundaries[0], boundaries[2])
    )
    width = right - left
    groups = [
        (int(row[:, a:b].sum()), a, b)
        for a, b in _bands(np.convolve(row.any(axis=0), np.ones(3), mode="same") > 0)
        if left <= a < b <= right
        and abs((a + b - 2 * left) / (2 * width) - position) < 0.13
    ]
    groups.sort(reverse=True)
    # An indistinguishable mark cannot define the edge of a smaller crop.
    if len(groups) < 2 or groups[0][0] < 1.7 * groups[1][0]:
        return left, right, quote
    _, mark_left, mark_right = groups[0]
    x0 = (
        max(left, round(left + (start / len(atoms) - 0.09) * width))
        if edge == 1
        else mark_right
    )
    x1 = (
        mark_left
        if edge == 1
        else min(right, round(left + (end / len(atoms) + 0.09) * width))
    )
    if x1 - x0 < 2 * row.shape[0]:
        return left, right, quote
    return x0, x1, quote[atoms[start].start : atoms[end].end]
