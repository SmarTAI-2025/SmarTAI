"""Confirm individual disputed printed list entries with a fresh, source-bound reading."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re

from backend.recognition import formula_panel as panel
from backend.recognition.formula_focus import literal

# Only equivalent TeX spellings for a single simple argument are recognized.
# In particular, do not simplify, commute, multiply, or rewrite exponents.
_PARTS = re.compile(r"\\[a-zA-Z]+|\\.|[^,，、;；\\]|[,，、;；]", re.S)
_SEPARATORS = {",", "，", "、", ";", "；"}
_LAYOUT = re.compile(r"^(?:\s|\\(?:quad|qquad)(?![a-zA-Z])|\\[,;! ])*")


@dataclass(frozen=True)
class Item:
    start: int
    end: int
    key: str


def _item(body, start, stop):
    raw = body[start:stop]
    start += _LAYOUT.match(raw).end()
    end = stop - (len(raw) - len(raw.rstrip()))
    if start >= end:
        return None
    tokens = literal(body[start:end])
    if not tokens:
        return None
    # Separating tokens before filtering layout avoids turning "\\log n" into "\\logn".
    # Preserve control-word boundaries in the resulting comparison key.
    compact = "".join(
        t + (" " if t.startswith("\\") and t[-1:].isalpha() else "") for t in tokens
    )
    compact = re.sub(r"\\(?:left|right) (?=[()])", "", compact)
    compact = re.sub(r"\\sqrt \{([a-zA-Z0-9])\}", r"\\sqrt \1", compact)
    # A stacked fraction equals the slash spelling only when it occupies the
    # entire item or a parenthesized operand; never erase grouping in a product.
    return Item(start, end, _fraction_key(compact))


def _fraction_key(text):
    # Tags represent control words, not plain text that resembles those words.
    text = text.replace("\\frac ", "\\frac").replace("\\log ", "\\log:")
    atom = r"(?:[a-zA-Z]|[0-9]+|\\log:(?:[_^][a-zA-Z0-9]){0,2}(?:[a-zA-Z]|[0-9]+))"
    fraction = r"\\frac\{(" + atom + r")\}\{(" + atom + r")\}"
    match = re.fullmatch(fraction, text)
    if match:
        return match[1] + "/" + match[2]
    return re.sub(r"(?<=\()" + fraction + r"(?=\))", r"\1/\2", text)


def _items(text, *, allow_unreadable=False):
    matches = list(panel._FORMULA.finditer(panel.display_math_view(text)))
    if (
        not matches
        or text[: matches[0].start()].strip()
        or text[matches[-1].end() :].strip() not in {"", ".", "。"}
    ):
        return None
    items = []
    ends_with_separator = False
    for index, match in enumerate(matches):
        wrapper = match[0]
        if wrapper.startswith("$"):
            opens = len(wrapper) - len(wrapper.lstrip("$"))
            closes = len(wrapper) - len(wrapper.rstrip("$"))
            if opens not in {1, 2} or opens != closes:
                return None
        group = 1 if match[1] is not None else 2
        body = match[group]
        if index:
            gap = text[matches[index - 1].end() : match.start()].strip()
            if not (
                (gap in _SEPARATORS and not ends_with_separator)
                or (not gap and ends_with_separator)
            ):
                return None
        # Some readers put the final full stop inside the last pair of delimiters.
        if index == len(matches) - 1:
            body = re.sub(r"[.。]\s*$", "", body)
        boundaries = [m.start() for m in _PARTS.finditer(body) if m[0] in _SEPARATORS]
        ends_with_separator = bool(
            boundaries and not body[boundaries[-1] + 1 :].strip()
        )
        start = 0
        for end in [*boundaries, len(body)]:
            if end == len(body) and ends_with_separator:
                break
            item = _item(body, start, end)
            if not item:
                if not allow_unreadable:
                    return None
                # Preserve the position without treating unreadable ink as a candidate.
                item = Item(start, end, "")
            offset = match.start(group)
            items.append(Item(offset + item.start, offset + item.end, item.key))
            start = end + 1
    return items if 3 <= len(items) <= 96 else None


@dataclass(frozen=True)
class Confirmation:
    final_text: str
    confirmed: tuple[int, ...]
    pending: tuple[int, ...]
    needs_witness: tuple[int, ...]


def containing_list_read(batch, page_number, region, used_hashes, before, heading):
    """Return one attributed list from a different crop of the same page."""
    from backend.recognition.math_regions import successful
    from backend.recognition.models import NormalizedRegionV1
    bounds = panel.formula_list_at(before, heading, display_math=True)
    original = _items(before[slice(*bounds)]) if bounds else None
    if not original:
        return None
    eligible = []
    for unit in batch.units:
        box = unit.region
        if (unit.page_numbers != [page_number] or unit.input_mode != "page_image"
                or box in (region, NormalizedRegionV1()) or unit.payload_sha256 in used_hashes
                or unit.submission_may_exist or not successful(unit.candidate)
                or not (box.x0 <= region.x0 < region.x1 <= box.x1 and box.y0 <= region.y0 < region.y1 <= box.y1)):
            continue
        text = unit.candidate.text
        bounds = panel.formula_list_at(text, heading, display_math=True, adjacent_to_heading=True)
        if not bounds:
            continue
        reading = re.sub(r"\\displaystyle(?=\s)", "", text[slice(*bounds)])
        items = _items(reading)
        if items and len(items) == len(original) and 3 * sum(
            a.key == b.key for a, b in zip(items, original)
        ) >= 2 * len(items):
            eligible.append(reading)
    return eligible[0] if len(eligible) == 1 else None


def combine_confirmations(before, comparison, heading, first, independent):
    """Keep settled source slices and use a fresh bounded view for open items."""
    previous = reconcile(before, comparison, heading, first, independent)
    following = reconcile(before, comparison, heading, independent, disputed=previous.pending if previous else ())
    return merge_confirmations(previous, following, heading)


def merge_confirmations(previous, following, heading):
    if not following or not following.confirmed:
        return previous
    if not previous or not previous.confirmed:
        return following
    missing = set(previous.pending) & set(following.confirmed)
    if not missing:
        return previous
    old_bounds = panel.formula_list_at(previous.final_text, heading, display_math=True)
    new_bounds = panel.formula_list_at(following.final_text, heading, display_math=True)
    old = previous.final_text[slice(*old_bounds)]
    new = following.final_text[slice(*new_bounds)]
    old_items, new_items = _items(old), _items(new)
    for index in sorted(missing, reverse=True):
        a, b = old_items[index - 1], new_items[index - 1]
        old = old[:a.start] + new[b.start:b.end] + old[a.end:]
    return Confirmation(previous.final_text[:old_bounds[0]] + old + previous.final_text[old_bounds[1]:],
                        tuple(sorted(set(previous.confirmed) | missing)),
                        tuple(sorted(set(previous.pending) - missing)), ())


def reconcile(before, comparison, heading, observed, independent=None, *, disputed=()):
    bounds = panel.formula_list_at(before, heading, display_math=True)
    alternative = panel.formula_list_at(comparison, heading, display_math=True)
    if not bounds or not alternative:
        return None
    source = before[slice(*bounds)]
    crop = comparison[slice(*alternative)]
    reads = [_items(s) for s in (source, crop, observed)]
    if not all(reads) or len({len(read) for read in reads}) != 1:
        return None
    original, local, witness = reads
    fourth = _items(independent) if independent else None
    if fourth is not None and len(fourth) != len(original):
        fourth = None
    keys = [[item.key for item in read] for read in reads]
    counts = [Counter(row) for row in keys]
    positions = list(zip(*keys))
    if fourth and 3 * sum(
        item.key == c for item, (_, _, c) in zip(fourth, positions)
    ) < 2 * len(positions):
        fourth = None
    stable = {
        i
        for i, (a, b, c) in enumerate(positions)
        if a == b == c and all(count[a] == 1 for count in counts)
    }
    aligned = len(stable) >= 2 and 3 * sum(
        a == b == c for a, b, c in positions
    ) >= 2 * len(positions)
    edits, confirmed, pending, needs_witness = [], [], [], []
    for i, (a, b, c) in enumerate(positions):
        if a == b == c and i + 1 not in disputed:
            continue
        # Interior positions need stable immediate neighbours. At a list edge,
        # require two consecutive unique anchors on the one available side.
        neighbours = (
            {1, 2}
            if i == 0
            else {i - 1, i - 2} if i == len(positions) - 1 else {i - 1, i + 1}
        )
        if (
            not aligned
            or not neighbours <= stable
            or any(
                count[key] > int(row[i] == key)
                for key in {a, b, c}
                for row, count in zip(keys, counts)
            )
        ):
            pending.append(i + 1)
            continue
        item = local[i]
        replacement = crop[item.start : item.end]
        if c not in {a, b}:
            # A genuinely new arrangement requires a fourth independent image
            # observation. An unobserved alphabet or operator still needs review.
            alphabet = set(panel._TEX_TOKEN.findall(a)) | set(
                panel._TEX_TOKEN.findall(b)
            )
            if not set(panel._TEX_TOKEN.findall(c)) <= alphabet:
                pending.append(i + 1)
                continue
            needs_witness.append(i + 1)
            if (
                not fourth
                or fourth[i].key != c
                or any(fourth[j].key != keys[0][j] for j in neighbours)
                or any(
                    sum(t.key == key for t in fourth) != 1
                    for key in {c, *(keys[0][j] for j in neighbours)}
                )
            ):
                pending.append(i + 1)
                continue
            item = witness[i]
            replacement = observed[item.start : item.end]
        confirmed.append(i + 1)
        if c != a:
            edits.append((original[i].start, original[i].end, replacement))
    for start, end, replacement in reversed(edits):
        source = source[:start] + replacement + source[end:]
    return Confirmation(
        before[: bounds[0]] + source + before[bounds[1] :],
        tuple(confirmed),
        tuple(pending),
        tuple(needs_witness),
    )


def _review_reading(text):
    """An unclosed math span can identify a disagreement, never authorize a correction."""
    items = _items(text, allow_unreadable=True)
    if items:
        return items
    for opening, closing in (("$$", "$$"), ("$", "$"), (r"\(", r"\)"), (r"\[", r"\]")):
        if not text.startswith(opening):
            continue
        body = text[len(opening):]
        if "$" in body or re.search(r"\\[()\[\]]", body):
            return None
        # Drop the unfinished last term. Every retained term ends at an
        # observed separator, and still has to match unique neighbour anchors.
        separators = [m.start() for m in _PARTS.finditer(body) if m[0] in _SEPARATORS]
        if separators:
            return _items(opening + body[:separators[-1]] + closing, allow_unreadable=True)
        break
    return None


def disputed_rereads(before, comparison, heading, first, second, final_text):
    """Locate contradictory rereads and retain the original slice at each open item."""
    from backend.recognition.models import PrintedFormulaDispute

    bounds = [panel.formula_list_at(t, heading, display_math=True) for t in (before, comparison, final_text)]
    if not all(bounds):
        return None
    original, alternate, final = [t[slice(*b)] for t, b in zip((before, comparison, final_text), bounds)]
    rows = [_items(original), _items(alternate), _items(final), _review_reading(first), _review_reading(second)]
    if not all(rows) or len({len(row) for row in rows[:3]}) != 1:
        return None
    keys = [[item.key for item in row] for row in rows]
    # Look up anchors by identity, even when another pair of terms was joined.
    unique = []
    for row in keys:
        counts = Counter(row)
        unique.append({key: j for j, key in enumerate(row) if counts[key] == 1})
    disputes = []
    for i, (a, b) in enumerate(zip(keys[0], keys[1])):
        if a == b:
            continue
        # At either boundary two consecutive anchors on the same side are required.
        offsets = (1, 2) if i == 0 else (-2, -1) if i == len(keys[0]) - 1 else (-1, 1)
        left, right = (keys[0][i + k] for k in offsets)
        positions = []
        for row, anchors in zip(rows, unique):
            if left not in anchors:
                break
            j = anchors[left] - offsets[0]
            if not 0 <= j < len(row) or anchors.get(right) != j + offsets[1]:
                break
            positions.append(j)
        if len(positions) != len(rows) or positions[:3] != [i, i, i]:
            continue
        u, v = (row[j] for row, j in zip(rows[3:], positions[3:]))
        if u.key and v.key and u.key != v.key:
            readings = (first[u.start:u.end], second[v.start:v.end])
            disputes.append(PrintedFormulaDispute(position=i + 1, readings=readings))
    if not disputes:
        return None
    for item in reversed(disputes):
        i = item.position - 1
        old, current = rows[0][i], rows[2][i]
        final = final[:current.start] + original[old.start:old.end] + final[current.end:]
    start, end = bounds[2]
    return final_text[:start] + final + final_text[end:], disputes
