"""A narrow visual recheck for a repeated leading fraction in a handwritten chain."""

from dataclasses import dataclass
from io import BytesIO
import re

from backend.recognition.formula_focus import _bands, literal, source_view
from backend.recognition.formula_panel import _FORMULA

POLICY = "submission-pdf-fraction-window-v2"
# A numerator and denominator are two separate source glyphs. Only their
# placement may change. Keep the writer's grouping, exponent and rendering.
_FRACTION = re.compile(
    r"\s*(?:\\left\s*)?\(\s*(?:\\frac\s*\{\s*(?P<top>[1-9])\s*\}\s*\{\s*(?P<bottom>[1-9])\s*\}"
    r"|(?P<num>[1-9])\s*/\s*(?P<den>[1-9]))\s*(?:\\right\s*)?\)"
    r"\s*\^\s*(?:\{\s*([a-zA-Z])\s*\}|([a-zA-Z]))\s*"
)


def _fraction(text):
    match = _FRACTION.fullmatch(text)
    if match is None:
        return None
    a, b = ("top", "bottom") if match["top"] else ("num", "den")
    if match[a] == match[b]:
        return None
    return (match[a], match[b], match[5] or match[6]), match.start(a), match.start(b)


@dataclass(frozen=True)
class Chain:
    glyphs: tuple
    positions: tuple[int, int]
    anchor: tuple
    separators: int


def repeated_lead(text):
    if len(text) > 6000 or "`" in text:
        return None
    matches = []
    for span in _FORMULA.finditer(text):
        group = 1 if span[1] is not None else 2
        body = span[group]
        terms = body.split("<")
        if not 4 <= len(terms) - 1 <= 20:
            continue
        lead = _fraction(terms[0])
        anchor = literal(terms[1])
        if not lead or not anchor:
            continue
        # A continuation can occupy its own math span. Stop at intervening
        # prose or a question heading. A repeated term is a reason to look.
        tail = text[span.end() :]
        follower = re.match(r"\s*(?=\$|\\\()", tail)
        following = _FORMULA.match(tail, follower.end()) if follower else None
        contents = terms[2:]
        if following and not terms[-1].strip():
            contents += (following[1] or following[2]).split("<")
        if (
            sum(bool((term := _fraction(t)) and term[0] == lead[0]) for t in contents)
            != 1
        ):
            continue
        if any(literal(t) == anchor for t in contents):
            continue
        start = span.start(group)
        matches.append(
            Chain(lead[0], (start + lead[1], start + lead[2]), anchor, len(terms) - 1)
        )
    return matches[0] if len(matches) == 1 else None


def confirmed_read(before, text):
    chain = repeated_lead(before)
    span = _FORMULA.fullmatch(text.strip())
    if not chain or not span:
        return None
    terms = (span[1] or span[2]).split("<")
    if len(terms) != 3 or terms[2].strip() or literal(terms[1]) != chain.anchor:
        return None
    new = _fraction(terms[0])
    if not new or new[0][2] != chain.glyphs[2]:
        return None
    if new[0] == chain.glyphs:
        return before
    a, b, exponent = chain.glyphs
    if new[0] != (b, a, exponent):
        return None
    i, j = chain.positions
    return before[:i] + b + before[i + 1 : j] + a + before[j + 1 :]


def _chevrons(row, blocks):
    import numpy as np

    cues = []
    for start, stop in blocks:
        ys, xs = np.where(row[:, start:stop])
        h = int(np.ptp(ys)) + 1
        width = stop - start
        if width < 4 or not 0.5 <= width / h <= 1.8:
            continue
        height = (ys - ys.min()) / max(1, h - 1)
        thirds = (height < 0.23, abs(height - 0.5) < 0.18, height > 0.77)
        if not all(m.any() for m in thirds):
            continue
        top, middle, bottom = (np.median(xs[m]) / width for m in thirds)
        if min(top, bottom) - middle > 0.28:
            cues.append((start, stop, h, int(np.median(ys))))
    if len(cues) < 4:
        return []
    h, y = np.median([c[2:] for c in cues], axis=0)
    return [
        (a, b)
        for a, b, size, center in cues
        if 0.6 * h <= size <= 1.6 * h and abs(center - y) <= 0.7 * h
    ]


def chain_view(unit, png, native):
    from PIL import Image
    import numpy as np

    # A substantive text layer may need the ordinary full-region recheck.
    if re.sub(r"\s+", "", native).casefold() not in {
        "",
        "扫描全能王创建",
        "camscanner",
        "scannedwithcamscanner",
    }:
        return None
    chain = repeated_lead(unit.candidate.text)
    if not chain:
        return None
    with Image.open(BytesIO(png)) as image:
        if image.width * image.height > 3_000_000 or min(image.size) < 48:
            return None
        rgb = np.asarray(image.convert("RGB"))
        hi, lo = rgb.max(axis=2), rgb.min(axis=2)
        ink = (hi < 115) & (hi - lo < 55)
        ink[ink.sum(axis=1) > image.width * 0.55] = False
        rows = _bands(np.convolve(ink.sum(axis=1) >= 5, np.ones(7), mode="same") > 0)
        boxes = []
        for top, bottom in rows:
            if not 11 <= bottom - top <= image.height / 9:
                continue
            row = ink[top:bottom]
            blocks = list(_bands(row.any(axis=0)))
            markers = _chevrons(row, blocks)
            if len(markers) != chain.separators or markers[0][0] <= blocks[0][0]:
                continue
            right = markers[1][1]
            after = next((a for a, b in blocks if a > right), None)
            if after is None:
                continue
            pad = max(2, (bottom - top) // 10)
            boxes.append(
                (max(0, blocks[0][0] - pad), top, min(after, right + pad), bottom)
            )
        if len(boxes) == 1:
            return source_view(image, unit.region, boxes[0])
    return None
