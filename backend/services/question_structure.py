"""Major-question structure and rubric invariants.

One :class:`AssignmentQuestionRecord` is one scored major question.  Markers
such as ``(a)`` and ``(2)`` are descriptive structure inside that record; they
never receive their own q_id, maximum score, generation job, or grading row.

The helpers in this module are deliberately deterministic.  Model output is
normalised before score policy is applied, and explicit point allocations in a
rubric are validated with :class:`~decimal.Decimal` before a write is allowed.
"""
from __future__ import annotations

import copy
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.tools.problem_dedup import normalize_stem


class MajorQuestionSubpartV1(BaseModel):
    """Non-scoring metadata for one labelled part inside a major question."""

    model_config = ConfigDict(extra="forbid")

    subpart_id: str = Field(pattern=r"^sp[1-9][0-9]*$")
    label: str = Field(min_length=1, max_length=32)
    order: int = Field(ge=0)
    stem: str = ""
    type_hint: str | None = Field(default=None, max_length=64)
    source_span_ids: list[str] = Field(default_factory=list, max_length=50)


class MajorQuestionStructureV1(BaseModel):
    """Versioned metadata attached to exactly one scored question record."""

    model_config = ConfigDict(extra="forbid")

    contract_version: Literal[1] = 1
    scoring_unit: Literal["major_question"] = "major_question"
    major_number: str = Field(default="", max_length=64)
    major_order: int = Field(ge=0)
    shared_stem: str = ""
    subparts: list[MajorQuestionSubpartV1] = Field(default_factory=list, max_length=100)
    # High-water mark, so removing a part never gives its identity to a new one.
    next_subpart_index: int = Field(default=1, ge=1)
    structure_source: Literal[
        "deterministic", "bounded_repair", "legacy_single_question"
    ] = "deterministic"
    review_status: Literal["confirmed", "needs_review"] = "confirmed"

    @model_validator(mode="after")
    def _unique_order_and_labels(self):
        orders = [part.order for part in self.subparts]
        labels = [_normalize_label(part.label) for part in self.subparts]
        ids = [part.subpart_id for part in self.subparts]
        if len(ids) != len(set(ids)):
            raise ValueError("subpart identities must be unique")
        if orders != list(range(len(self.subparts))):
            raise ValueError("subpart orders must be contiguous from zero")
        if len(labels) != len(set(labels)):
            raise ValueError("subpart labels must be unique")
        return self


class RubricPointItemV1(BaseModel):
    """One explicit subpart allocation parsed from teacher-visible rubric text."""

    model_config = ConfigDict(extra="forbid")

    subpart_id: str = Field(pattern=r"^sp[1-9][0-9]*$")
    label: str
    points: str = Field(pattern=r"^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?$")


class RubricPointSummaryV1(BaseModel):
    """Derived, non-authoritative summary used by API and frontend validation."""

    model_config = ConfigDict(extra="forbid")

    contract_version: Literal[1] = 1
    has_explicit_subpart_points: bool = False
    items: list[RubricPointItemV1] = Field(default_factory=list)
    total_points: str | None = None
    major_max_score: str
    is_valid: bool = True
    issue_code: Literal[
        "rubric_subpart_points_incomplete",
        "rubric_subpart_points_duplicate",
        "rubric_subpart_points_mismatch",
    ] | None = None


class QuestionRubricValidationError(ValueError):
    """Stable validation failure for an explicit, inconsistent rubric."""

    def __init__(self, summary: RubricPointSummaryV1):
        self.summary = summary
        super().__init__(summary.issue_code or "rubric_subpart_points_invalid")


def validate_generated_math_rubric_percentages(
    criterion: str, *, question_type: str, has_subparts: bool,
) -> None:
    """Check a newly generated, simple additive percentage allocation.

    This is not a new editor/teacher validation gate. Existing teacher text,
    conditional routes, deduction policies and nested subpart allocations are
    interpreted by the question-scoped grading plan instead of being flattened
    into one arbitrary percentage total.
    """
    if has_subparts or question_type.strip().casefold() not in {
        "计算题", "推理题", "概念题",
        "calculation", "reasoning", "concept",
    }:
        return
    text = unicodedata.normalize("NFKC", criterion)
    if re.search(
        r"扣|最低|保底|封顶|最多|最高|上限|误差|精度|容差|若|如果|否则|或|"
        r"\b(?:deduct|minimum|floor|cap|maximum|tolerance|precision|if|otherwise|or)\b",
        text, re.I,
    ):
        return
    if re.search(r"\([^)]*%[^)]*\)", text):
        return  # Nested weights are not another top-level allocation.
    text = re.sub(r"(?:总计|合计|总共|\btotal)\s*[:：]?\s*100\s*%", "", text, flags=re.I)
    if re.search(r"[-−]\s*\d+(?:\.\d+)?\s*%", text):
        raise ValueError("generated_math_rubric_percentage_mismatch")
    allocations = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)\s*%", text)
    if allocations and sum(map(Decimal, allocations), Decimal(0)) != Decimal(100):
        raise ValueError("generated_math_rubric_percentage_mismatch")


_PAREN_LABEL_RE = re.compile(
    r"(?P<label>[（(](?:[0-9]{1,2}|[A-Za-z]|[ivxIVX]{1,6})[)）])"
)
_PURE_LABEL_RE = re.compile(
    r"^\s*(?P<label>[（(](?:[0-9]{1,2}|[A-Za-z]|[ivxIVX]{1,6})[)）])"
    r"\s*[.、:：-]?\s*$"
)
_COMPOSITE_NUMBER_RE = re.compile(
    r"^\s*(?P<parent>.+?)\s*(?P<label>[（(](?:[0-9]{1,2}|[A-Za-z]|[ivxIVX]{1,6})[)）])"
    r"\s*[.、:：-]?\s*$"
)
_POINT_TOKEN = r"(?P<points>(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?)\s*(?:分|points?|pts?)"


# Only isolated allocations and boundary annotations are safe for local
# rebudgeting. Leave ordinary prose and more complex policies to the model.
_PART_SCORE = re.compile(
    r"(?:(?P<open>[(（\[【])\s*|^)(?P<points>\d{1,5}(?:\.\d{1,2})?)\s*"
    r"(?:分|(?:points?|marks?|pts?)\.?)(?(open)\s*(?P<close>[)）\]】])|(?=$|[\r\n]))", re.I,
)


def printed_part_score(text: str) -> re.Match | None:
    matches = [m for m in _PART_SCORE.finditer(text)
               if (m.start() == 0 or (m["open"] and m.end() == len(text)))]
    if len(matches) != 1:
        return None
    match = matches[0]
    if match["open"] and {"(": ")", "（": "）", "[": "]", "【": "】"}[match["open"]] != match["close"]:
        return None
    return match if 0 < Decimal(match["points"]) <= 10000 else None


def _normalize_label(label: str) -> str:
    value = unicodedata.normalize("NFKC", str(label or "")).strip().casefold()
    value = value.strip(".、:：- ")
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
    return value


def _canonical_label(label: str) -> str:
    return f"({_normalize_label(label)})"


def _label_family_and_value(label: str) -> tuple[str, int] | None:
    token = _normalize_label(label)
    if token.isdigit():
        return ("number", int(token))
    roman_values = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5,
                    "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10}
    if token in roman_values:
        return ("roman", roman_values[token])
    if len(token) == 1 and "a" <= token <= "z":
        return ("letter", ord(token) - ord("a") + 1)
    return None


def _is_subpart_marker(stem: str, match: re.Match[str]) -> bool:
    """Exclude function arguments and inline mathematical expressions.

    Subparts are presentation metadata, not inferred scoring units. A marker
    attached to an identifier (``f(a)``) or followed by an operator is not a
    heading. Both newline headings and existing inline ``(a) Explain`` forms
    remain supported; the complete authoritative stem is never rewritten.
    """
    before = stem[:match.start()]
    after = stem[match.end():].lstrip()
    if before and (before[-1].isalnum() or before[-1] in "_\\"):
        return False
    if not after or after[0] in "=+*/^_,)]}<>≤≥±−":
        return False
    return True


def shared_part_budget(line: str):
    """Read only an explicit per-part amount paired with an explicit total."""
    amount = r"(\d{1,5}(?:\.\d{1,2})?)\s*(?:分|marks?|points?|pts?\.?)"
    per = rf"(?:每(?:个)?小?[题问]|各小[题问]|each(?:\s+(?:item|part))?)\s*{amount}|{amount}\s*(?:each|per\s+(?:item|part))"
    total = rf"(?:共计?|合计|总分|total)\s*{amount}|{amount}\s*(?:in\s+)?total"
    for group in re.finditer(r"[（(]([^()（）\n]{1,100})[）)]", line):
        items = re.split(r"\s*[,，;；]\s*", group[1].strip())
        if len(items) != 2:
            continue
        for left, right in (items, reversed(items)):
            rate = re.fullmatch(per, left, re.I)
            maximum = re.fullmatch(total, right, re.I)
            if rate and maximum:
                return group, Decimal(rate[1] or rate[2]), Decimal(maximum[1] or maximum[2])
    return None


def _select_subpart_matches(stem: str) -> list[re.Match[str]]:
    """Prefer explicit line headings, otherwise require a consecutive inline run."""
    matches = [
        match for match in _PAREN_LABEL_RE.finditer(stem or "")
        if _is_subpart_marker(stem, match)
    ]
    # Selected exercises need not contain every intervening label.
    headings = [m for m in matches if not stem[stem.rfind("\n", 0, m.start()) + 1:m.start()].strip()]
    labels = [_label_family_and_value(m.group("label")) for m in headings]
    selected_headings = []
    if headings and all(labels) and len({family for family, _ in labels}) == 1:
        indices = [n for _, n in labels]
        if indices == sorted(set(indices)) and (len(indices) > 1 or
                stem[:headings[0].start()].rstrip().endswith((":", "："))):
            selected_headings = headings
    if not matches and (budget := shared_part_budget(stem.partition("\n")[0])):
        # The exercise has already been grouped. Accept unchanged printed list
        # markers only with a complete sequence consistent with both amounts.
        dotted = list(re.finditer(r"(?m)^[ \t]*[（(]?(?P<label>\d{1,2}|[a-zA-Z])[.．、][ \t]+(?=\S)", stem))
        _, rate, maximum = budget
        if len(dotted) > 1 and rate > 0 and rate * len(dotted) == maximum:
            ids = [_label_family_and_value(m["label"]) for m in dotted]
            if ids[0] and ids == [(ids[0][0], i) for i in range(1, len(ids) + 1)]:
                return dotted
    if len(matches) < 2:
        return selected_headings
    for start in range(len(matches)):
        first = _label_family_and_value(matches[start].group("label"))
        if first is None or first[1] != 1:
            continue
        family = first[0]
        selected = [matches[start]]
        expected = 2
        for match in matches[start + 1:]:
            parsed = _label_family_and_value(match.group("label"))
            if parsed == (family, expected):
                selected.append(match)
                expected += 1
            elif parsed and parsed[0] == family and parsed[1] == 1:
                break
        if len(selected) >= 2 and all(heading in selected for heading in selected_headings):
            return selected
    return selected_headings


def build_major_question_structure(
    problem: Mapping[str, Any],
    *,
    major_order: int,
    structure_source: Literal[
        "deterministic", "bounded_repair", "legacy_single_question"
    ] = "deterministic",
    review_status: Literal["confirmed", "needs_review"] = "confirmed",
    previous: Mapping[str, Any] | MajorQuestionStructureV1 | None = None,
) -> MajorQuestionStructureV1:
    stem = str(problem.get("stem") or "")
    matches = _select_subpart_matches(stem)
    shared_stem = stem[:matches[0].start()].strip() if matches else stem
    subparts: list[MajorQuestionSubpartV1] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(stem)
        subparts.append(MajorQuestionSubpartV1(
            subpart_id=f"sp{index + 1}",
            label=_canonical_label(match.group("label")),
            order=index,
            stem=stem[match.end():end].strip(),
        ))
    prior = (previous if isinstance(previous, MajorQuestionStructureV1)
             else MajorQuestionStructureV1.model_validate(previous) if previous else None)
    next_index = max([prior.next_subpart_index, *(int(p.subpart_id[2:]) + 1 for p in prior.subparts)]) if prior else 1
    if prior:
        # Unchanged content identifies moves/insertions before labels are used.
        # Labels are editable presentation, not the persistent rule identity.
        assigned = {}
        used = set()
        for i, part in enumerate(subparts):
            matches = [p for p in prior.subparts if scoring_stem(p.stem) == scoring_stem(part.stem)]
            if len(matches) == 1 and sum(scoring_stem(p.stem) == scoring_stem(part.stem) for p in subparts) == 1:
                assigned[i] = matches[0].subpart_id
                used.add(matches[0].subpart_id)
        if len(prior.subparts) == len(subparts):
            for i, part in enumerate(subparts):
                matches = [p for p in prior.subparts if p.label == part.label and p.subpart_id not in used]
                if i not in assigned and len(matches) == 1:
                    assigned[i] = matches[0].subpart_id
                    used.add(matches[0].subpart_id)
        for i, part in enumerate(subparts):
            identity = assigned.get(i)
            if identity is None:
                identity = f"sp{next_index}"
                next_index += 1
            subparts[i] = part.model_copy(update={"subpart_id": identity})
    else:
        next_index = len(subparts) + 1
    return MajorQuestionStructureV1(
        major_number=str(problem.get("number") or ""),
        major_order=major_order,
        shared_stem=shared_stem,
        subparts=subparts,
        next_subpart_index=next_index,
        structure_source=structure_source,
        review_status=review_status,
    )


def _split_display_number(number: Any) -> tuple[str | None, str | None]:
    text = unicodedata.normalize("NFKC", str(number or "")).strip()
    pure = _PURE_LABEL_RE.fullmatch(text)
    if pure:
        return (None, _canonical_label(pure.group("label")))
    composite = _COMPOSITE_NUMBER_RE.fullmatch(text)
    if composite:
        return (
            composite.group("parent").strip().rstrip(".、:：- "),
            _canonical_label(composite.group("label")),
        )
    return (text, None)


def _append_distinct(base: str, addition: str) -> str:
    if not addition.strip():
        return base
    if not base.strip():
        return addition
    base_norm = normalize_stem(base)
    addition_norm = normalize_stem(addition)
    if addition_norm and addition_norm in base_norm:
        return base
    return f"{base.rstrip()}\n\n{addition.lstrip()}"


def _labelled_subpart_text(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        return value
    if normalize_stem(value).startswith(normalize_stem(label)):
        return value
    return f"{label} {value}"


def _label_first_subpart(row: dict[str, Any], label: str) -> None:
    # Uploaded materials on the first row need the same label as later rows;
    # otherwise merging (a)/(b) can leave only (b) in the rubric/answer.
    for field in ("stem", "criterion", "reference_answer"):
        if row.get(field):
            row[field] = _labelled_subpart_text(str(row[field]), label)


def _merge_major_rows(target: dict[str, Any], row: Mapping[str, Any], label: str) -> None:
    labelled_stem = _labelled_subpart_text(str(row.get("stem") or ""), label)
    target["stem"] = _append_distinct(str(target.get("stem") or ""), labelled_stem)
    for field in ("criterion", "reference_answer"):
        value = str(row.get(field) or "").strip()
        if value:
            target[field] = _append_distinct(
                str(target.get(field) or ""), _labelled_subpart_text(value, label)
            )
    target["preparation_issues"] = [
        *list(target.get("preparation_issues") or []),
        *list(row.get("preparation_issues") or []),
    ]
    if target.get("type") != row.get("type"):
        target["type"] = ""


def collapse_explicit_subpart_rows(
    problems: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Collapse model-emitted subpart rows into one major-question row.

    This is a defensive gate for outputs such as ``1(a)``, ``1(b)``, ``2``.
    It does not split already-correct major-question rows.  A leading run of
    pure ``(a)/(b)`` rows is only inferred as major question 1 when the next
    explicit top-level row is integer question 2; the result remains marked
    for teacher review.
    """

    rows = [copy.deepcopy(dict(row)) for row in problems.values()]

    # Bounded recovery for the reported failure shape: the model returned
    # leading ``(a)``, ``(b)`` (or ``(i)``, ``(ii)``) rows and then major
    # question 2.  Unlike parenthesised numbers, a sequential letter/roman run
    # immediately before explicit question 2 is strong enough to infer one
    # review-required major question 1.  No other unanchored run is guessed.
    leading: list[tuple[dict[str, Any], str, tuple[str, int]]] = []
    for row in rows:
        parent, label = _split_display_number(row.get("number"))
        parsed = _label_family_and_value(label or "") if parent is None and label else None
        if parsed is None:
            break
        leading.append((row, label or "", parsed))
    if (
        len(leading) >= 2
        and leading[0][2][0] in {"letter", "roman"}
        and [item[2] for item in leading]
        == [(leading[0][2][0], index) for index in range(1, len(leading) + 1)]
        and len(rows) > len(leading)
        and str(rows[len(leading)].get("number") or "").strip().rstrip(".、") == "2"
    ):
        recovered = leading[0][0]
        recovered["number"] = "1"
        _label_first_subpart(recovered, leading[0][1])
        recovered["_structure_review_status"] = "needs_review"
        for row, label, _ in leading[1:]:
            _merge_major_rows(recovered, row, label)
        rows = [recovered, *rows[len(leading):]]

    collapsed: list[dict[str, Any]] = []
    # Pure ``(1)``/``(a)`` numbering is ambiguous without a preceding major
    # row.  Only a normal/composite major row may become an attachment anchor;
    # otherwise the parenthesised row remains an independent major question.
    active_parent: int | None = None
    active_family: str | None = None
    expected_subpart_value = 1
    for row in rows:
        parent, label = _split_display_number(row.get("number"))
        if label is None:
            collapsed.append(row)
            active_parent = len(collapsed) - 1
            active_family = None
            expected_subpart_value = 1
            continue
        if parent:
            if collapsed and str(collapsed[-1].get("number") or "") == parent:
                _merge_major_rows(collapsed[-1], row, label)
                active_parent = len(collapsed) - 1
            else:
                row["number"] = parent
                _label_first_subpart(row, label)
                row["_structure_review_status"] = "needs_review"
                collapsed.append(row)
                active_parent = len(collapsed) - 1
            active_family = None
            expected_subpart_value = 1
            continue
        parsed_label = _label_family_and_value(label)
        can_attach = (
            active_parent is not None
            and parsed_label is not None
            and parsed_label[1] == expected_subpart_value
            and (active_family is None or parsed_label[0] == active_family)
        )
        if can_attach:
            _merge_major_rows(collapsed[active_parent], row, label)
            collapsed[active_parent]["_structure_review_status"] = "needs_review"
            active_family = parsed_label[0]
            expected_subpart_value += 1
        else:
            # No parent evidence: preserving a possible top-level ``(1)`` is
            # safer than silently merging distinct scored questions.
            collapsed.append(row)
            active_parent = None
            active_family = None
            expected_subpart_value = 1

    result: Dict[str, Dict[str, Any]] = {}
    for index, row in enumerate(collapsed, start=1):
        q_id = f"q{index}"
        row["q_id"] = q_id
        for issue in row.get("preparation_issues") or []:
            if isinstance(issue, dict):
                issue["q_id"] = q_id
        result[q_id] = row
    return result


def annotate_major_question_structures(
    problems: Mapping[str, Mapping[str, Any]],
    *,
    structure_source: Literal["deterministic", "bounded_repair"] = "deterministic",
) -> Dict[str, Dict[str, Any]]:
    """Return one normalised record per major question with versioned metadata."""

    collapsed = collapse_explicit_subpart_rows(problems)
    result: Dict[str, Dict[str, Any]] = {}
    for order, (q_id, raw) in enumerate(collapsed.items()):
        row = dict(raw)
        review_status = row.pop("_structure_review_status", "confirmed")
        structure = build_major_question_structure(
            row,
            major_order=order,
            structure_source=structure_source,
            review_status=review_status,
        )
        row["question_structure"] = structure.model_dump()
        result[q_id] = row
    inspect_major_question_set(result)
    return result


def inspect_major_question_set(problems: Mapping[str, Mapping[str, Any]]) -> None:
    """Reject any candidate that still exposes a subpart as a scored row."""

    for expected_order, (q_id, problem) in enumerate(problems.items(), start=1):
        if q_id != f"q{expected_order}":
            raise ValueError("question_structure_non_contiguous_q_id")
        MajorQuestionStructureV1.model_validate(problem.get("question_structure"))


def _score_decimal(value: Any) -> Decimal:
    try:
        score = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("score_not_decimal") from exc
    if not score.is_finite() or score <= 0:
        raise ValueError("score_not_positive_finite")
    return score


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _ordinal_token(token: str) -> str:
    if not token.isascii() or not token.isdigit() or not 1 <= int(token) <= 99:
        return token
    n = int(token)
    digits = "零一二三四五六七八九"
    tens, ones = divmod(n, 10)
    chinese = (("" if tens == 1 else digits[tens]) + "十" if tens else "") + (digits[ones] if ones else "")
    return rf"(?:{token}|{chinese})"


def _allocation_marker_pattern(label: str) -> str:
    token = re.escape(_normalize_label(label))
    parenthesized = rf"[（(]\s*{token}\s*[)）]"
    ordinal = _ordinal_token(token)
    return (
        rf"(?:第\s*(?:{parenthesized}|{ordinal})\s*(?:小[问题]|问)|"
        rf"(?:(?<!每)(?<!每个)(?<!每一)(?<!各)小[问题]|\b(?:subpart|part)\s+)\s*(?:{parenthesized}|{ordinal}(?![a-z0-9]))|"
        rf"{parenthesized})"
    )


def _parse_allocations(
    text: str,
    subparts: list[MajorQuestionSubpartV1],
) -> dict[str, list[Decimal]]:
    """Parse one bounded text segment after each known subpart marker.

    Segmenting at the next known marker supports common forms such as
    ``(a) 方法正确，4分`` and prevents the score for ``(b)`` from being
    attributed to ``(a)``.  Spans are unique, so ``Part (a)`` cannot be
    double-counted by overlapping regular expressions.
    """

    text = unicodedata.normalize("NFKC", text)
    # A generated item has a dedicated budget column. Its description can quote
    # conditional awards, other parts and deductions; none is an additional budget.
    # One subpart may contain several independently budgeted steps.
    item_budgets: dict[str, list[Decimal]] = {}
    ordinary_lines = []
    for line in text.splitlines():
        if line.startswith("- ") and " [" in line:
            for part in subparts:
                match = re.match(rf"^-\s+{_allocation_marker_pattern(part.label)}\s+\[{_POINT_TOKEN}\]", line, re.I)
                if match:
                    item_budgets.setdefault(part.subpart_id, []).append(Decimal(match["points"]))
                    break
            else:
                ordinary_lines.append(line)
        else:
            ordinary_lines.append(line)
    if item_budgets:
        # In itemized rubrics only explicitly labelled teacher additions may also
        # allocate points. Narrative before/after the list is scoring guidance.
        markers = "|".join(_allocation_marker_pattern(part.label) for part in subparts)
        text = "\n".join(line for line in ordinary_lines if re.match(rf"^\s*(?:-\s+)?(?:{markers})", line, re.I))

    occurrences: list[tuple[int, int, str]] = []
    for part in subparts:
        pattern = _allocation_marker_pattern(part.label)
        occurrences.extend(
            (match.start(), match.end(), part.subpart_id)
            for match in re.finditer(pattern, text or "", flags=re.IGNORECASE)
        )
    occurrences.sort(key=lambda item: (item[0], item[1]))
    values = {part.subpart_id: ([sum(item_budgets[part.subpart_id], Decimal(0))]
                               if part.subpart_id in item_budgets else []) for part in subparts}
    seen_spans: set[tuple[int, int, str]] = set()
    for index, (start, end, subpart_id) in enumerate(occurrences):
        span_key = (start, end, subpart_id)
        if span_key in seen_spans:
            continue
        seen_spans.add(span_key)
        segment_end = (
            occurrences[index + 1][0]
            if index + 1 < len(occurrences)
            else min(len(text), end + 240)
        )
        segment = text[end:segment_end]
        point_matches = list(re.finditer(_POINT_TOKEN, segment, flags=re.IGNORECASE))
        # "4 points, including 2 + 2" declares one total, not 8 points.
        included_breakdown = bool(point_matches and re.match(
            r"\s*[,，:：;；(（-]*\s*(?:其中|包括|包含|含|分解为|分配为|"
            r"including\b|comprising\b|consisting\s+of\b|of\s+which\b)",
            segment[point_matches[0].end():], flags=re.IGNORECASE,
        ))
        declared_max = bool(point_matches and re.fullmatch(
            r"\s*[:：,，]?\s*(?:满分|配分|本问满分|worth|maximum(?:\s+of)?)\s*[:：]?\s*",
            segment[:point_matches[0].start()], re.I))
        if included_breakdown or declared_max:
            point_matches = point_matches[:1]
        component_scores: list[Decimal] = []
        for match in point_matches:
            # Keep conditional awards for semantic compilation; a repeated
            # part label does not turn follow-through or alternatives into
            # another available budget. Mirror the frontend summary boundary.
            clause_prefix = re.split(r"[。；;\n]|\.(?=\s|$)", segment[:match.start()])[-1]
            if re.search(
                r"沿用[^。；;\n]*错|沿错|前错后对|follow[ -]?through|"
                r"(?:following|carri(?:ed|es|ying))[^。；;\n]*error|"
                r"其他[^。；;\n]*解法|另解|alternative\s+(?:methods?|solutions?)|"
                r"other\s+correct\s+(?:methods?|solutions?)", clause_prefix, re.I,
            ):
                continue
            prefix = segment[max(0, match.start() - 20):match.start()].casefold()
            if not included_breakdown and re.search(r"(?:总分|合计|total)\s*[:：=为-]?\s*$", prefix):
                continue
            # Deductions describe how to lose credit, never extra available
            # points. Keep this same bounded rule in the frontend parser.
            if re.search(
                r"(?:扣(?:除)?|减(?:去|少)?|罚|deduct(?:ion)?|subtract|minus|"
                r"penalty(?:\s+of)?|lose|loss\s+of|lost)"
                r"\s*(?:最多|至多|up\s+to|at\s+most)?\s*[:：=-]?\s*$",
                prefix,
            ):
                continue
            component_scores.append(Decimal(match.group("points")))
        if component_scores:
            # Multiple point-bearing criteria inside one labelled item are
            # components of that subpart, not duplicate subpart declarations.
            values[subpart_id].append(sum(component_scores, Decimal("0")))
    return values


def scoring_stem(stem):
    """A deliberately narrow display comparison, never a scoring-part identity.

    Sentence stops after Chinese prose can change without altering its tokens.
    Mathematical punctuation (n!, decimals, operators), code and internal
    clause boundaries remain significant and go through semantic compilation.
    """
    if not stem:
        return stem
    stem = stem.replace("\r\n", "\n")
    # Spaces, punctuation and even the last newline can be data in literal
    # output, code and quoted strings. A textual shortcut cannot certify them.
    if re.search(r"(?m:^ {4}\S)|(?:逐字|原样|字符串|标准输出|"
                 r"exact output|verbatim|string literal|regular expression|regex|正则)", stem, re.I):
        return stem
    # Ignore a prose edit beside a code block while retaining every byte of
    # the block, its indentation and quoted data. Unclosed delimiters abstain.
    literals = re.compile(r'(```[^\n]*\n[\s\S]*?^```(?=\s|$)|~~~[^\n]*\n[\s\S]*?^~~~(?=\s|$)|'
                          r"""`[^`\n]+`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|“[^”\n]*”|‘[^’\n]*’)""", re.M)
    segments = literals.split(stem)
    if any(re.search(r'[`"“”‘’]|~~~', value) for value in segments[::2]):
        return stem
    return "".join(value if i % 2 else _prose_scoring_text(value) for i, value in enumerate(segments)).strip()


def _prose_scoring_text(stem):
    stem = re.sub(r"(?<=[\u3400-\u9fff])[，,。](?=(?:请)?(?:返回|计算|求出|输出|说明|证明))", "。", stem)
    stem = re.sub(r"(?<=\w)[ \t]{2,}(?=\w)", " ", stem)
    stem = re.sub(r"(?m)^(?:请(?=计算|求出|返回|说明|证明)|[Pp]lease (?=[a-z]))", "", stem)
    # An ASCII bang can be a factorial on a Chinese variable. Recognize it
    # as punctuation only at the end of an explicit prose instruction.
    stem = re.sub(r"((?:写出|指出|列出|给出|说明|解释|描述)(?:其|该题的?|本题的?|你的|计算|求解)?"
                  r"(?:对称轴|理由|原因|过程|步骤|结论|答案|方法|思路))!+(?=[ \t]*(?:\n|$))", r"\1", stem)
    # The ideographic full stop is sentence punctuation even after a formula.
    # Keep ASCII dots, factorials and code punctuation significant.
    stem = re.sub(r"。+(?=[ \t]*(?:\n|$|[(（][0-9a-zA-Z一二三四五六七八九十]+[)）]))", "", stem)
    stem = re.sub(r"(?<=[\u3400-\u9fff])[。.！?？]+(?=[ \t]*(?:\n|$|[(（][0-9a-zA-Z一二三四五六七八九十]+[)）]))",
                  "", stem)
    # Final periods after English prose words are display punctuation. Leave
    # a decimal point, a one-letter variable, and every math operator intact.
    return re.sub(r"(?<=[a-z]{3})\.(?=[ \t]*$)", "", stem)


def summarize_rubric_points(
    criterion: str,
    max_score: Any,
    question_structure: Mapping[str, Any] | MajorQuestionStructureV1 | None,
    *, rubric_draft: dict | None = None, review_maximum: bool = False,
) -> RubricPointSummaryV1:
    """Parse explicit subpart points and report exact-sum validity.

    Percentage rubrics, objective-question prose, and free text with no
    recognised subpart point allocations stay valid for backwards
    compatibility.  Once any known subpart has an absolute allocation, every
    known subpart must appear exactly once and the exact Decimal sum must equal
    the major-question maximum.
    """

    maximum = _score_decimal(max_score)
    structure = (
        question_structure
        if isinstance(question_structure, MajorQuestionStructureV1)
        else MajorQuestionStructureV1.model_validate(question_structure)
        if question_structure
        else MajorQuestionStructureV1(
            major_order=0,
            structure_source="legacy_single_question",
            review_status="needs_review",
        )
    )
    if rubric_draft and (rubric_draft.get("plan") or {}).get("part_rubric"):
        from backend.services.rubric_drafts import RubricDraft
        plan = RubricDraft.model_validate(rubric_draft).plan
        rules = plan.part_rubric
        scope = [(part.label, scoring_stem(part.stem)) for part in structure.subparts] or [(None, None)]
        total = Decimal(str(rules.total_pts))
        if (plan.original_criterion == criterion and (total == maximum or (review_maximum and structure.subparts))
                and [(part.label, scoring_stem(part.stem)) for part in rules.parts] == scope):
            items = [RubricPointItemV1(subpart_id=source.subpart_id, label=source.label,
                                       points=_decimal_text(Decimal(str(part.total_pts))))
                     for source, part in zip(structure.subparts, rules.parts)]
            return RubricPointSummaryV1(items=items, has_explicit_subpart_points=bool(items),
                                        total_points=_decimal_text(total) if items else None,
                                        major_max_score=_decimal_text(maximum), is_valid=total == maximum,
                                        issue_code=None if total == maximum else "rubric_subpart_points_mismatch")
    allocations = _parse_allocations(criterion or "", structure.subparts)
    parsed: list[tuple[MajorQuestionSubpartV1, list[Decimal]]] = [
        (part, allocations[part.subpart_id]) for part in structure.subparts
    ]
    if not any(values for _, values in parsed):
        return RubricPointSummaryV1(
            has_explicit_subpart_points=False,
            major_max_score=_decimal_text(maximum),
        )

    duplicate = any(len(values) > 1 for _, values in parsed)
    incomplete = any(len(values) == 0 for _, values in parsed)
    items = [
        RubricPointItemV1(
            subpart_id=part.subpart_id,
            label=part.label,
            points=_decimal_text(values[0]),
        )
        for part, values in parsed
        if values
    ]
    total = sum((Decimal(item.points) for item in items), Decimal("0"))
    issue_code = None
    if duplicate:
        issue_code = "rubric_subpart_points_duplicate"
    elif incomplete:
        issue_code = "rubric_subpart_points_incomplete"
    elif total != maximum:
        issue_code = "rubric_subpart_points_mismatch"
    return RubricPointSummaryV1(
        has_explicit_subpart_points=True,
        items=items,
        total_points=_decimal_text(total),
        major_max_score=_decimal_text(maximum),
        is_valid=issue_code is None,
        issue_code=issue_code,
    )


def validate_rubric_points(
    criterion: str,
    max_score: Any,
    question_structure: Mapping[str, Any] | MajorQuestionStructureV1 | None,
    *, rubric_draft: dict | None = None,
) -> RubricPointSummaryV1:
    summary = summarize_rubric_points(criterion, max_score, question_structure, rubric_draft=rubric_draft)
    if not summary.is_valid:
        raise QuestionRubricValidationError(summary)
    return summary


def presentation_question_structure(source: Mapping[str, Any] | None) -> dict | None:
    presentation = dict((source or {}).get("presentation") or {})
    value = presentation.get("question_structure")
    if not value:
        return None
    return MajorQuestionStructureV1.model_validate(value).model_dump()
