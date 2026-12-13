"""Frozen scoring budgets and source-bound alternative-method policies."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fractions import Fraction
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

Points = Annotated[float, Field(ge=0, le=10000, allow_inf_nan=False)]
Key = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[\w.():-]+$")]
Text = Annotated[str, Field(min_length=1, max_length=12000)]
PER_PART_POINTS = re.compile(r"(?:每(?:个)?小问|(?:\d+\s*个)?小问各|各小问)\s*(\d+(?:\.\d+)?)\s*分")


class Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Amount(Frozen):
    """Supply one non-null unit: points for a fixed award or fraction for a share of the maximum."""

    model_config = ConfigDict(json_schema_extra={"oneOf": [
        {"required": ["points"], "properties": {"points": {"type": "number"}}},
        {"required": ["fraction"], "properties": {"fraction": {"type": "string"}}},
    ]})
    points: Points | None = Field(default=None, exclude_if=lambda v: v is None)
    fraction: str | None = Field(
        default=None, exclude_if=lambda v: v is None, pattern=r"^\d{1,6}/[1-9]\d{0,5}$"
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_unambiguous_amount(cls, value):
        if isinstance(value, dict) and value.get("fraction") in ("0", "1"):
            return {**value, "fraction": value["fraction"] + "/1"}
        if type(value) in (int, float, str) and value in (0, "0"):
            return {"points": 0}
        return value

    @model_validator(mode="after")
    def check_unit(self):
        if self.points is None and self.fraction is None:
            raise ValueError("Neither points nor fraction has a value. Supply a numeric points value "
                             "for an absolute award or a fraction string for a share of the maximum.")
        if self.points is not None and self.fraction is not None:
            raise ValueError("Both points and fraction have values. Keep only the unit intended by "
                             "the rule: points for an absolute award or fraction for a share of the maximum.")
        if self.fraction and Fraction(self.fraction) > 1:
            raise ValueError("A fraction of the maximum cannot exceed one.")
        return self

    def resolve(self, maximum) -> Fraction:
        return (
            Fraction(self.fraction) * Fraction(str(maximum))
            if self.fraction
            else Fraction(str(self.points))
        )


class Alternative(Frozen):
    use_primary: bool = Field(default=False, strict=True, exclude_if=lambda v: not v,
        description="True when the provided primary scoring rules apply across valid methods. Use those same items and limits.")
    maximum: Amount = Field(default_factory=lambda: Amount(fraction="1/1"))
    minimum: Amount = Field(default_factory=lambda: Amount(points=0))
    deduct_per_error: Points | None = Field(default=None, gt=0)
    max_deduction: Points | None = Field(default=None, exclude_if=lambda v: v is None)
    source_quote: str = Field(default="", max_length=4000, description=(
        "Exact teacher text specifically governing alternative methods. Omit when the teacher "
        "gave no alternative-method policy; ordinary step awards are not alternative rules."))

    # Needed only for teacher clauses that cannot be resolved by the deterministic reader.
    field_sources: dict[Literal["maximum", "minimum", "deduct_per_error", "max_deduction"], Text] = Field(
        default_factory=dict, exclude_if=lambda v: not v, description=(
            "Only explicitly stated alternative-method fields, each citing its exact teacher clause. "
            "Leave empty for AI defaults; do not cite ordinary step budgets or a question floor."),
    )
    inferred_method_cap: bool = Field(default=False, exclude_if=lambda v: not v)

    @model_serializer(mode="wrap")
    def serialize_policy(self, handler):
        data = handler(self)
        if self.use_primary:
            return {k: v for k, v in data.items() if k == "use_primary" or (k == "source_quote" and v)}
        return data

    def needs_rate(self, part_points) -> bool:
        return not self.use_primary and self.deduct_per_error is None and self.minimum.resolve(part_points) < self.maximum.resolve(part_points)

    @model_validator(mode="after")
    def check_deduction_cap(self):
        if self.use_primary and (self.deduct_per_error is not None or self.max_deduction is not None or self.field_sources):
            raise ValueError("For use_primary=true omit separate alternative amounts and field_sources.")
        fixed_zero = self.maximum.points == self.minimum.points == 0
        if self.max_deduction is not None and self.deduct_per_error is None and not fixed_zero:
            raise ValueError("Specify the per-error deduction for this cumulative deduction cap.")
        return self


class MissingAlternativeRates(ValueError):
    def __init__(self, part_ids):
        self.part_ids = part_ids
        super().__init__(f"{', '.join(part_ids)}: supply a positive alternative.deduct_per_error in points "
                         "for each listed part. Preserve the main rubric and explicit teacher constraints.")


class Criterion(Frozen):
    id: Key
    criterion: Text
    source_quote: str = Field(default="", max_length=4000, exclude_if=lambda v: not v, description=(
        "Copy the smallest complete teacher allocation for THIS item, including its condition and "
        "amount. Do not include neighboring allocations or quote the reference answer. "
        "Omit for an AI-supplied item with no teacher allocation; never invent or paraphrase a quote."))


class PointStep(Criterion):
    code_output: bool = Field(default=False, strict=True, exclude_if=lambda value: not value,
                              description="Independent stdout result step for given-program explanations; the server also uses it for multi-selection awards.")
    test_suite: bool = Field(default=False, strict=True, exclude_if=lambda v: not v,
                            description="Programming only: one aggregate award computed from the frozen test pass ratio.")
    required_conditions: tuple[Text, ...] = Field(default=(), max_length=20, exclude_if=lambda v: not v, description=(
        "Exact teacher clauses explicitly withholding this step's award under a condition. "
        "Omit if none: ordinary correctness belongs in criterion, not invented or paraphrased conditions."))
    follow_through_pts: Points | None = Field(default=None, exclude_if=lambda v: v is None)
    total_pts: Points = Field(gt=0)
    answer_refs: tuple[Key, ...] = Field(default=(), exclude_if=lambda v: not v)
    follow_through_keep: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )


    @model_validator(mode="after")
    def check_follow_through(self):
        if self.follow_through_pts is not None and (
            self.follow_through_keep is not None or self.follow_through_pts > self.total_pts
        ):
            raise ValueError("Supply only one follow-through award, no greater than the step budget.")
        return self

    def follow_through_award(self, *, ai_default=False):
        if self.follow_through_pts is not None:
            return Fraction(str(self.follow_through_pts))
        rate = self.follow_through_keep
        if rate is None:
            rate = 0.5 if ai_default else 0
        return Fraction(str(rate)) * Fraction(str(self.total_pts))


class Penalty(Criterion):
    exclusive_group: Key | None = Field(default=None, exclude_if=lambda value: value is None)
    deduct_pts: Points = Field(gt=0)
    max_deduction: Points | None = Field(default=None, exclude_if=lambda v: v is None, description=(
        "Cumulative cap explicitly imposed on this error rule by the teacher. "
        "Omit when unspecified; the part's zero-score boundary is already enforced by the server."))
    count_by: Literal["independent_error", "wrong_step", "target_item"] = (
        "independent_error"
    )
    limit: int | None = Field(default=None, gt=0, le=100, description=(
        "Teacher-specified maximum number of error occurrences. Omit when unspecified; "
        "a per-error rate does not imply a count limit."))


class TeacherDeductionAmount(Frozen):
    pts: Points
    source_quote: str = Field(default="", max_length=12000, description=(
        "Original supporting passage when localized. A document-level rule requires independent policy verification."))


class RubricPart(Frozen):
    id: Key
    subpart_id: str | None = Field(default=None, pattern=r"^sp[1-9][0-9]*$", exclude_if=lambda v: v is None)
    label: str | None = Field(default=None, max_length=64)
    stem: str | None = Field(default=None, max_length=100000)
    origin_overrides: dict[str, Literal["teacher", "ai"]] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    answer_refs: tuple[Key, ...] = Field(default=(), exclude_if=lambda v: not v)
    total_pts: Points = Field(gt=0)
    steps: tuple[PointStep, ...] = Field(
        default=(), max_length=100, exclude_if=lambda v: not v
    )
    deductions: tuple[Penalty, ...] = Field(
        default=(), max_length=100, exclude_if=lambda v: not v
    )
    max_primary_loss: TeacherDeductionAmount | None = Field(default=None, exclude_if=lambda v: v is None,
        description="Teacher's explicit cumulative maximum across all primary deductions in this part.")
    unanswered_loss: TeacherDeductionAmount | None = Field(default=None, exclude_if=lambda v: v is None,
        description="Teacher's explicit loss for an entirely unanswered required part. Omit if unspecified.")
    alternative: Alternative = Field(default_factory=Alternative)

    def unanswered_credit(self) -> float:
        if self.unanswered_loss is None:
            return 0
        loss = min(self.unanswered_loss.pts, self.max_primary_loss.pts) if self.max_primary_loss else self.unanswered_loss.pts
        return float(max(Decimal(0), Decimal(str(self.total_pts)) - Decimal(str(loss))))

    @model_validator(mode="after")
    def check_budget(self):
        if self.alternative.use_primary and (self.alternative.minimum.resolve(self.total_pts) != 0 or
                self.alternative.maximum.resolve(self.total_pts) != Fraction(str(self.total_pts))):
            raise ValueError("For use_primary=true omit separate alternative amounts and field_sources.")
        if not self.steps and not self.deductions:
            raise ValueError(
                f"{self.id}: supply funded steps or deduction rules."
            )
        if (
            any(rule.count_by == "target_item" for rule in self.deductions)
            and not self.answer_refs
        ):
            raise ValueError(
                f"{self.id}: target_item deductions require answer_refs identifying the targets."
            )
        if self.steps:
            total = sum(Decimal(str(step.total_pts)) for step in self.steps)
            if total != Decimal(str(self.total_pts)):
                raise ValueError(
                    f"{self.id}: step budgets total {total}, required {self.total_pts:g}."
                )
        if len({i.id for i in (*self.steps, *self.deductions)}) != len(self.steps) + len(self.deductions):
            raise ValueError(f"{self.id}: duplicate scoring item ID.")
        if (
            not 0
            <= self.alternative.minimum.resolve(self.total_pts)
            <= self.alternative.maximum.resolve(self.total_pts)
            <= Fraction(str(self.total_pts))
        ):
            raise ValueError(
                f"{self.id}: alternative method bounds must fit the part budget."
            )
        return self


class Floor(Frozen):
    pts: Points | None = Field(default=None, exclude_if=lambda v: v is None,
                               description="Absolute question-wide nonblank floor in points; use pts or fraction, not both.")
    fraction: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False, exclude_if=lambda v: v is None,
        description="Question-wide floor as a JSON number between 0 and 1, not a fraction string.",
    )

    @model_validator(mode="after")
    def check_unit(self):
        if (self.pts is None) == (self.fraction is None):
            raise ValueError("Use exactly one question floor unit.")
        return self

    def resolve(self, maximum):
        return (
            Fraction(str(self.pts))
            if self.pts is not None
            else Fraction(str(self.fraction)) * Fraction(str(maximum))
        )


class AnswerSegment(Frozen):
    id: Key
    text: Text
    origin: Literal["teacher", "ai"]


class PartRubric(Frozen):
    id: Key
    label: str = Field(max_length=120)
    stem: str = Field(max_length=100000)
    total_pts: Points = Field(gt=0)
    base_unit_pts: Points = Field(default=1, gt=0)
    rubric_version: int = Field(default=1, ge=1)
    follow_through_strictness: int | None = Field(default=None, ge=0, le=100, strict=True, exclude_if=lambda v: v is None)
    rubric_origin: Literal["teacher", "ai"] = "ai"
    teacher_rubric: str | None = Field(
        default=None, max_length=100000, exclude_if=lambda v: v is None
    )
    answer_segments: tuple[AnswerSegment, ...] = Field(
        default=(), max_length=200, exclude_if=lambda v: not v
    )
    parts: tuple[RubricPart, ...] = Field(min_length=1, max_length=100)
    nonblank_floor: Floor = Field(default_factory=lambda: Floor(pts=0))
    # Teacher gaps describe source interpretation; low confidence also applies
    # to otherwise valid AI rubrics awaiting a teacher's review.
    teacher_gaps: tuple[str, ...] = Field(default=(), max_length=20)
    supplemented_primary: bool = Field(default=False, exclude_if=lambda v: not v, description=(
        "True only if new substantive primary scoring criteria, amounts, or conditions were supplied "
        "to complete an existing teacher rubric. Transcription, formatting, deriving values directly "
        "from teacher rules, and default follow-through or alternative policy do not count."))
    low_confidence: bool = False

    def missing_alternative_rates(self):
        return [p.id for p in self.parts if p.alternative.needs_rate(p.total_pts)]

    @model_validator(mode="after")
    def unique_parts(self):
        if len({part.id for part in self.parts}) != len(self.parts):
            raise ValueError("Duplicate rubric part ID.")
        total = sum(Decimal(str(part.total_pts)) for part in self.parts)
        if total != Decimal(str(self.total_pts)):
            raise ValueError(
                f"Part budgets total {total}; required {self.total_pts:g}."
            )
        if self.nonblank_floor.resolve(self.total_pts) > Fraction(str(self.total_pts)):
            raise ValueError("Nonblank floor exceeds the question budget.")
        segments = {segment.id for segment in self.answer_segments}
        if len(segments) != len(self.answer_segments):
            raise ValueError("Duplicate reference-answer segment ID.")
        for part in self.parts:
            if not part.label and (len(self.parts) != 1 or part.stem is not None):
                raise ValueError(
                    "An unnumbered question needs one part with null label and stem."
                )
            references = {
                *part.answer_refs,
                *(ref for step in part.steps for ref in step.answer_refs),
            }
            if references - segments:
                raise ValueError(
                    f"{part.id}: missing referenced answer segments {sorted(references - segments)}."
                )
        return self


class AssignmentRubric(Frozen):
    schema_version: Literal[2]
    assignment_id: Key
    questions: tuple[PartRubric, ...]

    @model_validator(mode="after")
    def unique_ids(self):
        if len({question.id for question in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique within the assignment.")
        return self


_ALT = re.compile(
    r"另类解法|其它解法|其他(?:正确|有效)?(?:解法|方法)|另解|不同(?:的)?(?:解法|方法)|非(?:标答|标准)(?:解法|方法)?|不(?:按|用|使用)(?:标答|标准|指定)(?:解法|方法)?|alternat(?:e|ive)\s+(?:valid\s+)?(?:methods?|solutions?)",
    re.I,
)
_AMOUNT = re.compile(
    r"(\d+(?:\.\d+)?\s*/\s*[1-9]\d*\s*(?:分(?!之)|points?)?|\d+(?:\.\d+)?\s*%|一半|半分|[二三四五六七八九十]分之[一二三四五六七八九]|(?:\d+(?:\.\d+)?|\.\d+)\s*(?:分(?!之)|points?)|零分)",
    re.I,
)
_SHORT_RESPONSE = re.compile(
    r"判断.{0,20}(?:真假|正误|正确与否|是否正确)|是否(?:正确|成立)|真假|true.{0,8}false|选择正确|select (?:the|all)",
    re.I,
)
_REQUIRES_REASON = re.compile(
    r"证明|推理过程|推导|论证|给出理由|说明理由|说明原因|解释原因|写出.{0,5}过程|show (?:your )?work|justify|prove|explain why",
    re.I,
)
_DEMANDS_REASON = re.compile(
    r"(?:并|须|需|且|必须|同时|给出|写出).{0,10}(?:说明|解释|理由|推导|推理|证明)|(?:provide|give|show|justify|explain).{0,14}(?:reason|proof|work|why)",
    re.I,
)


def check_response_obligation(stem, criterion, parts):
    if not _SHORT_RESPONSE.search(stem) or _REQUIRES_REASON.search(
        stem + " " + criterion
    ):
        return
    for part in parts:
        for step in part.steps:
            if _DEMANDS_REASON.search(step.criterion):
                raise ValueError(
                    f"{part.label or part.id}: the source requests only the decision. "
                    "A correct selection or true/false answer earns its allocation. "
                    "Remove invented proof requirements from the scored steps; keep derivations in the reference answer."
                )


_REQUIRED = re.compile(
    r"(?:必须|限定|要求|请|务必|只能|须)\s*(?:用|使用|采用).{1,40}?(?:法|定理|公式)|(?:^|[。；;\n(）)])\s*用.{1,28}?法(?:求|证|解|计算)|\b(?:must use|using (?:the )?method of|required method)\b",
    re.I,
)


def _requires_method(text):
    for clause in re.split(r"[，,。；;\n]", text or ""):
        for match in _REQUIRED.finditer(clause):
            if re.search(r"(?:不|并非|没有|无需|不必)\s*$|\bnot\s+$", clause[:match.start()], re.I):
                continue
            if not re.search(r"任意|任何|自选|自由选择|不限|any method", match[0], re.I):
                return True
    return False


def parse_amount(token: str) -> Amount:
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", token))
    if text in ("一半", "半分", "零分"):
        return (
            Amount(fraction="1/2")
            if text == "一半"
            else Amount(points=0.5 if text == "半分" else 0)
        )
    if "分之" in text:
        denominator, numerator = text.split("分之")
        digits = "零一二三四五六七八九十"
        return Amount(fraction=f"{digits.index(numerator)}/{digits.index(denominator)}")
    unit = re.search(r"分$|points?$", text, re.I)
    number = text[: unit.start()] if unit else text
    if "/" in number:
        f = Fraction(number)
        return (
            Amount(points=float(f))
            if unit
            else Amount(fraction=f"{f.numerator}/{f.denominator}")
        )
    if number.endswith("%"):
        f = Fraction(number[:-1]) / 100
        return Amount(fraction=f"{f.numerator}/{f.denominator}")
    if not unit:
        raise ValueError("Specify absolute points or a fraction of the part maximum.")
    return Amount(points=float(number))


_ZERO_AWARD = r"不得分|不给分|不予(?:给)?分|不计分|不记分|no (?:credit|marks?|points?)"
_FULL_AWARD = r"满分(?!\s*(?:的|[数值]|(?:为|是|[:：])?\s*\d+\s*分))|full (?:credit|marks)"
_POLICY_TOKEN = re.compile(rf"(?P<amount>{_AMOUNT.pattern})|(?P<zero>{_ZERO_AWARD})|(?P<full>{_FULL_AWARD})", re.I)
_LOSS_CAP = re.compile(r"(?:(?:累计|合计|一共|总共)?(?:最多|至多|最高)|上限(?:为)?|累计|合计)\s*(?:可)?扣(?:除)?\s*$|"
                       r"(?:累计|总)扣分(?:上限)?(?:为|是)?\s*$|(?:maximum|total|cumulative) deduction(?: of)?\s*$", re.I)


_NOT_FULL = re.compile(r"(?:不(?:能|可|允许|应|得)?(?:给予|给|予|得|计|获得)?\s*满分|"
                       r"(?:not(?: (?:given|receive|award))?|no)\s+full (?:credit|marks))", re.I)


class UninterpretedAlternative(ValueError):
    """A clause needs semantic interpretation; explicit contradictions still fail."""


def _alternative_fields(text):
    """Parse only the fields actually stated by the teacher."""
    values = {}
    normalized = unicodedata.normalize("NFKC", text)
    # These are the complete sentences emitted by alternative_display. Match
    # the whole form: editing one displayed amount must not require AI, while
    # different wording/conditions still follow the ordinary policy reader.
    number = r"(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?"
    fixed = re.fullmatch(
        rf"(?:Alternative methods receive (?P<en>{number}) points|其他解法按\s*(?P<zh>{number})\s*分计)[。.]?",
        normalized.strip(), re.I)
    if fixed:
        amount = Amount(points=float(fixed["en"] or fixed["zh"]))
        return {"maximum": amount, "minimum": amount}
    display = re.fullmatch(
        rf"(?:Other correct methods can earn all|Alternative methods earn up to) (?P<maximum>{number}) points"
        rf"(?:; deduct (?P<deduct_per_error>{number}) points per independent error)?"
        rf"(?:; retain at least (?P<minimum>{number}) points)?"
        rf"(?:; deduct at most (?P<max_deduction>{number}) points in total)?[。.]?",
        normalized.strip(), re.I)
    if display:
        return {name: Amount(points=float(value)) if name in {"maximum", "minimum"} else float(value)
                for name, value in display.groupdict().items() if value is not None}
    for match in _POLICY_TOKEN.finditer(normalized):
        prefix = normalized[:match.start()]
        clause = re.split(r"[，,；;。\n]|\.(?=\s|$)", prefix)[-1].casefold()
        token = match.group()
        if match["full"]:
            if re.search(r"(?:[/％%]\d*的?|分之[一二三四五六七八九]的?|of(?: the)?)\s*$", clause):
                continue
            if _NOT_FULL.search(clause + token):
                continue
            field, value = "maximum", Amount(fraction="1/1")
        elif match["zero"]:
            field, value = "maximum", Amount(points=0)
        elif re.search(r"[-−负]\s*$", clause):
            raise ValueError("Scoring amounts cannot be negative.")
        elif _LOSS_CAP.search(clause):
            amount = parse_amount(token)
            if amount.points is None:
                raise ValueError("Specify the cumulative deduction cap in points.")
            field, value = "max_deduction", amount.points
        elif re.search(r"(?:扣(?:除)?|deduct)\s*$", clause):
            amount = parse_amount(token)
            if amount.points is None or amount.points <= 0:
                raise ValueError("Give a positive absolute deduction per error.")
            field, value = "deduct_per_error", amount.points
        elif re.search(r"最低|保底|至少|minimum|floor", clause):
            field, value = "minimum", parse_amount(token)
        elif (
            re.search(
                r"满分|最多|最高|最贵|给|至多|上限|封顶|maximum|up to|capped|worth|得|计|为|0分$|按",
                clause,
            )
            or parse_amount(token).points == 0
            or _ALT.search(clause)
        ):
            field, value = "maximum", parse_amount(token)
        else:
            raise UninterpretedAlternative(
                "Cannot determine whether this amount is a cap, floor or deduction."
            )
        if field in values and values[field] != value:
            raise ValueError(f"Conflicting alternative {field}.")
        values[field] = value
    if not values and not _NOT_FULL.search(text):
        if re.search(r"同等(?:给分|评分|待遇)|等同(?:于)?满分", text):
            values["maximum"] = Amount(fraction="1/1")
        else:
            raise UninterpretedAlternative("Unclear alternative method policy.")

    return values


def read_alternative(text: str, *, maximum: float, fallback: Alternative | None = None) -> Alternative:
    fields = _alternative_fields(text)
    return _checked_alternative(fallback or Alternative(), fields, text, maximum)


def _checked_alternative(policy, values, text, maximum):
    policy = Alternative.model_validate(
        {**policy.model_dump(), **values, **({"use_primary": False} if values else {}), "source_quote": text}
    )
    if (
        not 0
        <= policy.minimum.resolve(maximum)
        <= policy.maximum.resolve(maximum)
        <= Fraction(str(maximum))
    ):
        raise ValueError("Alternative minimum, maximum and part budget conflict.")
    if _NOT_FULL.search(text) and policy.maximum.resolve(maximum) == Fraction(str(maximum)):
        raise UninterpretedAlternative("Specify a maximum below full credit for the restricted alternative.")
    return policy


def alternative_clauses(text):
    # Keep a policy's monetary continuations together across punctuation.
    # A new named part or an ordinary-rule heading ends the previous scope.
    text = text or ""
    spans = []
    active = False
    for item in re.finditer(r"(?:(?![，,、]\s*(?:本题|整题|非空|只要有作答))[^。；;\n])+", text):
        clause = item.group().strip()
        if _ALT.search(clause):
            spans.append(item.span())
            active = True
        elif active and re.match(
            r"(?:每(?:个?独立)?错|每[一每]?处|累计|合计|至多扣|最多扣|最高扣|最低|保底|"
            r"deduct\b|maximum deduction\b|minimum\b)", clause, re.I
        ):
            spans[-1] = (spans[-1][0], item.end())
        else:
            active = False
    return [text[start:end].strip() for start, end in spans]


def _main_clause(clause):
    marker = _ALT.search(clause)
    prefix = clause[:marker.start()] if marker else ""
    return prefix if re.search(r"[，,:：]|分|points?\b", prefix, re.I) else ""


def ordinary_criterion(text):
    for clause in alternative_clauses(text):
        text = text.replace(clause, _main_clause(clause), 1)
    return text


def _method_scope_check(teacher, rubric):
    from backend.services.teacher_point_allocations import teacher_policy_issue
    targets = [{"id": p.id, "label": canonical_label(p.label, rubric.label),
                "total_pts": p.total_pts, "alternative": p.alternative.model_dump(mode="json")}
               for p in sorted(rubric.parts, key=lambda part: part.id)]
    return teacher_policy_issue("method_scope", teacher, targets)


def _needs_method_interpretation(teacher, rubric):
    """Only isolated, directly readable monetary instructions can bind without context."""
    if not teacher:
        return False
    from backend.services.question_structure import _allocation_marker_pattern
    if any(p.alternative.use_primary for p in rubric.parts):
        return True
    clauses = alternative_clauses(teacher)
    for clause in clauses:
        marker = _ALT.search(clause)
        prefix = clause[:marker.start()].strip(" ：:\t")
        if prefix and not any(p.label and re.fullmatch(_allocation_marker_pattern(p.label), prefix, re.I)
                              for p in rubric.parts):
            return True
        try:
            _alternative_fields(clause)
        except UninterpretedAlternative:
            return True
    # A teacher can describe a distinct method without using a known method name.
    return any(quote in teacher and not any(quote in clause for clause in clauses)
               for p in rubric.parts for quote in p.alternative.field_sources.values())


def primary_rule_text(teacher, rubric, *, interpreted_methods):
    if not interpreted_methods:
        return ordinary_criterion(teacher)
    # Keep examples and contextual conditions. Only citations that actually fund
    # a distinct alternative field are excluded from the primary allocations.
    from backend.services.math_source_evidence import match_source_quote
    quotes = {q for part in rubric.parts for q in part.alternative.field_sources.values()}
    for quote in sorted(quotes, key=len, reverse=True):
        if match := match_source_quote(teacher, quote):
            teacher = teacher.replace(match.text, " ")
    return teacher


def _teacher_alternative_fields(text, proposed):
    """Recognized amounts override the proposal. Semantic-only wording needs source evidence."""
    try:
        fields = _alternative_fields(text)
    except UninterpretedAlternative:
        if not proposed.field_sources:
            raise
        fields = {}
        # Still bind each independently recognizable clause deterministically.
        for clause in re.split(r"[。；;，,\n]", text):
            if clause.strip():
                try:
                    for name, amount in _alternative_fields(clause).items():
                        if name in fields and fields[name] != amount:
                            raise ValueError(f"Conflicting alternative {name}.")
                        fields[name] = amount
                except UninterpretedAlternative:
                    continue
    from backend.services.math_source_evidence import match_source_quote
    for name, quote in proposed.field_sources.items():
        if match_source_quote(text, quote):
            try:
                recognized = _alternative_fields(quote)
            except UninterpretedAlternative:
                recognized = {}
            if recognized and name not in recognized:
                continue
            value = getattr(proposed, name)
            if value is not None:
                fields.setdefault(name, value)
    if not fields and not _NOT_FULL.search(text):
        raise UninterpretedAlternative("Identify each explicit teacher field and quote the supporting clause.")
    return fields


def canonical_label(label, question_label=None):
    value = unicodedata.normalize("NFKC", label or "").strip().casefold()
    if question_label:
        prefix = re.escape(
            unicodedata.normalize("NFKC", str(question_label)).strip().casefold()
        )
        value = re.sub(rf"^{prefix}\s*(?=\()", "", value)
    match = re.fullmatch(
        r"(?:第\s*)?(?:小[问题]|(?:sub)?part\s+)?\(?([a-z0-9一二三四五六七八九十]+)\)?(?:\s*(?:小[问题]|问))?",
        value,
    )
    if not match:
        return value
    token = match[1]
    digits = "零一二三四五六七八九"
    if "十" in token:
        tens, _, units = token.partition("十")
        if (not tens or tens in digits) and (not units or units in digits):
            return str(
                (digits.index(tens) if tens else 1) * 10
                + (digits.index(units) if units else 0)
            )
    return str(digits.index(token)) if len(token) == 1 and token in digits else token


def _base_unit(parts, teacher):
    """Primary awards use the teacher's increment, or the finest required division of one point."""
    from math import gcd
    from functools import reduce

    stated = re.search(
        r"(?:最小(?:给分|计分|评分)?(?:单位|粒度)|(?:给分|计分|评分)粒度)\s*(?:为|是|[:：])?\s*(\d+(?:\.\d+)?)\s*分"
        r"|以\s*(\d+(?:\.\d+)?)\s*分\s*为(?:给分|计分|评分)?单位", teacher or "")
    values = [Decimal(str(item.total_pts)) for part in parts for item in part.steps]
    values += [Decimal(str(item.deduct_pts)) for part in parts for item in part.deductions]
    values += [Decimal(str(part.total_pts)) for part in parts]
    if stated:
        unit = Decimal(stated[1] or stated[2])
        if unit <= 0 or any(value % unit != 0 for value in values):
            raise ValueError(f"Ordinary step budgets and deductions must use the teacher's {unit}-point increment.")
        return float(unit)
    # Derived caps and follow-through are fractions of an award and do not
    # change its face value. The settlement engine applies them afterwards.
    places = max(0, *(-value.as_tuple().exponent for value in values))
    scale = 10 ** places
    return float(Decimal(reduce(gcd, (int(value * scale) for value in values), scale)) / scale)


def bind_alternative(part, *, label, stem, structure, floor, question_points, teacher, override, binary=False):
    """Bind each field once for both a model proposal and a teacher's edited text."""
    from backend.services.question_structure import _allocation_marker_pattern

    labels = [item["label"] for item in structure.get("subparts", [])]
    shared_stem = structure.get("shared_stem", "") if labels else ""
    teacher_clauses = []
    ordinary = ordinary_criterion(teacher)
    for clause in alternative_clauses(teacher):
        named = [name for name in labels if re.search(_allocation_marker_pattern(name), clause, re.I)]
        if not named or label in named:
            teacher_clauses.append(clause)
    teacher_method = ""
    for clause in re.split(r"[。；;\n]", ordinary):
        # Only explicit requirements placed on the student constrain another method.
        if _requires_method(clause):
            named = [name for name in labels if re.search(_allocation_marker_pattern(name), clause, re.I)]
            if not named or label in named:
                teacher_method = clause.strip()
                break
    proposed = part.alternative
    policy_text = "；".join(clause[_ALT.search(clause).start():] for clause in teacher_clauses)
    fields = _teacher_alternative_fields(policy_text, proposed) if policy_text else {}
    if override is not None:
        fields.update(_teacher_alternative_fields(override, proposed))
    source = override or "；".join(teacher_clauses)
    restriction = shared_stem if _requires_method(shared_stem) else stem if _requires_method(stem) else teacher_method
    inferred = False
    share = floor / Fraction(str(question_points))
    part_floor = share * Fraction(str(part.total_pts))
    # Materialize exact decimal awards (including zero); keep the exact fraction
    # for recurring values rather than changing a teacher's award by rounding.
    decimal_points = float(part_floor)
    share_amount = (Amount(points=decimal_points) if Fraction(str(decimal_points)) == part_floor
                    else Amount(fraction=f"{share.numerator}/{share.denominator}"))
    if restriction and "maximum" not in fields:
        fields["maximum"] = share_amount
        fields.setdefault("minimum", share_amount)
        inferred = bool(source)
    elif "maximum" not in fields and proposed.maximum.resolve(part.total_pts) < part_floor:
        raise ValueError(f"{part.id}: AI alternative.maximum must be between its share of the "
                         f"nonblank floor ({float(part_floor):g}) and its total ({part.total_pts:g}).")
    from backend.services.math_source_evidence import match_source_quote
    sources = {key: quote for key, quote in proposed.field_sources.items()
               if key in fields and source and match_source_quote(source, quote)}
    # An explicit per-error rate applies to each independent error until the
    # stated floor. An extra cumulative cap would silently change that rate.
    if "deduct_per_error" in fields and "max_deduction" not in fields:
        fields["max_deduction"] = None
    defaults = Alternative(field_sources=sources, maximum=proposed.maximum,
                           minimum=Amount(points=0) if proposed.inferred_method_cap else proposed.minimum,
                           deduct_per_error=proposed.deduct_per_error or (part.total_pts if binary else None),
                           max_deduction=proposed.max_deduction)
    fields["inferred_method_cap"] = inferred
    return _checked_alternative(defaults, fields, source or restriction or "", part.total_pts)


_RESULT_ONLY = re.compile(
    r"(?:只需|只须|仅需|只填|只写|仅填写|仅给出)\s*(?:最终|最后)?(?:结果|答案|数值)|"
    r"(?:求|确定|计算|统计)[^。！？\n]{0,75}(?:语句的?(?:频度|执行次数)|执行了?多少次)|"
    r"\b(?:final (?:answer|value) only|(?:determine|find|give) the (?:frequency|execution count) "
    r"of the (?:@[- ]marked|marked) statement)\b", re.I,
)


# A shared instruction followed by a list of inputs is source evidence of a
# repeated task. Local instructions can introduce different demands or weights.
_PARALLEL_LIST = re.compile(r"下列|以下|各(?:个|项|式|题|句|程序|函数)|分别|逐[一项个]|\b(?:each|following)\b", re.I)
_TASK_VERB = re.compile(
    r"计算|求出|求解|求值|判断|确定|判定|证明|简化|化简|写出|指出|列出|翻译|分类|画出|解释|说明|推导|设计|分析|比较|"
    r"(?:^|[，。；：\s])求|\b(?:calculate|compute|solve|evaluate|determine|decide|classify|prove|"
    r"simplify|identify|translate|find|state|derive|explain|compare|sketch|design|justify|show)\b", re.I)
_WEIGHT_IN_SOURCE = re.compile(
    r"(?:\d|[零一二三四五六七八九十两半])\s*(?:分(?![钟子母解析布配式])|points?\b|marks?\b|pts?\b|[%％])|"
    r"权重|加权|占比|分值|配分|加倍|权数|\b(?:weights?|weighted|double credit|extra credit)\b", re.I)


def parallel_part_budgets(problem):
    """Allocate unweighted parallel inputs in source order, using displayable hundredths."""
    structure = problem.get("question_structure") or {}
    parts = structure.get("subparts") or []
    if len(parts) < 2 or problem.get("teacher_subpart_points"):
        return {}
    shared = structure.get("shared_stem", "")
    # A whole-question maximum does not prescribe relative part weights.
    header = re.sub(r"(?:本题|整题|全题)?(?:满分|共计|总分)\s*[:：]?\s*[\d.]+\s*分|"
                    r"\b(?:total(?: of)?|out of)\s*[\d.]+\s*(?:points?|marks?)\b", "", shared, flags=re.I)
    source = " ".join([header, problem.get("criterion") or "", *(part["stem"] for part in parts)])
    if _WEIGHT_IN_SOURCE.search(source):
        return {}
    if not (_PARALLEL_LIST.search(shared) and _TASK_VERB.search(shared)):
        return {}
    if any(_TASK_VERB.search(part["stem"]) for part in parts):
        return {}
    hundredths = Decimal(str(problem.get("max_score") or 10)) * 100
    if hundredths != hundredths.to_integral_value() or hundredths < len(parts):
        return {}
    base, remainder = divmod(int(hundredths), len(parts))
    return {part["label"]: (base + (index < remainder)) / 100 for index, part in enumerate(parts)}


def _ground_deduction_schedule(rubric, teacher):
    """Only store literal citations; the independent verifier checks each field against the full document."""
    from backend.services.math_source_evidence import match_source_quote

    def ground(item):
        if not item.source_quote:
            return item
        match = match_source_quote(teacher, item.source_quote)
        return item.model_copy(update={"source_quote": match.text if match else ""})

    parts = []
    for part in rubric.parts:
        fields = {key: ground(value) for key in ("max_primary_loss", "unanswered_loss")
                  if (value := getattr(part, key)) is not None}
        fields["deductions"] = tuple(ground(rule) for rule in part.deductions)
        parts.append(part.model_copy(update=fields))
    return rubric.model_copy(update={"parts": tuple(parts)})


def bind_parts(rubric: PartRubric, problem: dict, *, previous: PartRubric | None = None, language="zh",
               verified_policy_ids=(), verified_policy_checks=()) -> PartRubric:
    """Bind the model proposal to known question scope and authoritative teacher text."""
    from backend.services.question_structure import _allocation_marker_pattern, scoring_stem
    from backend.services.math_source_evidence import match_source_quote

    from backend.services.true_false_answers import is_decision_only

    structure = problem.get("question_structure") or {}
    parts = structure.get("subparts") or []
    labels = [p["label"] for p in parts] or [""]
    maximum = float(problem.get("max_score") or 10)
    total = sum(Decimal(str(p.total_pts)) for p in rubric.parts)
    if total != Decimal(str(maximum)) or rubric.total_pts != maximum:
        raise ValueError(f"Part budgets total {total}, required {maximum:g}.")
    if rubric.nonblank_floor.resolve(maximum) > Fraction(str(maximum)):
        raise ValueError("Nonblank floor exceeds question maximum.")
    text = problem.get("criterion") or ""
    teacher = (
        text
        if problem.get("criterion_source") != "ai"
        and "criterion" not in (problem.get("ai_completion_provenance") or {})
        else ""
    )
    shared = (problem.get("shared_teacher_criterion") or
              (problem.get("material_provenance") or {}).get("criterion", {}).get("scope") in {"overall", "group"})
    has_part_policy = any(p.max_primary_loss or p.unanswered_loss for p in rubric.parts)
    audited_source = ""
    if teacher and all(p.deductions and not p.steps for p in rubric.parts):
        grounded = _ground_deduction_schedule(rubric, teacher)
        prior_audit = any(check.get("policy_type") == "shared_primary_deductions" for check in verified_policy_checks)
        if shared or has_part_policy or prior_audit or grounded != rubric:
            audited_source = teacher
            rubric = grounded
        # Keep the authoritative text available if a private allocation cannot be matched locally.
        rubric = rubric.model_copy(update={"teacher_rubric": teacher})
    proposed = {
        canonical_label(p.label, problem.get("number")): p for p in rubric.parts
    }
    wanted = {canonical_label(label) for label in labels}
    missing = wanted - proposed.keys()
    if missing or proposed.keys() != wanted or len(proposed) != len(rubric.parts):
        raise ValueError(
            f"Missing subparts: {', '.join(sorted(missing)) or 'none'}. Required labels: {labels}."
        )
    if not teacher and any(p.alternative.use_primary for p in rubric.parts):
        raise ValueError("Without a supplied teacher rubric use the independent alternative policy.")
    interpret_methods = _needs_method_interpretation(teacher, rubric)
    overrides = {(item["label"], item["stem"]): item.get("binding_text", item["text"])
                 for item in (problem.get("alternative_rules") or {}).values()}
    if interpret_methods:
        bound = []
        for index, label in enumerate(labels):
            part = proposed[canonical_label(label)]
            policy = part.alternative
            override = overrides.get((label or None, parts[index]["stem"] if parts else None))
            if any(not match_source_quote(teacher, quote) and not (override and match_source_quote(override, quote))
                   for quote in (policy.source_quote, *policy.field_sources.values()) if quote):
                raise ValueError("Cite the original teacher wording for the alternative policy.")
            if override is not None:
                try:
                    fields = _teacher_alternative_fields(override, policy)
                except UninterpretedAlternative:
                    if not policy.use_primary:
                        raise
                    policy = Alternative(use_primary=True, source_quote=override)
                else:
                    policy = _checked_alternative(policy, fields, override, part.total_pts)
            if not 0 <= policy.minimum.resolve(part.total_pts) <= policy.maximum.resolve(part.total_pts) <= Fraction(str(part.total_pts)):
                raise ValueError("Alternative minimum, maximum and part budget conflict.")
            part = part.model_copy(update={"alternative": policy})
            proposed[canonical_label(label)] = part
            bound.append(part)
        rubric = rubric.model_copy(update={"parts": tuple(bound)})
    ordinary = primary_rule_text(teacher, rubric, interpreted_methods=interpret_methods)
    expected = dict(problem.get("teacher_subpart_points") or {})
    parallel = parallel_part_budgets(problem)
    from backend.services.math_rubric_plan import _FLOOR_RULE, _source_clauses
    teacher_primary = any(not _FLOOR_RULE.fullmatch(clause) for clause in _source_clauses(ordinary))
    from backend.domain.question_types import normalize_question_type
    inherited_mode = (problem.get("rubric_generation_preferences") or {}).get("primary_scoring_mode")
    if not teacher_primary and inherited_mode == "steps" and any(part.deductions for part in rubric.parts):
        raise ValueError("Use funded primary steps to match the supplied assignment rubrics.")
    inherited_deductions = inherited_mode == "deductions"
    if not teacher_primary and inherited_deductions and any(part.steps or not part.deductions for part in rubric.parts):
        raise ValueError("Use primary deduction rules for every part to match the supplied assignment rubrics.")
    if (not teacher_primary and not inherited_deductions and normalize_question_type(problem.get("type") or "") != "推理题"
            and any(part.deductions for part in rubric.parts)):
        raise ValueError("For AI-generated primary rubrics use funded steps, not deductions. "
                         "Preserve teacher-specified modes; proof deduction ledgers are validated separately.")
    # Source clauses constrain individual fields. A subtotal, a step budget and a
    # conditional award in the same sentence are three different quantities.
    per_part = PER_PART_POINTS.search(ordinary)
    if per_part:
        for label in labels:
            expected.setdefault(label, per_part[1])
    for label in filter(None, labels):
        marker = _allocation_marker_pattern(label)
        declared = re.search(
            marker + r"\s*(?:满分|共计|共|计|占|为)?\s*(\d+(?:\.\d+)?)\s*分", ordinary
        )
        if declared:
            expected.setdefault(label, declared[1])
        sequence = re.search(
            marker + r"\s*(?:按|分步为)\s*([\d.]+(?:[、,，]\s*[\d.]+)+)\s*分", ordinary
        )
        if sequence:
            stated = [Decimal(n.strip()) for n in re.split("[、,，]", sequence[1])]
            actual = [
                Decimal(str(step.total_pts))
                for step in proposed[canonical_label(label)].steps
            ]
            if stated != actual:
                raise ValueError(
                    f"{label}: preserve ordered teacher step budgets {sequence[1]}."
                )
    check_response_obligation(problem.get("stem", ""), teacher, rubric.parts)
    from backend.services.teacher_point_allocations import TeacherPolicyUnresolved, validate_teacher_point_items
    allocation_policies = []
    anchors = validate_teacher_point_items(rubric, ordinary, allocation_policies=allocation_policies,
                                          shared_source=audited_source)
    if teacher_primary:
        for part in rubric.parts:
            for item in (*part.steps, *part.deductions):
                if item.source_quote and (part.id, item.id) not in anchors and not match_source_quote(teacher, item.source_quote):
                    if teacher.count(item.source_quote) > 1:
                        raise ValueError(
                            f"{part.id}/{item.id}: repeated text cannot identify one rule. "
                            "For each repeated award use a unique rubric:N-M range including both "
                            "its solution step and its score, not the score line alone."
                        )
                    raise ValueError(f"{part.id}/{item.id}: quote one original teacher passage or cite its rubric line address.")
    if interpret_methods:
        allocation_policies.append(_method_scope_check(teacher, rubric))
    teacher_follow_through = set()
    # Collect ordinary binding errors before spending a model call on this candidate.
    pending_policy = None
    try:
        capped_rules = verify_teacher_numbers(teacher, rubric, maximum, anchors=anchors, allocation_policies=allocation_policies,
                                             verified_policy_ids=verified_policy_ids,
                                             follow_through_targets=teacher_follow_through, verified_policy_checks=verified_policy_checks)
    except TeacherPolicyUnresolved as exc:
        pending_policy = exc
        capped_rules = {}
    gaps = list(rubric.teacher_gaps) if teacher else []
    from backend.services.teacher_point_allocations import bind_step_conditions, teacher_award_splits
    conditions, unresolved = bind_step_conditions(rubric.parts, ordinary, anchors)
    gaps.extend(unresolved)
    mentioned = {
        label
        for label in labels
        if label and re.search(_allocation_marker_pattern(label), ordinary, re.I)
    }
    if (
        mentioned
        and len(mentioned) < len(labels)
        and not re.search(
            r"每(?:一|个)?小问|各(?:小)?问|all parts|each part", ordinary, re.I
        )
    ):
        gaps.append(
            "教师标准未明确涵盖的小问 / Parts without an explicit teacher rule: "
            + ", ".join(label for label in labels if label not in mentioned)
        )
    binary = is_decision_only(problem.get("stem", ""), teacher)
    shared_stem = structure.get("shared_stem", "") if parts else problem.get("stem", "")
    prior_parts = {part.id: part for part in previous.parts} if (
        previous and scoring_stem(previous.stem) == scoring_stem(shared_stem) and previous.total_pts == maximum
        and previous.nonblank_floor.resolve(maximum) == rubric.nonblank_floor.resolve(maximum)
    ) else {}
    fixed = []
    missing_rates = []
    for index, label in enumerate(labels):
        p = proposed[canonical_label(label)]
        if p.id in capped_rules:
            p = p.model_copy(update={"deductions": tuple(
                rule.model_copy(update={"max_deduction": capped_rules[p.id][rule.id]})
                if rule.id in capped_rules[p.id] else rule for rule in p.deductions
            )})
        if label in parallel and Decimal(str(parallel[label])) != Decimal(str(p.total_pts)):
            raise ValueError(f"Shared task with unweighted parallel parts: use budgets {parallel}. "
                             "Adjust the steps and policies under each part to its budget.")
        if label in expected and Decimal(str(expected[label])) != Decimal(
            str(p.total_pts)
        ):
            raise ValueError(
                f"Teacher assigned {label} {expected[label]} points; restore that budget."
            )
        stem = parts[index]["stem"] if parts else problem.get("stem", "")
        instruction = shared_stem + "\n" + stem if parts else stem
        result_only = (not teacher_primary and not binary and len(p.steps) == 1 and _RESULT_ONLY.search(instruction)
                       and not _REQUIRES_REASON.search(instruction) and not _requires_method(instruction)
                       and not re.search(r"过程|理由|说明|步骤|并(?:给出|分析|比较|绘|画)|"
                                         r"\b(?:reasoning|derivation|explain|steps|and (?:show|give|compare))\b|"
                                         r"(?:不能|不可|不得|不要|禁止|勿)\s*(?:只|仅)|\bnot\s+(?:the\s+)?final",
                                         instruction, re.I))
        override = overrides.get((label or None, stem if parts else None))
        if interpret_methods:
            policy = p.alternative
        else:
            policy = bind_alternative(p, label=label, stem=stem, structure=structure,
                floor=rubric.nonblank_floor.resolve(maximum), question_points=maximum, teacher=teacher,
                override=override, binary=binary)
        prior = prior_parts.get(p.id)
        identity = parts[index].get("subpart_id") if parts else None
        same_part = prior and (
            prior.subpart_id == identity if prior.subpart_id and identity else prior.label == (label or None))
        # Unchanged words such as "use part (2)" can name a different target
        # after renumbering. Reuse only when their source identities also agree.
        same_references = not (prior and parts) or {
            canonical_label(item.label): item.subpart_id for item in previous.parts
            if item.label and re.search(_allocation_marker_pattern(item.label), instruction, re.I)
        } == {
            canonical_label(item["label"]): item.get("subpart_id") for item in parts
            if re.search(_allocation_marker_pattern(item["label"]), instruction, re.I)
        }
        if (not interpret_methods and same_part and same_references and scoring_stem(prior.stem) == scoring_stem(stem if parts else None)
                and prior.total_pts == p.total_pts and prior.alternative.source_quote == policy.source_quote
                and prior.alternative.inferred_method_cap == policy.inferred_method_cap):
            # A semantic edit of the main rubric is not an edit of the other
            # route. Rebind its saved values to current teacher constraints.
            policy = bind_alternative(prior, label=label, stem=stem, structure=structure,
                floor=rubric.nonblank_floor.resolve(maximum), question_points=maximum, teacher=teacher,
                override=overrides.get((label or None, stem if parts else None)), binary=binary)
        if policy.needs_rate(p.total_pts):
            missing_rates.append(p.id)
        if anchors:
            def bind_item(item):
                anchor = anchors.get((p.id, item.id))
                if anchor is None:
                    return item
                condition, quote = anchor
                # The condition seen by the expert is the teacher's own target,
                # even when a proposal paraphrased or mislabeled the matching leaf.
                return item.model_copy(update={"criterion": condition, "source_quote": quote})
            p = p.model_copy(update={
                "steps": tuple(bind_item(item) for item in p.steps),
                "deductions": tuple(bind_item(item) for item in p.deductions),
            })
        if not teacher_primary:
            p = p.model_copy(
                update={
                    **({"origin_overrides": {**p.origin_overrides, "criterion": "ai"}} if teacher else {}),
                    "steps": tuple(
                        step.model_copy(update={"source_quote": ""}) for step in p.steps
                    ),
                    "deductions": tuple(
                        rule.model_copy(update={"source_quote": ""})
                        for rule in p.deductions
                    ),
                }
            )
        # New snapshots materialize the conditional award before any student
        # work is seen. Immutable historic snapshots can still contain a rate.
        normalized_steps = []
        for step in p.steps:
            step = step.model_copy(update={"required_conditions": conditions.get((p.id, step.id), ())})
            if result_only:
                # The accepted answer owns the result. A second generated
                # formula in the only funded leaf can disagree at a boundary.
                criterion = ("按题设给出与本问标答等价的结果，满足题目规定的范围、形式与精度。"
                             if language == "zh" else "Give a result equivalent to the adopted answer for this "
                             "part over the stated domain, in the requested form and precision.")
                step = step.model_copy(update={"criterion": criterion})
            if step.code_output and (p.id, step.id) not in teacher_follow_through:
                normalized_steps.append(step.model_copy(update={"follow_through_pts": 0, "follow_through_keep": None}))
                continue
            award = step.follow_through_award(ai_default=not teacher_primary)
            if rubric.follow_through_strictness is not None and (p.id, step.id) not in teacher_follow_through:
                award = Fraction((Decimal(str(step.total_pts)) * (100 - rubric.follow_through_strictness) / 100)
                                 .quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            if Fraction(str(float(award))) == award:
                step = step.model_copy(update={"follow_through_pts": float(award), "follow_through_keep": None})
            normalized_steps.append(step)
        fixed.append(
            p.model_copy(
                update={
                    "label": label or None,
                    "subpart_id": parts[index].get("subpart_id") if parts else None,
                    "stem": stem if parts else None,
                    "alternative": policy,
                    "steps": tuple(normalized_steps),
                }
            )
        )
    if missing_rates:
        raise MissingAlternativeRates(missing_rates)
    if pending_policy:
        raise pending_policy
    return rubric.model_copy(
        update={
            "id": problem.get("q_id") or rubric.id,
            "label": str(problem.get("number") or ""),
            "stem": (
                (structure.get("shared_stem") or "")
                if parts
                else problem.get("stem", "")
            ),
            "teacher_rubric": teacher or None,
            "rubric_origin": "teacher" if teacher else "ai",
            "parts": tuple(fixed),
            "base_unit_pts": _base_unit(fixed, teacher),
            "teacher_gaps": tuple(dict.fromkeys(gaps)),
            "supplemented_primary": rubric.supplemented_primary or bool(teacher and any(teacher_award_splits(fixed))),
            "low_confidence": rubric.low_confidence,
        }
    )


def has_explicit_scoring_policy(stem, maximum):
    """Keep the existing source-policy boundary, excluding a standalone total."""
    stem = unicodedata.normalize("NFKC", stem)
    def is_maximum(amount):
        try:
            return Decimal(amount) == Decimal(str(maximum))
        except InvalidOperation:
            return False

    def step_scope(prefix):
        # The step marker can precede its entire criterion, not just the amount.
        return re.search(r"(?:第[\d一二三四五六七八九十]+步|每(?:一)?步|步骤\s*\d*|\bstep\s+\w+)"
                         r"[^。;；\n]*$", prefix, re.I)

    explicit_total = re.compile(
        r"(?:(?:本题|该题|此题|整题|全题|本小问)\s*)?(?:满分|总分|共计|共)\s*[:：为是]?\s*"
        r"(?P<cn>\d+(?:\.\d+)?)\s*分(?=$|[。;；，,\s)\]])|"
        r"\b(?:(?:total|maximum)(?:\s+score)?\s*(?:is\s*|of\s*|:\s*)?|"
        r"(?:this|the|whole|entire)\s+(?:question|problem|subquestion|part)\s+(?:is\s+worth|carries)\s+)"
        r"(?P<en>\d+(?:\.\d+)?)\s*(?:points?|marks?|credits?)\b", re.I)

    def remove_total(match):
        prefix = stem[:match.start()]
        standalone = (re.match(r"(?:本题|该题|此题|整题|全题|本小问)", match[0])
                      or re.search(r"(?:^|[。.;；\n[(])\s*$", prefix))
        if (is_maximum(match["cn"] or match["en"])
                and standalone and not step_scope(prefix)
                and not re.match(r"\s+(?:for|per|each|if|when|only|provided|unless)\b", stem[match.end():], re.I)):
            return ""
        return match[0]

    stem = explicit_total.sub(remove_total, stem)
    # A question number before a leading total is still question metadata.
    # Embedded awards, step-scoped totals and ambiguous amounts remain policy.
    totals = list(re.finditer(
        r"[\[(]\s*(?:(?:满分|总分|total|maximum)\s*[:：]?\s*)?"
        r"(\d+(?:\.\d+)?)\s*(?:分|points?|marks?|credits?)\s*[\])]", stem, re.I))
    if len(totals) == 1:
        total = totals[0]
        prefix = stem[:total.start()]
        numbered_prefix = re.fullmatch(
            r"\s*(?:第\s*[\d一二三四五六七八九十]+\s*题|"
            r"(?:Question\s*|Q)\d+(?:\.\d+)*[.:：]?|\d+(?:\.\d+)*[.、):：])?\s*", prefix, re.I)
        if (is_maximum(total[1]) and not step_scope(prefix)
                and (numbered_prefix or not stem[total.end():].strip(" .。\n\t"))):
            stem = prefix + stem[total.end():]
    return bool(re.search(
        r"评分|配分|[给得扣]分|(?:\d|[一二三四五六七八九十])\s*分(?![钟子母])|"
        r"\b(?:rubric|scoring|no partial credit|\d+\s*(?:points?|marks?|credits?))\b",
        stem, re.I,
    ))


GENERATED_STEP_GRANULARITY_INSTRUCTION = """
For EACH subquestion separately, AI-generated steps must satisfy at least ONE condition:
at most 8 steps OR every step has total_pts >= 1. This is an OR, not two simultaneous requirements;
never pool steps across the whole question. If a subquestion has more than 8 steps and any is
below 1 point, merge related work into fewer steps without losing substantive obligations or
changing its budget or any sibling subquestion. Explicit teacher scoring allocations or wording
are exempt and must be preserved. Do not inflate points merely to meet this default.
The audit must respect this bound rather than demand finer subdivisions that violate it.
"""


def validate_generated_step_granularity(rules):
    """Bound newly generated points per subquestion; never revalidate old grades."""
    if rules.teacher_rubric or has_explicit_scoring_policy(rules.stem, rules.total_pts):
        return
    for part in rules.parts:
        if (len(part.steps) <= 8 or all(step.total_pts >= 1 for step in part.steps)
                or has_explicit_scoring_policy(part.stem or "", part.total_pts)):
            continue
        raise ValueError(
            f"{part.label or part.id}: {len(part.steps)} generated steps include a step below 1 point. "
            "Each subquestion must have at most 8 steps OR every step must be worth at least 1 point. "
            "Merge related steps within this subquestion to reduce their count, preserving its total "
            "budget, substantive obligations and all other subquestions. Never inflate budgets or "
            "move credit across subquestions. Explicit teacher scoring rules take precedence."
        )


def part_deduction_limits(part, zh):
    lines = []
    if part.max_primary_loss:
        amount = part.max_primary_loss.pts
        lines.append(f"本小问累计最多扣 {amount:g} 分。" if zh else f"Total primary deductions for this part are capped at {amount:g} points.")
    if part.unanswered_loss:
        amount = part.unanswered_loss.pts
        lines.append(f"本小问整问漏答扣 {amount:g} 分。" if zh else f"Deduct {amount:g} points for an unanswered part.")
    return lines


def render_parts(rubric, language="zh", *, full_policy=False):
    zh = language == "zh"
    unit = "分" if zh else " points"
    lines = []
    if full_policy:
        floor = rubric.nonblank_floor.resolve(rubric.total_pts)
        blank_score = sum(part.unanswered_credit() for part in rubric.parts)
        lines.append(f"本题满分 {rubric.total_pts:g} 分。整题未作答得 {blank_score:g} 分。整题有书写时，保底分最低 {float(floor):g} 分。"
                     if zh else f"Maximum {rubric.total_pts:g} points. Blank: {blank_score:g}. Nonblank minimum: {float(floor):g} points.")
        lines.append(f"标答解法评分标准（配分单位 {rubric.base_unit_pts:g} 分）" if zh
                     else f"Reference method (allocation unit {rubric.base_unit_pts:g} points)")
    for part in rubric.parts:
        if full_policy:
            heading = f"{part.label or ''} 满分 {part.total_pts:g} 分".strip() if zh else f"{part.label or ''} Maximum {part.total_pts:g} points".strip()
        else:
            heading = " ".join(value for value in (part.label, part.stem) if value)
        if heading:
            lines.append(heading)
        prefix = f"{part.label} " if part.label else ""
        for step in part.steps:
            entry = f"- {prefix}[{step.total_pts:g}{unit}] {step.criterion}"
            if step.test_suite:
                entry += "（本项得分 = 本项满分 × 通过数 ÷ 有效测试数；整组测试计一项）" if zh else " (award = available points × passed / valid tests; the entire suite is one item)"
            if step.required_conditions:
                entry += "（" + "；".join(step.required_conditions) + "）" if zh else " (" + "; ".join(step.required_conditions) + ")"
            if full_policy and not step.test_suite:
                points = step.follow_through_award(ai_default=rubric.rubric_origin == "ai")
                entry += f"（沿用错值且本步正确时折算 {float(points):g} 分）" if zh else f" (follow-through: {float(points):g} points)"
            lines.append(entry)
        if part.deductions:
            if not full_policy:
                lines.append(f"{prefix}{'满分' if zh else 'Maximum '}{part.total_pts:g}{unit}")
            for rule in part.deductions:
                cap = ""
                if rule.max_deduction is not None:
                    cap = f"，累计最多扣{rule.max_deduction:g}分" if zh else f", maximum deduction {rule.max_deduction:g} points"
                if full_policy and rule.limit is not None:
                    cap += f"，最多 {rule.limit} 次" if zh else f", at most {rule.limit} events"
                if full_policy:
                    counting = {"target_item": ("按作答目标", "per target"), "wrong_step": ("按错误步骤", "per wrong step"),
                                "independent_error": ("按独立错误", "per independent error")}
                    cap += ("，" if zh else ", ") + counting[rule.count_by][0 if zh else 1]
                if rule.exclusive_group:
                    cap += "，同一目标只取一档" if zh else ", choose one loss for this goal"
                lines.append(
                    f"- {rule.criterion} ({'扣' if zh else 'deduct '}{rule.deduct_pts:g}{unit}{cap})"
                )
        lines.extend(part_deduction_limits(part, zh))
    return "\n".join(lines)


def alternative_text(part, zh=True):
    policy = part.alternative
    if policy.use_primary:
        return "其他合法解法沿用本问主评分标准。" if zh else "Other valid methods use this part’s primary rubric."

    def number(value):
        # Editable/binding text must preserve the stored float exactly. The
        # concise read-only projection can round; this representation cannot.
        return format(Decimal(str(value)).normalize(), "f")

    def amount(value):
        if value.points is not None:
            return f"{number(value.points)}分" if zh else f"{number(value.points)} points"
        return (
            f"本问满分的 {value.fraction}"
            if zh
            else f"{value.fraction} of the part maximum"
        )

    if policy.inferred_method_cap:
        ceiling = float(policy.maximum.resolve(part.total_pts))
        # The explicit number makes the editable cap understandable even for a shared floor.
        maximum_text = f"{number(ceiling)}分" if zh else f"{number(ceiling)} points"
    else:
        maximum_text = amount(policy.maximum)
    if zh:
        loss = (
            f"每个独立错误扣{number(policy.deduct_per_error)}分。"
            if policy.deduct_per_error
            else ("本问另解按固定分数结算。" if not policy.needs_rate(part.total_pts) else "每个独立错误的扣分额待补全。")
        )
        if policy.max_deduction is not None:
            loss += f"累计最多扣{number(policy.max_deduction)}分。"
        return f"其他解法最高得{maximum_text}，最低{amount(policy.minimum)}。{loss}"
    loss = (
        f"Deduct {number(policy.deduct_per_error)} points per independent error."
        if policy.deduct_per_error
        else ("Fixed score for this alternative." if not policy.needs_rate(part.total_pts) else "Per-error deduction pending.")
    )
    if policy.max_deduction is not None:
        loss += f" Maximum deduction {number(policy.max_deduction)} points."
    return f"Alternative methods: maximum {maximum_text}, minimum {amount(policy.minimum)}. {loss}"


def supplied_notation(stem):
    """Return an explicit notation convention; an assertion to prove is not a given."""
    stops = ".!?。！？"
    for match in re.finditer(
        r"\b(?:may|can) be (?:replaced|denoted|written) by\b|"
        r"\b(?:denote|represent) the same (?:[a-z]+ ){0,2}(?:input|variable|quantity|object)\b|"
        r"\bunder the (?:given )?(?:identification|correspondence|substitution)\b|"
        r"(?:可(?:以)?用.{1,50}?(?:代替|表示)|在(?:给定|上述)(?:对应|代换)下|分别记作)",
        stem,
        re.I,
    ):
        left = max(stem.rfind(c, 0, match.start()) for c in stops) + 1
        end = min(len(stem), match.end() + 400)
        right = next((i + 1 for i in range(match.end(), end) if stem[i] in stops), end)
        clause = stem[max(left, match.start() - 400) : right].strip()
        # A parenthetical 'where ...' may follow the main proof obligation.
        context = re.split(
            r"\bwhere\b|其中|这里", stem[left : match.end()], flags=re.I
        )[-1]
        if re.search(
            r"\b(?:prove|show|verify|whether|if|only if|not|cannot)\b|"
            r"证明|说明是否|是否|不得|不可以",
            context,
            re.I,
        ) or clause.endswith(("?", "？")):
            continue
        return clause
    return None


PART_INSTRUCTION = """
For a written math, proof or concept rubric, return part_rubric using the question schema.
Derive the required response from the exact stem and teacher rules. For true/false, selection,
fill-in or final-value tasks, a correct response earns its budget unless written reasoning was
explicitly requested. For decision-only true/false questions include expected_truth_by_part in the enclosing
rubric_definition: a JSON boolean for each part ID, checked against the original proposition.
A detailed reference solution does not add a student obligation. For a
sorting question assess the requested ordering and equivalent growth classes. Give separately
checkable outcomes separate steps when partial progress is scorable.
Always include parts (one unnumbered part with null label/stem for an unsplit question).
Preserve the original question and all explicit teacher policies. For each known part give
total_pts and exactly one of steps (budgets sum to total_pts) or deductions (positive amounts
per supported error; they do not sum to total_pts), unless the teacher explicitly combines funded
steps with named deductions. For a mixed part include both lists and quote each additional penalty.
When the teacher provides no primary scoring mode, use funded steps, including for proof questions.
Use the reference answer to identify concrete mathematical achievements, not generic completion
tiers or a fixed allocation. Check its reasoning against the stem; a reference can be wrong.
When both reference_answer and criterion are requested, return the worked reference answer first,
then the concrete steps based on that argument in the SAME response. If only criterion is requested,
use the existing reference; when none exists establish a valid argument from the stem before
allocating points. Do not require a reference answer to exist merely to save a teacher's rubric.
Write concise teacher-facing criteria in the requested language. Put point amounts only in the
numeric fields, not repeatedly in criterion. Do not copy the entire question into every item.
Split meaningful partial progress within a long proof step into separately funded, assessable items;
each item is earned or missed under the existing ledger, not an invitation to invent a partial score.
For AI-authored proof steps, check whether a student could establish one substantive result but
lose its entire award because a different substantive result is missing. Separate those results
before freezing the rubric. Locate each missing obligation in its own scoring item; do not make
the same omission independently forfeit several bundled awards. Shared hypotheses and previously
established results can remain context, and an independent later gap still needs its own judgment.
Do not split routine algebra or restatements into additional funded achievements. Preserve explicit
teacher allocations and conditions; this check does not authorize rewriting a teacher's policy.
Complete an incomplete teacher rubric in its existing
mode; do not turn missing details into permission to mix points and deductions.
For explicit conditions that withhold a step's award, include the exact source clauses in that
step's required_conditions. Record ambiguous targets in teacher_gaps. Reference solutions can contain detailed
unscored steps for either kind. Distinguish method-independent requested conclusions from a required technique. Scope each primary goal to the strategies covered by the supplied rubric. In a generated proof rubric, each
criterion names the mathematical obligation and acceptable evidence. Put sample computations,
chosen notation and examples in the reference answer. Equivalent notation within the same strategy
must satisfy the same scoring goals. A substantively different strategy follows the frozen method scope for that part.
For a universally quantified claim, retain the original domain in the scored obligation. Do not append
a new sufficient shortcut to the criterion. A proof on a proper subset is a case result; the remaining
cases must be established for full credit. Preserve explicit source cases and teacher policies.
If a proof can make meaningful
partial progress, budget distinct, separately assessable obligations before seeing student work.
A change of names supplied by the question, rewriting a definition, or restating an already proved
equivalence cannot consume an independent budget. Separate a genuinely new implication, condition
or construction; the goal must admit a meaningful difference in demonstrated understanding.
Do not give multiple budgets to repeats of the same inference. State which hypotheses/cases are
substantive. A valid direct implication or equivalence chain may meet more than one independent goal.
For an AI-authored proof step, describe the result a student must establish and the evidence
that suffices. A cited witness, equation or definition can entail a conclusion by immediate
substitution on its whole domain. Do not make separately writing that substitution or restating
its conclusion a condition for any credit unless the source specifically requests it.
Withhold the award for an unsupported assertion, an invalid inference or an uncovered case.
Every explicit ordinary award must map to its own source condition, correct part and exact value.
Quote the corresponding teacher allocation (condition and amount) on that precise scoring item.
Extract explicit source rules with exact source_quote evidence. When an alternative is described in
teacher prose, use alternative.field_sources for each expressly stated field with its exact supporting
quote (maximum, minimum, deduct_per_error or max_deduction). Never attribute an AI default to the teacher. Only fill missing ordinary
rules using AI; report which teacher fields were unclear or missing in teacher_gaps.
Use a single unnumbered part only if question_structure.subparts is empty; otherwise copy each source label exactly.
Preserve a teacher-specified cumulative cap on independent primary errors in each applicable part's
max_primary_loss, and an explicit loss for an entirely omitted part in unanswered_loss. Both fields
require pts. Cite the applicable teacher passage or its line address when localized. A document-wide deduction policy is independently verified against the entire teacher text. Do not turn a cap into a
separate error or a question floor. Apply a shared policy only to the category and conditions
of this question as defined in the teacher material. Preserve exemptions, tier boundaries and
distinct root causes in the criteria. Use independent_error unless the source explicitly counts
separate answer targets; target_item requires part.answer_refs identifying actual answer_segments.
Omit these fields if not specified by the teacher.
Set supplemented_primary=true when you supply a missing substantive primary scoring rule, amount or condition.
Merely structuring supplied rules or applying default follow-through or alternative policies does not count.
Do not report the absence of alternative-method rules or the use of AI as a defect.
Without a supplied teacher rubric, every part has an independent alternative policy.
For a separate variable alternative propose a positive alternative.deduct_per_error in absolute points.
Choose a rate appropriate to this part before seeing student work. Use the default maximum
and minimum unless constrained by the question or teacher. Do not invent a cumulative cap
or source quotation. Never encode the reference steps in the alternative.
Preserve teacher caps, floors, exemptions and counting scopes. For follow-through, use follow_through_pts for the
absolute award on a sound step using an earlier wrong result. Convert a stated fraction using
that step's own budget. The earned award replaces the full step award. Use only one representation.
max_deduction is the cumulative loss in points; deduct_pts or deduct_per_error is the loss per event.
A count limit is a number of events, not a point amount.
For alternative.maximum/minimum, ratios of the maximum (一半, 最多给1/3, 50%)
use fraction strings, e.g. {"fraction":"1/3"}; absolute amounts (0.5分, 半分)
use {"points":0.5}. For nonblank_floor instead use {"pts":0.5} for points or
{"fraction":0.5} for a proportion of the question maximum. Never turn a proportion into a point.
"""


PART_INSTRUCTION += GENERATED_STEP_GRANULARITY_INSTRUCTION


TEACHER_METHOD_SCOPE = """
Decide each part from the complete teacher policy, question and reference. Preserve explicit method
requirements, limits, equal-credit exceptions and separate teacher rules. For a teacher rubric
governing all valid methods, use alternative={"use_primary":true,"deduct_per_error":null}.
When the teacher gives only reference-solution steps, prepare a separate fallback now for strategies
that cannot be assessed against those steps. Keep the teacher's steps. Supply the fallback maximum,
minimum and positive deduct_per_error in points for teacher review before any grading. These defaults
are AI proposals, never teacher quotes. Do not set use_primary=true merely because some equivalent
solutions could earn the same step awards. A specifically allowed variation keeps its stated credit.
"""

TEACHER_RULE_INSTRUCTION = TEACHER_METHOD_SCOPE + """
Interpret the supplied teacher rules before choosing the ledger. If they specify only error
deductions, use deductions only: detailed reference calculations do not authorize additional
funded steps. Include both steps and deductions only when the teacher authorizes both modes.
Write criterion as a concise instruction teachers can review. Paraphrase freely while preserving
the target, scope, exceptions and mathematical meaning. Score fields carry the amounts.
When dividing a teacher award among finer steps, keep the same source_quote on those steps.
Set supplemented_primary=true and explain the split in teacher_gaps unless the source determines
the individual amounts. An unchanged subtotal alone does not make the split teacher-specified.
Keep supporting evidence separate: put the smallest complete allocation (target and amount) in
source_quote, as an exact excerpt or an available rubric line address. Different allocations
need their own quotes, not one paragraph shared by all steps. When a shared deduction schedule
combines several passages, omit the local quotation and preserve its full conditions in criterion.
A nested subtotal funds its listed children; do not add the subtotal as another scored step. Follow-through belongs to its named
step and uses that step's budget. Do not turn an ordinary correctness requirement into
required_conditions: that field is only for exact teacher clauses explicitly withholding credit.
Do not add origin to steps. Unstated alternative-method fields use AI defaults without teacher
source attribution. For mutually exclusive loss tiers on one goal, use the same exclusive_group
and limit=1 for each tier only when at most one tier may be charged for that goal in the whole part.
Independent obligations must remain separately chargeable up to the applicable cap. For repeatable
independent errors omit exclusive_group and limit unless the teacher explicitly limits occurrences.
Propagation of one underlying error is counted once by error origin; it needs no part-wide exclusive group. Preserve the full condition
and its amount together in source_quote, including sentences preceding a parenthesized loss.
Check all these constraints before returning, including when repairing a reply.
"""


def question_floor_amounts(ordinary, maximum, *, unresolved=None):
    """Only question-level minima can award points to an unrelated nonblank response."""
    from backend.services.math_rubric_plan import _AMOUNT, _FLOOR_RULE, _amount_value, _source_clauses

    floors = set()
    for sentence in re.split(r"[。；;\n]", ordinary):
        previous = ""
        for clause in _source_clauses(sentence):
            match = _FLOOR_RULE.fullmatch(clause)
            if match and (match[1] or not previous or _AMOUNT.search(previous)
                          or re.fullmatch(r"(?:本题|整题)?(?:非空(?:作答|答案)?|只要有作答|有书写)", previous)):
                floors.add(_amount_value(match[2], match[3] or "分", maximum))
            elif not match and (
                re.search(r"非空|有作答|有书写|写了|non[- ]?(?:blank|empty)", clause, re.I)
                and re.search(r"最低|保底|至少|不少于|不低于|就给|minimum|floor|at least|no less than", clause, re.I)
            ):
                # Source-only decoding can bind exact values but cannot verify
                # an interpretation before the complete candidate exists.
                if unresolved is not None:
                    unresolved.append(sentence.strip())
            previous = clause
    return floors


def _mixed_source_has_unparsed_text(ordinary, rubric, anchors):
    """Only wholly covered numerical policies prove a deduction-only source.

    Extra prose is uncertainty, never permission to invent a second ledger.
    In particular, a deduction quotation can also contain an unquantified
    instruction to award steps; its full span is not proof of either mode.
    """
    from backend.services.math_rubric_plan import (
        _AMOUNT, _FLOOR_RULE, _LIMIT_RULE, _score_context_clause, _source_clauses,
    )
    from backend.services.question_structure import _allocation_marker_pattern

    def without_heading(clause):
        clause = unicodedata.normalize("NFKC", clause)
        clause = re.sub(r"^\s*[-•]\s*", "", clause)
        return re.sub(r"^(?:评分(?:标准|参考|说明)?|主标准|marking scheme|rubric)\s*[:：]\s*", "", clause, flags=re.I)

    quoted = {without_heading(clause) for part in rubric.parts for rule in part.deductions
              if (anchor := anchors.get((part.id, rule.id)))
              for clause in _source_clauses(anchor[1])}
    for clause in _source_clauses(ordinary):
        clause = without_heading(clause)
        if not clause:
            continue
        # These words select semantic review only; they never authorize a mode.
        mode_prose = re.search(r"按.*(?:步骤|过程)|分步|给分|配分|评分|"
                               r"\b(?:award|credit|score|scoring)\b", clause, re.I)
        if clause in quoted and not mode_prose:
            continue
        for part in rubric.parts:
            if part.label and (heading := re.match(_allocation_marker_pattern(part.label), clause, re.I)):
                clause = clause[heading.end():].strip(" :：")
                break
        if (not clause or _LIMIT_RULE.fullmatch(clause) or _FLOOR_RULE.fullmatch(clause)
                or _score_context_clause(clause, ordinary, rubric.total_pts)):
            continue
        money = list(_AMOUNT.finditer(clause))
        if (len(money) == 1 and money[0].end() == len(clause)
                and _LOSS_CAP.search(clause[:money[0].start()])):
            continue
        return True
    return False


def verify_teacher_numbers(teacher, rubric, maximum, *, anchors=None, allocation_policies=(), verified_policy_ids=(), follow_through_targets=None, verified_policy_checks=()):
    """Verify unambiguous teacher constraints within the part named by the source."""
    from backend.services.question_structure import _allocation_marker_pattern

    interpreted_methods = (any(p["type"] == "method_scope" for p in allocation_policies) or
                           any(c.get("policy_type") == "method_scope" for c in verified_policy_checks))
    ordinary = unicodedata.normalize("NFKC", primary_rule_text(teacher, rubric, interpreted_methods=interpreted_methods))
    from backend.services.teacher_point_allocations import (
        _words, TeacherPolicyUnresolved, teacher_penalty_counts, teacher_policy_issue, validate_teacher_point_items,
    )
    from backend.services.math_source_evidence import match_source_quote

    pending = list(allocation_policies)
    if interpreted_methods and not any(check["type"] == "method_scope" for check in pending):
        pending.append(_method_scope_check(teacher, rubric))
    approved_scopes = set()

    def issue(kind, quote, candidates):
        match = match_source_quote(teacher, quote)
        if match is None:
            from backend.services.math_rubric_plan import _source_clauses
            originals = {raw.strip() for raw in [*re.split(r"[。；;\n]", teacher), *_source_clauses(teacher)]
                         if unicodedata.normalize("NFKC", raw.strip()) == quote}
            if len(originals) == 1:
                match = match_source_quote(teacher, originals.pop())
        # The full teacher source is always valid evidence if punctuation
        # normalization prevents resolving a smaller complete source span.
        check = teacher_policy_issue(kind, match.text if match else teacher, candidates)
        pending.append(check)
        if kind == "follow_through":
            scoped_check = next((saved for saved in verified_policy_checks
                if saved.get("verdict") == "consistent" and saved["source_quote"] == check["source_quote"]
                and saved.get("follow_through_targets")
                and all(target in candidates for target in saved["follow_through_targets"])), None)
            if scoped_check:
                approved_scopes.add(check["policy_id"])
                if follow_through_targets is not None:
                    follow_through_targets.update((item["part_id"], item["step_id"])
                                                  for item in scoped_check["follow_through_targets"])
            elif check["policy_id"] in verified_policy_ids and follow_through_targets is not None:
                # Older audited snapshots did not record field-level scope. Preserve them conservatively.
                follow_through_targets.update((item["part_id"], item["step_id"]) for item in candidates)


    if anchors is None:
        anchors = validate_teacher_point_items(rubric, ordinary, allocation_policies=pending,
                                              verified_policy_ids=verified_policy_ids, shared_source=(teacher if
            any(c.get("policy_type") == "shared_primary_deductions" for c in verified_policy_checks) else ""))
    schedule = next((check for check in pending if check["type"] == "shared_primary_deductions"), None)
    for part in rubric.parts:
        for field in ("max_primary_loss", "unanswered_loss"):
            limit = getattr(part, field)
            if limit is not None:
                covered_by_document = schedule is not None and not limit.source_quote
                if not teacher or not (covered_by_document or match_source_quote(teacher, limit.source_quote)):
                    raise ValueError(f"{part.id}/{field}: cite the teacher's actual rule for this part.")
                if not schedule:
                    issue("part_deduction_amount", limit.source_quote, [
                        {"part": part.id, "label": canonical_label(part.label, rubric.label), "field": field,
                         "pts": limit.pts, "maximum": part.total_pts}])
    # Incomplete mode instructions may contain no numeric allocation to bind.
    # Detect a possible mismatch for semantic review, never infer authorization
    # from keywords (negations and per-part scope belong to the verifier).
    mentions_deductions = re.search(r"扣(?:分|除|罚)|按[^。；;\n]{0,24}(?:错误|错点)|\b(?:deduct(?:ion|ions|ing)?|penalt(?:y|ies))\b", ordinary, re.I)
    mentions_steps = re.search(r"步骤|分步|过程[^。；;\n]{0,12}(?:给分|评分)|\bstep(?:s|[- ]by[- ]step)?\b", ordinary, re.I)
    for part in rubric.parts:
        mode_mismatch = (
            part.steps and not part.deductions and mentions_deductions
            and not any((part.id, step.id) in anchors for step in part.steps)
        ) or (
            part.deductions and not part.steps and mentions_steps
            and not any((part.id, rule.id) in anchors for rule in part.deductions)
        )
        if mode_mismatch and not schedule:
            issue("scoring_mode", teacher, [{"part_id": part.id, "label": canonical_label(part.label, rubric.label) or None,
                "total_pts": float(part.total_pts),
                "steps": [{"id": step.id, "criterion": step.criterion, "total_pts": float(step.total_pts)} for step in part.steps],
                "deductions": [{"id": rule.id, "criterion": rule.criterion, "deduct_pts": float(rule.deduct_pts),
                                "limit": rule.limit, "max_deduction": rule.max_deduction} for rule in part.deductions]}])
    for part in rubric.parts:
        if part.steps and part.deductions:
            if any((part.id, rule.id) not in anchors for rule in part.deductions):
                raise ValueError(f"{part.id}: mixed parts need an explicit teacher allocation for each penalty.")
    if not schedule:
        teacher_penalty_counts(rubric.parts, ordinary, anchors)
    if not schedule and re.search(r"同一目标只取一档|choose one loss for this goal", ordinary, re.I):
        tiered = []
        for part in rubric.parts:
            for rule in part.deductions:
                condition, quote = anchors.get((part.id, rule.id), (rule.criterion, rule.source_quote))
                if not schedule and re.search(r"同一目标只取一档|choose one loss for this goal", quote, re.I):
                    if not rule.exclusive_group or rule.limit != 1:
                        raise ValueError(f"{part.id}/{rule.id}: preserve the exclusive goal tier with exclusive_group and limit=1.")
                tiered.append({"part_id": part.id, "id": rule.id, "criterion": condition,
                               "deduct_pts": float(rule.deduct_pts), "exclusive_group": rule.exclusive_group,
                               "limit": rule.limit, "count_by": rule.count_by})
        issue("exclusive_deductions", teacher, tiered)
    unresolved_floors = []
    floors = question_floor_amounts(ordinary, maximum, unresolved=unresolved_floors)
    if (floors or not unresolved_floors) and (floors or {Decimal(0)}) != {rubric.nonblank_floor.resolve(maximum)}:
        raise ValueError("Preserve the explicit question floor; only a nonblank question minimum applies here.")
    for quote in unresolved_floors:
        issue("nonblank_floor", quote, [{"target": "question", "total_pts": float(maximum),
                                        "nonblank_floor_pts": float(rubric.nonblank_floor.resolve(maximum))}])
    if schedule:
        # The independent verifier checks the actual schedule as a whole.
        # Numbers in definitions, exempt examples and other question types
        # cannot also be interpreted as unconditional rates on this part.
        if missing := [item for item in pending if item["policy_id"] not in verified_policy_ids]:
            raise TeacherPolicyUnresolved(missing)
        return {}
    capped_rules = {}
    stated_rates = set()
    for m in re.finditer(
        r"(?:扣(?:除)?|(?:maximum|total|cumulative) deduction(?: of)?|deduct)\s*(\d+(?:\.\d+)?|\.\d+)\s*(?:分|points?)", ordinary, re.I
    ):
        clause = re.split(r"[。；;\n]", ordinary[: m.end()])[-1]
        eligible = [
            p
            for p in rubric.parts
            if p.label and re.search(_allocation_marker_pattern(p.label), clause, re.I)
        ] or list(rubric.parts)
        if _LOSS_CAP.search(ordinary[:m.start(1)].casefold()):
            cap = Decimal(m[1])
            candidates = [(p, d) for p in eligible for d in p.deductions]
            if len(candidates) != 1:
                candidates = [(p, d) for p, d in candidates if d.source_quote and m.group() in d.source_quote
                              and d.source_quote in clause]
            if len(candidates) != 1:
                raise ValueError(f"Identify the deduction rule subject to the cumulative {cap}-point cap.")
            part, rule = candidates[0]
            previous = capped_rules.setdefault(part.id, {}).get(rule.id, rule.max_deduction)
            if ((previous is not None and Decimal(str(previous)) != cap)
                    or (rule.limit is not None and Decimal(str(rule.deduct_pts)) * rule.limit < cap)):
                raise ValueError(f"Preserve the cumulative deduction cap of {cap} points for {rule.id}.")
            capped_rules[part.id][rule.id] = float(cap)
            continue
        matching = {(p.id, d.id) for p in eligible for d in p.deductions
                    if Decimal(str(d.deduct_pts)) == Decimal(m[1])}
        stated_rates.update(matching)
        if not matching:
            raise ValueError(f"Teacher deduction {m[1]} must be preserved in its part.")

    for part in rubric.parts:
        for rule in part.deductions:
            if ((part.id, rule.id) in stated_rates and rule.max_deduction is not None
                    and rule.id not in capped_rules.get(part.id, {})):
                raise ValueError(f"{part.id}/{rule.id}: the teacher specified a rate without a cumulative deduction cap.")

    for part in rubric.parts:
        if not (part.steps and part.deductions) or any((part.id, step.id) in anchors for step in part.steps):
            continue
        if not _mixed_source_has_unparsed_text(ordinary, rubric, anchors):
            raise ValueError(f"{part.id}: mixed scoring requires teacher-funded steps as well as explicit "
                             "deductions. Keep a deduction-only teacher rule as deductions, without invented step budgets.")
        # This approval owns the funded targets/budgets and additional penalties.
        # Follow-through is checked independently below: its teacher-owned fields
        # stay fixed, while server-owned defaults may be materialized after audit.
        # Including an unspecified default here made a valid final ledger reject
        # its own approval on reload whenever the upload slider changed that value.
        mixed_target = {
            "part_id": part.id, "label": canonical_label(part.label, rubric.label) or None,
            "total_pts": float(part.total_pts),
            "steps": [{"id": step.id, "criterion": anchors.get((part.id, step.id), (step.criterion, ""))[0],
                       "total_pts": float(step.total_pts),
                       "answer_refs": list(step.answer_refs)} for step in part.steps],
            "deductions": [{"id": rule.id, "criterion": anchors[(part.id, rule.id)][0],
                            "deduct_pts": float(rule.deduct_pts), "limit": rule.limit, "count_by": rule.count_by,
                            "max_deduction": capped_rules.get(part.id, {}).get(rule.id, rule.max_deduction),
                            "exclusive_group": rule.exclusive_group} for rule in part.deductions],
            "answer_refs": list(part.answer_refs),
        }
        issue("mixed_scoring", teacher, [mixed_target])
        # Reuse old approvals only when their complete old identity still matches.
        legacy_target = {**mixed_target, "steps": [
            {**target, "follow_through_pts": float(step.follow_through_award())}
            for target, step in zip(mixed_target["steps"], part.steps)]}
        if teacher_policy_issue("mixed_scoring", teacher, [legacy_target])["policy_id"] in verified_policy_ids:
            approved_scopes.add(pending[-1]["policy_id"])

    from backend.services.math_rubric_plan import _source_clauses

    def follow_through_candidates(parts):
        return [{"part_id": part.id, "step_id": step.id,
                 "criterion": anchors.get((part.id, step.id), (step.criterion, ""))[0],
                 "total_pts": float(step.total_pts),
                 "follow_through_pts": float(step.follow_through_award())}
                for part in parts for step in part.steps]

    scoped = rubric.parts
    for sentence in re.split(r"[。；;\n]", ordinary):
        preceding_condition = ""
        preceding_index = None
        unparsed = {}
        for index, clause in enumerate(_source_clauses(sentence)):
            heading = next(((p, found) for p in rubric.parts if p.label
                            and (found := re.match(_allocation_marker_pattern(p.label), clause, re.I))), None)
            if heading:
                scoped = (heading[0],)
                preceding_condition = ""
                clause = clause[heading[1].end():].strip(" :：")
            # Recognizing an error-carrying policy must not depend on whether
            # its award verb/amount is supported by the numeric parser. Keep
            # unparsed source clauses for the existing bounded semantic audit.
            # Plain "later steps" or "reuse the definition" are not such cues.
            marker = re.search(r"沿用|沿错|后续|后传|follow.through|propagat|error.carried.forward", clause, re.I)
            explicit = re.search(r"沿错|follow.through|error.carried.forward", clause, re.I)
            carried_error = marker and re.search(r"错|误|error|incorrect|wrong", sentence, re.I)
            if (explicit or carried_error) and any(part.steps for part in scoped):
                unparsed[index] = scoped
            award = re.search(r"保留|折算为|retains?|keeps?", clause, re.I)
            if not marker and not (preceding_condition and award):
                preceding_condition = ""
                continue
            if not award:
                preceding_condition = clause
                preceding_index = index
                continue
            quote = sentence.strip() if preceding_condition else clause
            target = clause[:marker.start() if marker else award.start()]
            match = re.search(r"(?:保留|折算为|retains?|keeps?)\s*(" + _AMOUNT.pattern + ")", clause, re.I)
            candidates = follow_through_candidates(scoped)
            unparsed.pop(index, None)
            # A preceding clause with its own award is a separate obligation,
            # not just the condition for this clause's numeric retention rule.
            if (preceding_condition and not marker and not _AMOUNT.search(preceding_condition)
                    and not re.search(r"分|credit|points?|marks?", preceding_condition, re.I)):
                unparsed.pop(preceding_index, None)
            preceding_condition = ""
            if not match:
                issue("follow_through", quote, candidates)
                continue
            amount = parse_amount(match[1])
            all_later = re.search(r"(?:后续|后面|后传)(?:的)?(?:各|每|所有|全部)?(?:个)?(?:步骤|各步|每步)|"
                                  r"(?:all|each|every) (?:later|subsequent|downstream) step", quote, re.I)
            applicable = [step for part in scoped for step in part.steps]
            if all_later:
                if re.search(r"每个?小问|各小问|each part", quote, re.I):
                    applicable = [step for part in scoped for step in part.steps[1:]]
                else:
                    applicable = applicable[1:]
            else:
                named = [step for part in scoped for step in part.steps
                         if _words(anchors.get((part.id, step.id), (step.criterion, ""))[0]) in _words(target)]
                # A source-bound name can differ from the model's paraphrase.
                # Otherwise this is a semantic binding, never an arbitrary
                # choice of whichever step happened to use the same fraction.
                applicable = named if len(named) == 1 else applicable if len(applicable) == 1 else []
                if not applicable:
                    issue("follow_through", quote, candidates)
                    continue

            def matches(step):
                return ((step.follow_through_keep is not None or step.follow_through_pts is not None)
                        and step.follow_through_award() == amount.resolve(step.total_pts))

            if not applicable or not all(matches(step) for step in applicable):
                raise ValueError(f"Preserve the teacher's follow-through credit {match[1]} in its designated step.")
            if follow_through_targets is not None:
                follow_through_targets.update((part.id, step.id) for part in scoped for step in part.steps
                                              if any(step is target for target in applicable))
        if unparsed:
            parts = {part.id: part for scope in unparsed.values() for part in scope}
            issue("follow_through", sentence.strip(), follow_through_candidates(parts.values()))
    unknown = [item for item in pending if item["policy_id"] not in verified_policy_ids and item["policy_id"] not in approved_scopes]
    if unknown:
        raise TeacherPolicyUnresolved(unknown)
    return capped_rules
