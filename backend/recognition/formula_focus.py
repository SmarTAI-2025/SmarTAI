"""Bounded source-image windows for one disagreement between two printed lists."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO
import hashlib
import itertools
import re

from pydantic import Field

from backend.recognition import formula_panel as panel
from backend.recognition.models import EvidenceModel, NormalizedRegionV1


class FormulaView(EvidenceModel):
    box: tuple[int, int, int, int]
    region: NormalizedRegionV1
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size: int = Field(gt=0, le=10 * 1024 * 1024)

    zoom: int = Field(default=1, strict=True, ge=1, le=3, exclude_if=lambda value: value == 1)

    @property
    def pixel_size(self):
        x0, y0, x1, y1 = self.box
        return (x1 - x0) * self.zoom, (y1 - y0) * self.zoom

    def check_geometry(self, parent, size):
        x0, y0, x1, y1 = self.box
        width, height = size
        if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
            raise ValueError("formula crop outside its source")
        if self.zoom > 1 and max(self.pixel_size) > 2048:
            raise ValueError("enlarged formula crop exceeds its pixel limit")
        if self.region != relative_region(parent, size, self.box):
            raise ValueError("formula crop disagrees with its source coordinates")


class FormulaWindow(EvidenceModel):
    page: int = Field(ge=1, le=10000)
    whole_id: str = Field(pattern=r"^u\d{4}$")
    panel_id: str = Field(pattern=r"^u\d{4}$")
    heading: str = Field(min_length=1, max_length=120)
    parent_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    views: tuple[FormulaView, FormulaView]
    full_list: bool = Field(default=False, exclude_if=lambda v: not v)


@dataclass(frozen=True)
class ListDifference:
    # Offsets enclose only the disputed source text inside one original math span.
    start: int
    end: int
    left_anchor: tuple
    right_anchor: tuple
    panel_start: int
    panel_stop: int
    original: tuple
    vocabulary: frozenset
    prefix: tuple
    suffix: tuple


# Only literal, shallow math lists. Escaped separators, prose and nested lists
# fall back to the existing full-panel reader.
_SEPARATOR = re.compile(r"[,，、;；]")
_MATH = re.compile(
    r"(?:\\(?:log|ln|sqrt|frac|left|right|cdot|times|quad|qquad)(?![A-Za-z])|\\[,!; ]|[A-Za-z0-9_^{}()!/+* .\-])+"
)
_SEEN_TERM = re.compile(r"[A-Za-z0-9]")


def literal(value):
    value = value.strip()
    if (
        not value
        or len(value) > 160
        or not _MATH.fullmatch(value)
        or not _SEEN_TERM.search(value)
    ):
        return None
    stack = []
    for ch in value:
        if ch in "{(":
            stack.append(ch)
        elif ch in "})" and (not stack or stack.pop() != {"}": "{", ")": "("}[ch]):
            return None
    items = panel._tex_terms(value)
    return items[0] if not stack and items and len(items) == 1 else None


def difference(whole, comparison, heading, *, split_spans=True):
    bounds = panel.formula_list_at(whole, heading)
    if not bounds:
        return None
    # Preserve the author's original wrappers, separators and surrounding text.
    # Only edit substrings when every term lies inside the same math span.
    span = panel._FORMULA.fullmatch(whole[slice(*bounds)])
    if not span or (split_spans and len(list(panel._FORMULA.finditer(whole[slice(*bounds)]))) > 1):
        if split_spans:
            return _split_span_difference(whole, comparison, heading, bounds)
        return None
    group = 1 if span[1] is not None else 2
    body = span[group]
    tokens = list(re.finditer(r"[^,，、;；]+", body))
    if len(tokens) != len(_SEPARATOR.findall(body)) + 1 or not 3 <= len(tokens) <= 96:
        return None
    left = [literal(m[0]) for m in tokens]
    if not all(left):
        return None
    # The panel may use separate math spans. Use the established alignment keys
    # only to locate a window; they are never evidence for changing source text.
    right = panel._items(comparison, explicit_tex_spacing=True)
    parts = [panel._items("$" + m[0] + "$", explicit_tex_spacing=True) for m in tokens]
    if any(len(part) != 1 for part in parts):
        return None
    keys = [part[0] for part in parts]
    ops = [
        op
        for op in SequenceMatcher(None, keys, right, autojunk=False).get_opcodes()
        if op[0] != "equal"
    ]
    if len(ops) != 1:
        return None
    _, a, b, c, d = ops[0]
    if not (
        0 < a < b < len(left) and 0 < c < d < len(right) and max(b - a, d - c) <= 3
    ):
        return None
    if any(keys.count(k) != 1 or right.count(k) != 1 for k in (keys[a - 1], keys[b])):
        return None
    offset = bounds[0] + span.start(group)
    first, last = tokens[a], tokens[b - 1]
    start = offset + first.start() + len(first[0]) - len(first[0].lstrip())
    end = offset + last.start() + len(last[0].rstrip())
    # A novel arrangement can recover a glyph in the wrong position. A novel
    # alphabet or operator outside both initial readings requires review.
    vocabulary = frozenset(
        panel._TEX_TOKEN.findall("".join(keys[a:b] + right[c:d]))
    ) | {"{", "}"}
    return ListDifference(
        start, end, left[a - 1], left[b], c, d, tuple(left[a:b]), vocabulary,
        tuple(right[:c - 1]), tuple(right[d + 1:]),
    )


def _split_span_difference(whole, comparison, heading, bounds):
    from backend.recognition.formula_items import _items
    alt = panel.formula_list_at(comparison, heading, display_math=True)
    if not alt:
        return None
    original, other = whole[slice(*bounds)], comparison[slice(*alt)]
    left, right = _items(original), _items(other)
    if not left or not right or len(left) != len(right):
        return None
    changed = [i for i, (a, b) in enumerate(zip(left, right)) if a.key != b.key]
    if len(changed) != 1 or not 0 < changed[0] < len(left)-1:
        return None
    i, = changed
    for j in (i-1, i+1):
        if any(sum(item.key == left[j].key for item in row) != 1 for row in (left, right)):
            return None
    def terms(item):
        return literal(original[item.start:item.end])
    anchors = terms(left[i-1]), terms(left[i+1])
    value = terms(left[i])
    alternate = literal(other[right[i].start:right[i].end])
    if not all((*anchors, value, alternate)):
        return None
    panel_keys = panel._items(other, explicit_tex_spacing=True)
    if len(panel_keys) != len(right):
        return None
    return ListDifference(bounds[0]+left[i].start, bounds[0]+left[i].end,
                          *anchors, i, i+1, (value,), frozenset((*value, *alternate, "{", "}")),
                          tuple(panel_keys[:i-1]), tuple(panel_keys[i+2:]))


def witnessed(text, change):
    # Capture only a complete, explicitly delimited window with both anchors.
    # The crop can end in a printed separator belonging to the following item.
    text = text.strip().rstrip(",，、;；.。").rstrip()
    match = panel._FORMULA.fullmatch(text)
    if not match:
        return None
    terms = [s.strip() for s in _SEPARATOR.split(match[1] or match[2])]
    keys = [literal(s) for s in terms]
    if not all(keys) or keys.count(change.left_anchor) != 1 or keys.count(change.right_anchor) != 1:
        return None
    left, right = keys.index(change.left_anchor), keys.index(change.right_anchor)
    widths = len(change.original), change.panel_stop - change.panel_start
    if not min(widths) <= right - left - 1 <= max(widths):
        return None

    # A complete row may include more than the two bounding anchors. Its
    # extra terms must occupy the same consecutive positions in the panel.
    context = panel._items("$" + ",".join(terms) + "$", explicit_tex_spacing=True)
    if len(context) != len(terms):
        return None
    if left and tuple(context[:left]) != change.prefix[-left:]:
        return None
    tail = tuple(context[right + 1:])
    if tail != change.suffix[:len(tail)]:
        return None
    disputed = keys[left + 1:right]
    if any(not set(key).issubset(change.vocabulary) for key in disputed):
        return None
    return tuple(disputed), ", ".join(terms[left + 1:right])


def _bands(bits):
    for active, pixels in itertools.groupby(enumerate(bits), key=lambda p: bool(p[1])):
        if active:
            indexes = [i for i, _ in pixels]
            yield indexes[0], indexes[-1] + 1


def encode_crop(image, box, zoom=1):
    from PIL import Image
    crop = image.crop(box)
    if zoom > 1:
        size = (crop.width * zoom, crop.height * zoom)
        if max(size) > 2048:
            raise ValueError("enlarged formula crop exceeds its pixel limit")
        crop = crop.resize(size, Image.Resampling.LANCZOS)
    output = BytesIO()
    crop.save(output, format="PNG")
    return output.getvalue()


def relative_region(parent, size, box):
    width, height = size
    return NormalizedRegionV1(
        x0=parent.x0 + (parent.x1 - parent.x0) * box[0] / width,
        y0=parent.y0 + (parent.y1 - parent.y0) * box[1] / height,
        x1=parent.x0 + (parent.x1 - parent.x0) * box[2] / width,
        y1=parent.y0 + (parent.y1 - parent.y0) * box[3] / height,
    )


def source_view(image, parent, box, *, zoom=1):
    data = encode_crop(image, box, zoom)
    return FormulaView(
        box=box,
        region=relative_region(parent, image.size, box),
        sha256=hashlib.sha256(data).hexdigest(),
        size=len(data), zoom=zoom,
    )


def list_window(whole, other, png):
    """Two complete source views; the second removes only verified blank margin."""
    from PIL import Image
    from backend.recognition.formula_items import _items

    text, alternative = whole.candidate.text, other.candidate.text
    heading = panel.conflicting_heading(text, alternative, display_math=True)
    if not heading:
        return None
    leaves = []
    for read in (text, alternative):
        bounds = panel.formula_list_at(read, heading, display_math=True)
        if not bounds:
            return None
        leaves.append(_items(read[slice(*bounds)]))
    if not all(leaves) or len(leaves[0]) != len(leaves[1]):
        return None
    with Image.open(BytesIO(png)) as im:
        if im.width > 2048 or im.height > 768:
            return None
        # Keep every nonwhite glyph, including faint ink; if a scanner border
        # fills the image there is no independently bounded second view.
        ink = im.convert("L").point(lambda p: 255 if p < 245 else 0).getbbox()
        if not ink:
            return None
        full = (0, 0, im.width, im.height)
        box = (max(0, ink[0]-2), max(0, ink[1]-2), min(im.width, ink[2]+2), min(im.height, ink[3]+2))
        if box == full:
            return None
        return FormulaWindow(page=other.page_numbers[0], whole_id=whole.unit_id, panel_id=other.unit_id,
            heading=heading, parent_sha256=other.payload_sha256, full_list=True,
            views=(source_view(im, other.region, full), source_view(im, other.region, box)))


def make_window(whole, other, png, *, split_spans=False):
    from PIL import Image
    import numpy as np

    heading = panel.conflicting_heading(whole.candidate.text, other.candidate.text)
    if not heading:
        return None
    change = difference(whole.candidate.text, other.candidate.text, heading, split_spans=split_spans)
    if not change:
        return None
    lines = [s for s in other.candidate.text.splitlines() if s.strip()]
    if not 2 <= len(lines) <= 8:
        return None
    with Image.open(BytesIO(png)) as image:
        if image.width > 2048 or image.height > 768:
            return None
        ink = np.asarray(image.convert("L")) < 128
        rows = [(a, b) for a, b in _bands(ink.sum(axis=1) >= 4) if b - a >= 3]
        if len(rows) != len(lines):
            return None
        offset = 0
        for line, (top, bottom) in zip(lines, rows):
            n = (
                len(panel._items(line, explicit_tex_spacing=True))
                if panel._FORMULA.search(line)
                else 0
            )
            if offset <= change.panel_start - 1 and change.panel_stop < offset + n:
                break
            offset += n
        else:
            return None
        columns = ink[top:bottom].any(axis=0)
        xs = np.flatnonzero(columns)
        x0, x1 = int(xs[0]), int(xs[-1]) + 1
        gutters = [
            (a + b) // 2
            for a, b in _bands(~columns)
            if x0 < a < b < x1 and b - a >= (bottom - top) / 2
        ]

        if len(gutters) == n - 1:
            boundaries = [x0, *gutters, x1]
            start = boundaries[change.panel_start - 1 - offset]
            end = boundaries[change.panel_stop + 1 - offset]
        else:
            # The complete row keeps both anchors without assuming that terms
            # (or the blanks between them) have equal widths.
            start, end = x0, x1
        views = []
        # Distinct crops of the same original raster, with the same text anchors.
        # Do not reveal either prior reading to either source-image witness.
        row_index = rows.index((top, bottom))
        roof = rows[row_index - 1][1] if row_index else 0
        floor = rows[row_index + 1][0] if row_index + 1 < len(rows) else image.height
        r = other.region
        for pad in (max(2, (bottom - top) // 6), max(4, (bottom - top) // 2)):
            box = (
                max(0, start - pad) if start == x0 else start,
                max(roof, top - pad),
                min(image.width, end + pad) if end == x1 else end,
                min(floor, bottom + pad),
            )
            long_edge = max(box[2] - box[0], box[3] - box[1])
            zoom = max(1, min(3, 2048 // long_edge))
            views.append(source_view(image, r, box, zoom=zoom))
        if views[0].region == views[1].region:
            return None
        return FormulaWindow(
            page=other.page_numbers[0],
            whole_id=whole.unit_id,
            panel_id=other.unit_id,
            heading=heading,
            parent_sha256=other.payload_sha256,
            views=tuple(views),
        )
