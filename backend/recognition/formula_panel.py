"""Locate an independent crop in a printed question and compare its formula list."""

import re
import unicodedata
from difflib import SequenceMatcher

PRINTED_FORMULA_POLICY = "printed-formula-panels-v5"
ITEM_CONFIRMATION_POLICY = "source-math-regions-v2"
LOCAL_EVIDENCE_POLICY = "source-math-regions-v4"
PRINTED_DISPUTE_POLICY = "printed-list-disputes-v1"
SPLIT_SPAN_POLICIES = {"source-math-regions-v3", LOCAL_EVIDENCE_POLICY, PRINTED_DISPUTE_POLICY}
ITEM_CONFIRMATION_POLICIES = {ITEM_CONFIRMATION_POLICY, *SPLIT_SPAN_POLICIES}
MATH_REGION_POLICIES = {"source-math-regions-v1", *ITEM_CONFIRMATION_POLICIES}
TEX_TOKEN_POLICIES = {"printed-formula-panels-v4", PRINTED_FORMULA_POLICY, *MATH_REGION_POLICIES}
SOURCE_PANEL_RECHECK_POLICIES = {"printed-formula-panels-v3", *TEX_TOKEN_POLICIES}

_HEADING = re.compile(
    r"(?m)^[ \t#*$]*(\d+(?:[ \t]*[.．][ \t]*\d+)+)(?=[①-⑳\s.:：、$（(])"
)
_FORMULA = re.compile(r"\$+([^$]+?)\$+|\\\((.*?)\\\)", re.S)


def _sections(text):
    matches = list(_HEADING.finditer(text))
    for index, item in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        yield re.sub(r"\s+", "", item[1]).replace("．", "."), text[item.end() : end]


_TEX_TOKEN = re.compile(r"\\[a-zA-Z]+|\\[ \t]+|\\[^\n]|.", re.S)
_TEX_LAYOUT = {r"\,", r"\;", r"\!", r"\quad", r"\qquad"}


_TEXT_MODE = re.compile(r"\\(?:text[a-zA-Z]*|operatorname|mbox|hbox|makebox|fbox|framebox)")


def _tex_terms(segment, *, split_lines=False):
    """Tokenize control words before discarding layout or splitting list punctuation."""
    terms, term = [], []
    text_depth = 0
    for token in _TEX_TOKEN.findall(segment):
        if text_depth:
            term.append(token)
            text_depth += (token == "{") - (token == "}")
            continue
        if token == "{":
            command = term[-1] if term else ""
            if command == "*" and len(term) >= 2:
                command = term[-2]
            if _TEXT_MODE.fullmatch(command):
                text_depth = 1

        if token in {",", "，", "、", ";", "；"} or (split_lines and token == "\n"):
            if term:
                terms.append(tuple(term))
                term = []
        elif token.isspace() or token in _TEX_LAYOUT or (token.startswith("\\") and token[1:].isspace()):
            continue
        elif (token == "}" and len(term) >= 3 and term[-3] in {"_", "^"} and term[-2] == "{"
              and re.fullmatch("[a-zA-Z0-9]", term[-1])):
            del term[-2]  # A singleton script atom keeps the same token boundary.
        else:
            term.append(token)
    if text_depth:
        return None
    if term:
        terms.append(tuple(term))
    return terms


def _alignment_term(tokens):
    """Render a comparison key while keeping a control word apart from a letter argument."""
    parts = []
    for token in tokens:
        if token in {r"\left", r"\right", r"\times", r"\cdot", "*"}:
            continue
        if parts and re.fullmatch(r"\\[a-zA-Z]+", parts[-1]) and re.fullmatch("[a-zA-Z]", token):
            parts.append(" ")
        parts.append(token)
    return "".join(parts)


def _items(text, *, explicit_tex_spacing=False):
    fragments = [match[1] or match[2] for match in _FORMULA.finditer(text)]
    if not fragments:
        fragments = (
            [text.split("：")[-1].split(":")[-1]]
            if ":" in text or "：" in text
            else [text]
        )
    result = []
    for segment in fragments:
        if explicit_tex_spacing:
            terms = _tex_terms(unicodedata.normalize("NFKC", segment), split_lines=True)
            values = (_alignment_term(term) for term in terms or ())
        else:
            values = (
                re.sub(r"\\(?:times|cdot)|\*", "", re.sub(r"\s+|\\(?:left|right|quad|qquad|[,;!])", "",
                                                        unicodedata.normalize("NFKC", item)))
                for item in re.split(r"[,，、;；\n]", segment)
            )
        for value in values:
            value = re.sub(r"\{([a-zA-Z0-9])\}", r"\1", value)
            value = value.strip("。.$")
            if value and re.search(r"[a-zA-Z0-9]", value):
                result.append(value)
    return result


def _scripts(item):
    atom = r"(\\?log|[a-z0-9)])([_^])(?:\{([^{}]+)\}|\(([^()]+)\)|(\\[A-Za-z]+|[a-zA-Z0-9]))"
    return [
        (op.lstrip("\\"), sign, braced or parens or bare)
        for op, sign, braced, parens, bare in re.findall(atom, item)
    ]


_SCRIPT = re.compile(r"([_^])(?:\{([^{}]+)\}|\(([^()]+)\)|(\\[A-Za-z]+|[a-zA-Z0-9]))")
_ATOM_WITH_SCRIPTS = re.compile(r"(\\[A-Za-z]+|[a-zA-Z0-9)])((?:%s)+)" % _SCRIPT.pattern)


def _script_layout(item):
    """Separate scripts from their baseline atom, keeping repeated atoms in order."""
    scripts = []
    removed = 0

    def baseline(match):
        nonlocal removed
        values = {}
        for sign, braced, parens, bare in _SCRIPT.findall(match[2]):
            if sign in values:
                return match[0]
            values[sign] = braced or parens or bare
        scripts.append((match.start() - removed, match[1], values))
        removed += len(match[2])
        return match[1]

    return _ATOM_WITH_SCRIPTS.sub(baseline, item), scripts


def _changed_math(a, b, compare_layout):
    if compare_layout:
        left, right = _script_layout(a), _script_layout(b)
        if left[0] == right[0]:
            return left[1] != right[1]
        if left[1] and left[1] == right[1] and len(left[0]) == len(right[0]):
            # A script can agree while the baseline argument immediately after
            # it differs. Keep presentation-only changes such as parentheses out.
            adjacent = {offset + len(atom) for offset, atom, _ in left[1]}
            changed = [i for i, (x, y) in enumerate(zip(left[0], right[0])) if x != y]
            if all(i in adjacent and left[0][i].isalnum() and right[0][i].isalnum() for i in changed):
                return True
    return (any(op == other and sign == sign2 and value != value2
                for (op, sign, value), (other, sign2, value2) in zip(_scripts(a), _scripts(b)))
            or (a.count("log") != b.count("log") and "log" in a and "log" in b))


def _difference(whole, panel, compare_layout, explicit_tex_spacing):
    left = _items(whole, explicit_tex_spacing=explicit_tex_spacing)
    right = _items(panel, explicit_tex_spacing=explicit_tex_spacing)
    if min(len(left), len(right)) < 3:
        return False
    if len(left) != len(right):
        # Only assert a dropped/inserted expression when the complete shorter
        # list is embedded between shared first and last mathematical anchors.
        short, long = sorted([left, right], key=len)
        if short[0] != long[0] or short[-1] != long[-1]:
            return False
        remaining = iter(long)
        if all(any(term == candidate for candidate in remaining) for term in short):
            return True
        # A fused or missing term must not shift every comparison that follows.
        # Require extensive unchanged context and a separate mathematical
        # discrepancy, not just different segmentation of the same notation.
        if len(long) > 128:
            return False
        alignment = SequenceMatcher(None, short, long, autojunk=False)
        equal = sum(block.size for block in alignment.get_matching_blocks())
        if equal < 4 or 3 * equal < 2 * len(long):
            return False
        return any(tag == "replace" and max(i2 - i1, j2 - j1) <= 3
                   and _changed_math("".join(short[i1:i2]), "".join(long[j1:j2]), compare_layout)
                   for tag, i1, i2, j1, j2 in alignment.get_opcodes())
    anchors = sum(a == b for a, b in zip(left, right))
    if anchors < 2 or anchors * 3 < len(right):
        return False
    for a, b in zip(left, right):
        if a == b:
            continue
        if _changed_math(a, b, compare_layout):
            return True
    return False


def display_math_view(text):
    """Equivalent-width delimiters for parsing only; source byte slices stay unchanged."""
    return text.replace(r"\[", r"\(").replace(r"\]", r"\)")


def conflicting_heading(whole, panel, *, compare_layout=True, explicit_tex_spacing=True, display_math=False):
    if display_math:
        whole, panel = display_math_view(whole), display_math_view(panel)
    cropped = list(_sections(panel))
    if len(cropped) > 1:
        return None
    label, excerpt = cropped[0] if cropped else (None, panel)
    sources = [
        (heading, text)
        for heading, text in _sections(whole)
        if not label or heading == label
    ]
    conflicts = [heading for heading, text in sources if _difference(text, excerpt, compare_layout, compare_layout and explicit_tex_spacing)]
    return (
        conflicts[0]
        if len(conflicts) == 1
        and len([h for h, _ in sources if h == conflicts[0]]) == 1
        else None
    )


def isolated_formula_update(before, after, headings):
    """Permit a source-image correction only within the uniquely located questions."""
    left, right = list(_sections(before)), list(_sections(after))
    if not left or [label for label, _ in left] != [label for label, _ in right]:
        return False
    labels = [label for label, _ in left]
    if any(labels.count(label) != 1 for label in headings):
        return False
    before_heading, after_heading = _HEADING.search(before), _HEADING.search(after)
    if before[:before_heading.start()] != after[:after_heading.start()]:
        return False
    # Whitespace can carry meaning in neighbouring code questions.
    return all(label in headings or old == new
               for (label, old), (_, new) in zip(left, right))


# A local recheck can only replace a contiguous list of delimited expressions.
# Prose, subquestion labels, and code outside that interval stay byte-for-byte intact.
_LIST_GAP = re.compile(r"[\s,，、;；.。]*")
_LIST_TERM = re.compile(r"[,，、;；]")


def _formula_interval(section):
    matches = list(_FORMULA.finditer(section))
    if not matches or any(not _LIST_GAP.fullmatch(section[a.end():b.start()])
                          for a, b in zip(matches, matches[1:])):
        return None
    return matches[0].start(), matches[-1].end()


def formula_list_at(text, heading, *, display_math=False, adjacent_to_heading=False):
    if display_math:
        text = display_math_view(text)
    matches = list(_HEADING.finditer(text))
    sections = [(item.end(), matches[i + 1].start() if i + 1 < len(matches) else len(text))
                for i, item in enumerate(matches)
                if re.sub(r"\s+", "", item[1]).replace("．", ".") == heading]
    if len(sections) != 1:
        return None
    start, end = sections[0]
    interval = _formula_interval(text[start:end])
    if interval is None:
        return None
    if adjacent_to_heading:
        # Wider crops can include an unrecognised subheading between the
        # question label and the list. Require an uninterrupted attribution.
        lead = text[start : start + interval[0]]
        if any(line.strip() for line in lead.splitlines()[1:]):
            return None
    return start + interval[0], start + interval[1]


def _literal_terms(text, *, tex_tokens):
    """Ignore only math presentation spacing and singleton script braces."""
    bounds = _formula_interval(text)
    if not bounds or text[:bounds[0]].strip() or text[bounds[1]:].strip() not in {"", ".", "。"}:
        return []
    terms = []
    previous = None
    for match in _FORMULA.finditer(text):
        if previous is not None:
            gap = text[previous.end():match.start()].strip()
            left = (previous[1] or previous[2]).rstrip()
            right = (match[1] or match[2]).lstrip()
            if not (_LIST_TERM.fullmatch(gap) or not gap and (
                    _LIST_TERM.fullmatch(left[-1:]) or _LIST_TERM.fullmatch(right[:1]))):
                # Adjacent math spans may be multiplication or separate sentences.
                return []
        previous = match
        if tex_tokens:
            parsed = _tex_terms(match[1] or match[2])
            if parsed is None:
                return []
            terms.extend(parsed)
            continue
        for term in _LIST_TERM.split(match[1] or match[2]):
            token = re.sub(r"\\[ ,!;]|\s", "", term)
            token = re.sub(r"([_^])\{([a-zA-Z0-9])\}", r"\1\2", token)
            if token:
                terms.append(token)
    return terms if len(terms) >= 3 else []


def confirmed_formula_list(before, comparison, heading, observed, *, tex_tokens=True):
    """Adopt only a source candidate independently reproduced by the fresh image read."""
    first, second = formula_list_at(before, heading), formula_list_at(comparison, heading)
    witnessed = _literal_terms(observed, tex_tokens=tex_tokens)
    if not first or not second or not witnessed:
        return None
    original = before[slice(*first)]
    alternative = comparison[slice(*second)]
    if witnessed == _literal_terms(original, tex_tokens=tex_tokens):
        return before
    if witnessed == _literal_terms(alternative, tex_tokens=tex_tokens):
        return before[:first[0]] + alternative + before[first[1]:]
    return None
