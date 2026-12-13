"""Bind explicit teacher allocations to their scored conditions, never just to a sum."""
from __future__ import annotations

import re
import unicodedata
import hashlib
import json
from decimal import Decimal
from typing import Annotated, Literal
from typing_extensions import TypedDict, NotRequired

from pydantic import ConfigDict, Field

from backend.services.math_source_evidence import match_source_quote
from backend.services.question_structure import _allocation_marker_pattern


class FollowThroughTarget(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid")
    part_id: str
    step_id: str
    criterion: str
    total_pts: float
    follow_through_pts: float


class TeacherPolicyCheck(TypedDict):
    """Persist the complete server-verified evidence at both cache boundaries."""

    __pydantic_config__ = ConfigDict(extra="forbid")
    policy_id: Annotated[str, Field(pattern=r"^teacher_policy_v1:[0-9a-f]{64}$")]
    source_quote: Annotated[str, Field(min_length=1, max_length=100000)]
    verdict: Literal["consistent", "inconsistent", "uncertain"]
    reason: Annotated[str, Field(min_length=1, max_length=4000)]
    policy_type: NotRequired[Literal["shared_primary_deductions", "method_scope"]]
    follow_through_targets: NotRequired[list[FollowThroughTarget]]


class TeacherPolicyUnresolved(ValueError):
    """A source policy needs semantic verification, not another numeric guess."""

    def __init__(self, issues):
        self.issues = list(issues)
        super().__init__("Unresolved teacher policies: " + ", ".join(issue["type"] for issue in self.issues))


def teacher_policy_issue(kind, source_quote, candidates):
    """Bind approval to the complete source and exact proposed scope/values."""
    issue = {"type": kind, "source_quote": source_quote, "candidates": candidates}
    encoded = json.dumps(issue, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {"policy_id": "teacher_policy_v1:" + hashlib.sha256(encoded.encode()).hexdigest(), **issue}


def _words(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def _expand_subtotals(text, labels):
    """Verify a parenthesized budget tree, then bind its funded leaves once."""
    from backend.services.math_rubric_plan import _AMOUNT, _amount_value, _source_clauses

    def expand(match):
        subtotal = _AMOUNT.fullmatch(match["total"])
        children = _source_clauses(match["children"])
        amounts = [list(_AMOUNT.finditer(child)) for child in children]
        # Parentheses also contain ordinary mathematical/format instructions.
        # Only a list of funded children is a budget decomposition; never erase
        # conditional caps or penalties as if they were separately funded leaves.
        if not match["intro"] and (not any(amounts) or any(
            re.search(r"扣|最多|最低|保底|沿用|保留|若|如|否则|deduct|if\b|unless|minimum|maximum", child, re.I)
            for child in children
        )):
            return match[0]
        if (not children or any(len(values) != 1 for values in amounts)
                or any(values[0][2] != subtotal[2] for values in amounts)):
            raise ValueError(f"Identify the substep allocations in «{match[0]}».")
        if sum(_amount_value(*values[0].groups(), 100) for values in amounts) != _amount_value(*subtotal.groups(), 100):
            raise ValueError(f"The substeps in «{match[0]}» must add up to their stated subtotal.")
        name = match["parent"].strip()
        heading = next((m[0] for _, marker in labels if (m := marker.match(name))), "")
        return heading + match["children"]

    return re.sub(r"(?P<parent>[^()（）,，、；;。\n]{1,160}?)(?P<total>" + _AMOUNT.pattern +
                  r")\s*[(（]\s*(?P<intro>其中\s*[:：]?\s*)?(?P<children>[^()（）]+)[)）]", expand, text)


def teacher_penalty_counts(parts, ordinary, anchors):
    """Bind count limits to a teacher penalty, independently of money caps.

    A numeric limit is executable only when its source and penalty are unique.
    Adjacent count clauses inherit the immediately preceding penalty, never a
    distant rule or a rule in another part.
    """
    from backend.services.math_rubric_plan import (
        _AMOUNT, _DEDUCTION, _LIMIT_RULE, _REPEATED, _amount_value, _occurrences, _source_clauses,
    )

    labels = [(p, re.compile(_allocation_marker_pattern(p.label), re.I)) for p in parts if p.label]
    scope = parts
    previous = []
    repeated = set()
    limits = {}
    for clause in _source_clauses(ordinary):
        heading = next(((p, m) for p, pattern in labels if (m := pattern.match(clause))), None)
        if heading:
            scope = (heading[0],)
            previous = []
            clause = clause[heading[1].end():].strip(" :：")
        count = _LIMIT_RULE.search(clause)
        amounts = list(_AMOUNT.finditer(clause))
        candidates = [(p, d) for p in scope for d in p.deductions]
        current = []
        if _DEDUCTION.search(clause) and len(amounts) == 1:
            value = _amount_value(*amounts[0].groups(), scope[0].total_pts)
            candidates = [(p, d) for p, d in candidates if Decimal(str(d.deduct_pts)) == value]
            named = [(p, d) for p, d in candidates if (p.id, d.id) in anchors
                     and match_source_quote(clause, anchors[(p.id, d.id)][1])]
            quoted = [(p, d) for p, d in candidates if d.source_quote
                      and match_source_quote(clause, d.source_quote)]
            current = named or quoted or candidates
            if _REPEATED.search(clause):
                repeated.update((p.id, d.id) for p, d in current)
        if count:
            targets = current or previous
            if len(targets) != 1:
                raise ValueError(f"Identify the deduction rule subject to the count limit in «{clause}».")
            key = targets[0][0].id, targets[0][1].id
            number = _occurrences(count[0])
            if _REPEATED.search(clause[:count.start()]):
                # "Each target at most once" is an address-level uniqueness
                # rule, not a cap of one event across the entire part.
                rule = targets[0][1]
                if number != 1 or rule.count_by != "target_item" or rule.limit is not None:
                    raise ValueError(f"{key[0]}/{key[1]}: preserve the per-target count scope, not a global count limit.")
                previous = current
                continue
            if key in limits and limits[key] != number:
                raise ValueError(f"Conflicting count limits for {key[0]}/{key[1]}.")
            limits[key] = number
        previous = current
    for part in parts:
        for rule in part.deductions:
            key = part.id, rule.id
            if key in limits and rule.limit != limits[key]:
                raise ValueError(f"{part.id}/{rule.id}: preserve the teacher's count limit of {limits[key]}.")
            if key in repeated and key not in limits and rule.limit is not None:
                raise ValueError(f"{part.id}/{rule.id}: the teacher specified each error without a count limit.")


# An explicit ordered list determines both multiplicity and the individual answers.
# A bare "each", an implied count, or an aggregate budget does not provide those facts.
_ORDERED_VALUE = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)"
_ORDERED_POINTS = re.compile(
    rf"(?:^[ \t]*|(?<=[;；。])[ \t]*|(?<=\.)[ \t]+)"
    rf"(?P<rule>(?P<rate>[0-9]+(?:\.[0-9]+)?)\s+(?:points?|marks?)\s+for\s+each\s+"
    rf"(?P<target>correct\s+[A-Za-z]+(?:[ -][A-Za-z]+){{0,3}})\s*,\s*in\s+order\s*:\s*"
    rf"(?P<values>{_ORDERED_VALUE}(?:\s*,\s*{_ORDERED_VALUE})+)"
    r"(?:\.(?=\s|$)|(?=\s*(?:[;；。]|$))))", re.I,
)
_STEP_VALUE = re.compile(rf"(?<![\w.+-]){_ORDERED_VALUE}(?!\w|\.\d)")


def _bind_ordered_award(match, scope, anchors):
    source = match["rule"]
    values = [token.strip() for token in match["values"].split(",")]
    rate = Decimal(match["rate"])
    if (len(scope) != 1 or rate <= 0
            or re.search(r"\b(?:if|unless|only|except|when|without|with|and|or|not)\b", match["target"], re.I)):
        raise ValueError(f"Clarify the scope and distinct targets of «{source}».")
    part, = scope
    accepted_quotes = {source, source.removesuffix(".")}
    steps = [s for s in part.steps if s.source_quote.strip() in accepted_quotes]
    if len(steps) != len(values):
        raise ValueError(f"Supply one step quoting «{source}» for each of its {len(values)} listed targets.")
    targets = set(values)
    target = match["target"].split(maxsplit=1)[1]
    position = re.compile(r"\b" + re.escape(target) + r"\s*\(?(?:#\s*)?(\d+)\)?(?![\w.])"
                          r"|\b(\d+)(?:st|nd|rd|th)\s+" + re.escape(target) + r"\b"
                          r"|\b(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\s+"
                          + re.escape(target) + r"\b", re.I)
    ordinals = "first second third fourth fifth sixth seventh eighth ninth tenth".split()
    numeric_values = [Decimal(value) for value in values]
    for number, (step, value) in enumerate(zip(steps, values), 1):
        condition = f"{match['target']} ({number}) = {value}"
        # Positions distinguish independently paid answers with the same value.
        # Remove only the position from numeric evidence (e.g. "blank 1 = 0").
        places = list(position.finditer(step.criterion))
        if len(places) > 1 or (not places and numeric_values.count(Decimal(value)) > 1):
            raise ValueError(f"Identify position {number} of the teacher's ordered list.")
        criterion = step.criterion
        if places:
            place, = places
            index = int(place[1] or place[2]) if place[1] or place[2] else ordinals.index(place[3].lower()) + 1
            if index != number:
                raise ValueError(f"Preserve the teacher's ordered target at position {number}.")
            criterion = criterion[:place.start()] + criterion[place.end():]
        candidate_values = _STEP_VALUE.findall(criterion)
        identified = (target.casefold() in step.criterion.casefold()
                      and candidate_values and candidate_values[-1] == value
                      and set(candidate_values) & targets == {value})
        if (Decimal(str(step.total_pts)) != rate or (part.id, step.id) in anchors
                or (step.criterion != condition and not identified)):
            raise ValueError(f"{part.id}/{step.id}: preserve listed target {number} ({value}) and its {rate} points.")
        anchors[part.id, step.id] = (condition, source)


def _without_repeated_score_heading(text, rules):
    """Exclude only a repeated, matching question budget from step matching."""
    from backend.services.question_structure import shared_part_budget
    from backend.skills.question_score import printed_max_score, score_heading

    def compact(value):
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).casefold()

    line, newline, rest = text.partition("\n")
    if len(rules.parts) > 1 and (budget := shared_part_budget(line)):
        group, rate, maximum = budget
        if (compact(line) == compact(rules.stem.partition("\n")[0])
                and maximum == Decimal(str(rules.total_pts))
                and all(Decimal(str(p.total_pts)) == rate for p in rules.parts)):
            return line[:group.start()] + line[group.end():] + newline + rest

    heading = score_heading(line, rules.label)
    if not (heading and heading.start() and heading["bracket"]
            and unicodedata.normalize("NFKC", line[:heading.end()]) == heading.string[:heading.end()]
            and printed_max_score(line, rules.label) == rules.total_pts == printed_max_score(rules.stem, rules.label)):
        return text
    stem = score_heading(rules.stem, rules.label)
    # A numbered rule can also start with a bracketed amount. Require the
    # opening words of the actual question immediately following both scores.
    opening = re.match(r"\s*([^\W\d_]+)", heading.string[heading.end():])
    if opening and stem.string[stem.end():].lstrip().startswith(opening[1]):
        return text[heading.end():]
    return text


def _allocation_clauses(text, labels):
    """Keep the source span for each assignment, including shared-unit lists."""
    from backend.services.math_rubric_plan import _AMOUNT, _NUMBER, _scoring_numeric_text, _source_clauses

    # An amount closes a postfix award ("setup 3 points ... result 7 points").
    # For prefix awards ("3 points for setup and 7 points for result") the
    # boundary instead precedes the next amount. Never split inside a number.
    join = r"(?:以及|并且|然后|而且|而|并|及|与|和|且|另|\band\b|\bwhile\b|\bthen\b)"
    def sentences():
        for line in _expand_subtotals(text, labels).splitlines():
            # A postfix loss applies to the whole bullet, which may contain
            # several sentences. Splitting at its last period would replace
            # the actual condition with just "(deduct".
            if (re.search(r"[(（]\s*(?:deduct|扣(?:除)?)\s*" + _NUMBER +
                          r"\s*(?:points?|marks?|分)[^()（）]*[)）]\s*[。.]*\s*$", line, re.I)
                    and len(list(_AMOUNT.finditer(_scoring_numeric_text(line)))) == 1):
                yield line.strip().lstrip("-• ")
            else:
                # Keep the teacher's list intact before the ordinary comma splitter.
                start = 0
                for match in _ORDERED_POINTS.finditer(line):
                    yield from _source_clauses(line[start:match.start("rule")])
                    yield match["rule"]
                    start = match.end("rule")
                yield from _source_clauses(line[start:])

    for sentence in sentences():
        normalized = unicodedata.normalize("NFKC", sentence)
        parallel = re.fullmatch(r"(.+?)分别(?:占|为|得|计|给)?\s*(.+)", normalized)
        if parallel:
            names = re.split(rf"\s*{join}\s*", parallel[1])
            values = re.split(rf"\s*{join}\s*", parallel[2])
            unit = re.search(r"(%|分|points?|marks?)$", values[-1], re.I)
            if len(names) > 1 and len(names) == len(values) and unit:
                resolved = [re.fullmatch(rf"({_NUMBER})\s*(%|分|points?|marks?)?", value, re.I)
                            for value in values]
                if all(resolved):
                    for name, value in zip(names, resolved):
                        yield sentence, name + " " + value[1] + (value[2] or unit[1])
                    continue
        amounts = list(_AMOUNT.finditer(_scoring_numeric_text(normalized)))
        if len(amounts) < 2:
            yield sentence, normalized
            continue
        start = 0
        for left, right in zip(amounts, amounts[1:]):
            bridge = normalized[left.end():right.start()]
            # An amount at the beginning or after "award" introduces the
            # condition that follows it (possibly followed by another award).
            if re.match(r"\s*(?:for\b|用于|给到)", bridge, re.I):
                boundary = re.search(rf"\s*{join}\s*(?:(?:award|give|deduct)\s*)?$", bridge, re.I)
                if boundary is None:
                    raise ValueError(f"Identify the separate funded conditions in «{sentence}».")
                stop = left.end() + boundary.start()
                following = left.end() + boundary.end()
            else:
                stop = left.end()
                connector = re.match(rf"\s*{join}\s*", bridge, re.I)
                if connector is None and (plus := re.match(r"\s*\+\s*", bridge)):
                    if any(marker.match(bridge[plus.end():]) for _, marker in labels):
                        connector = plus
                following = stop + (connector.end() if connector else 0)
            yield normalized[start:stop], normalized[start:stop]
            start = following
        yield normalized[start:], normalized[start:]


def _distributive_policy(rules, ordinary, quoted, rate):
    """A shared unit rate can represent individual awards. Audit their meaning once."""
    if (len(quoted) < 2 or len({p.id for p, _ in quoted}) != 1
            or any(Decimal(str(item.total_pts)) != rate for _, item in quoted)
            or len({_words(item.criterion) for _, item in quoted}) != len(quoted)):
        return None
    quotes = {item.source_quote.strip() for _, item in quoted}
    if len(quotes) != 1:
        return None
    span = match_source_quote(ordinary, quotes.pop())
    if not span or not re.search(r"\b(?:each|every|per|apiece|individually)\b|每|各|逐|分别", span.text, re.I):
        return None
    from backend.services.math_rubric_plan import _AMOUNT, _scoring_numeric_text

    if len(_AMOUNT.findall(_scoring_numeric_text(span.text))) != 1:
        return None
    # A free-standing "each" does not establish how many answers earn credit.
    # The reviewer must verify the enumerated or stated targets and every condition.
    evidence = span.text + "\n" + rules.stem
    if not re.search(r"\b(?:both|two|three|four|five|six|seven|eight|nine|ten)\b|"
                     r"(?<![.\d])[2-9]\d*(?![.\d])|[两二三四五六七八九十]\s*[个项种步处]|[、]", evidence, re.I):
        return None
    targets = [{"part_id": part.id, "step_id": item.id, "criterion": item.criterion,
                "total_pts": item.total_pts, "part_total_pts": part.total_pts}
               for part, item in quoted]
    return teacher_policy_issue("per_item_allocation", span.text, targets)


def validate_teacher_point_items(rules, ordinary, *, allocation_policies=None, shared_source="", verified_policy_ids=()):
    from backend.services.part_rubric import PER_PART_POINTS
    from backend.services.math_rubric_plan import (
        _AMOUNT, _DEDUCTION, _FLOOR_RULE, _amount_value, _score_context_clause, _scoring_numeric_text,
    )

    if not ordinary.strip():
        return {}
    from backend.domain.code_output import independent_output_steps, multiple_choice, selection_awards

    # Only a server-marked, single-output selection item can use alternative
    # outcomes in one funded step. Validate the complete teacher policy.
    if len(rules.parts) == 1 and len(rules.parts[0].steps) == 1:
        step, = rules.parts[0].steps
        if step.code_output and step.criterion.strip() == ordinary.strip() and multiple_choice(rules.stem):
            independent_output_steps(rules, 1, allow_output_marker=True)
            selection_awards(ordinary, rules.total_pts)
            return {}
    # A shared policy may define alternative severity tiers for several types
    # of exercise. Verify its applicable rules against the whole question;
    # a sentence fragment alone cannot bind a tier to one leaf of one part.
    source = shared_source or rules.teacher_rubric
    document_check = None
    if source and all(p.deductions and not p.steps for p in rules.parts):
        from backend.services.part_rubric import canonical_label
        schedule = [{
            "id": p.id, "label": canonical_label(p.label, rules.label), "total_pts": p.total_pts,
            "confirmed_unanswered_score": p.unanswered_credit(),
            "answer_refs": list(p.answer_refs),
            "deductions": [d.model_dump(mode="json", exclude_defaults=True) for d in p.deductions],
            **{k: amount.model_dump() for k in ("max_primary_loss", "unanswered_loss")
               if (amount := getattr(p, k)) is not None},
        } for p in rules.parts]
        document_check = teacher_policy_issue("shared_primary_deductions", source, schedule)
        if shared_source or document_check["policy_id"] in verified_policy_ids:
            if allocation_policies is None:
                raise TeacherPolicyUnresolved([document_check])
            allocation_policies.append(document_check)
            return {}
    parts = rules.parts
    scope = parts
    labels = [(p, re.compile(_allocation_marker_pattern(p.label), re.I)) for p in parts if p.label]
    anchors = {}
    ordered_parts = set()
    for source_clause, clause in _allocation_clauses(_without_repeated_score_heading(ordinary, rules), labels):
        if ordered := _ORDERED_POINTS.fullmatch(source_clause):
            # Conditional or exceptional awards cannot be verified from a bare list.
            following = ordinary.partition(source_clause)[2].lstrip(" .;。；\t\r\n")
            if re.match(r"(?:unless|except|only if|provided that)\b", following, re.I):
                raise ValueError(f"Clarify which listed targets are subject to the teacher condition in «{source_clause}».")
            _bind_ordered_award(ordered, scope, anchors)
            ordered_parts.add(scope[0].id)
            continue
        clause = re.sub(r"^(?:(?:参考解|标答解法|标答|主)?评分(?:标准|参考|说明)?|主标准|marking scheme|rubric)\s*:\s*",
                        "", clause, flags=re.I)
        # A part heading scopes its subsequent clauses. Internal mathematical
        # enumeration in a condition is not a new rubric heading.
        heading = next(((p, m) for p, pattern in labels if (m := pattern.match(clause))), None)
        if heading:
            part, marker = heading
            scope = (part,)
            clause = clause[marker.end():].strip(" ：:")
        if not clause or _FLOOR_RULE.fullmatch(clause):
            continue
        money = list(_AMOUNT.finditer(_scoring_numeric_text(clause)))
        if len(money) != 1:
            continue
        amount = money[0]
        # Remove the allocation operator only when it follows a named subject.
        # Keep the original clause for evidence, monetary roles and scope.
        prefix = clause[:amount.start()]
        if ((re.search(r"(?:从|由)\s*$", prefix) and re.match(r"\s*(?:开始|起(?:扣|算|评)?)", clause[amount.end():]))
                or re.search(r"\bstart(?:ing)?\s+(?:from|at)\s*$", prefix, re.I)):
            maximum = scope[0].total_pts if len(scope) == 1 else rules.total_pts
            if _amount_value(*amount.groups(), maximum) != Decimal(str(maximum)):
                raise ValueError("The starting score must match the applicable maximum; clarify this scoring limit.")
            continue
        operator = re.search(r"(?:占(?:本[问题]|整题)?(?:总分|满分)|最多|至多|最高|至少)(?:可?[给得]|为)?\s*$", prefix)
        subject = prefix[:operator.start()].strip() if operator else ""
        named_bound = bool(subject and not re.search(r"满分|总分|保底|累计|扣|后续|每错|非空|作答|本题|整题", subject))
        conditional_minimum = named_bound and "至少" in operator[0]
        budget_context = subject + clause[amount.start():] if named_bound else clause
        if PER_PART_POINTS.search(budget_context):
            continue  # Checked against each part budget by bind_parts.
        # These amounts play other roles and have their own typed checks.
        if re.search(r"满分|总分|起[评分]|最多|至多|上限|最低|保底|至少|折算|沿用|后传|保留|"
                     r"粒度|(?:配分|评分|计分|给分|分值)单位|每(?:个)?小问|每(?:道)?题|[各每]步|各小问|每空|满打|空白|未作答|"
                     r"maximum|minimum|floor|at most|at least|follow.through|each part|per part|"
                     r"allocation unit|partial credit|otherwise|部分分", budget_context, re.I):
            continue
        if re.search(r"\d\s*/\s*$", clause[:amount.start()]) or clause[amount.end():].startswith(("之","钟")):
            continue
        if _score_context_clause(clause, ordinary, scope[0].total_pts if len(scope) == 1 else rules.total_pts):
            continue
        deduction = bool(_DEDUCTION.search(clause))
        prefix = re.sub(r"\s*[(（]\s*(?:deduct|扣(?:除)?)\s*$", "",
                        subject if named_bound else prefix, flags=re.I).rstrip(" (（:：=，,")
        suffix = clause[amount.end():].strip(" ()（）[]【】:：=.")
        amount_first = not prefix or re.fullmatch(r"(?:award|give|earn|deduct|扣除?|给|得)", prefix, re.I)
        condition = re.sub(r"^for\s+", "", suffix, flags=re.I) if amount_first else prefix
        condition = re.sub(r"(?:给分为|(?:可|应)?(?:给|得|计|占|扣除?)|\b(?:earns?|worth|receives?))\s*$",
                           "", condition, flags=re.I).strip()
        key = _words(condition)
        if not amount_first and suffix:
            # Keep qualifiers in the frozen obligation. Their presence after the
            # amount does not release the preceding named step from its budget.
            condition = f"{condition}（{suffix}）"
        if not key or not re.search(r"[^\d\W_]", key):
            continue
        if re.fullmatch(r"(?:给分|计分|分步|按步骤|各|共|按|得分|分值|每(?:一|个)?(?:错误|错|题|项)|正确结果|正确|"
                        r"答对|答错|错误|否则|其余|其他|full credit|total)", condition, re.I):
            continue
        if amount[1] in {"0", "零", "zero"}:
            continue  # A zero-credit condition is not a separately funded item.
        items = [(p, it) for p in scope for it in (p.deductions if deduction else p.steps)]
        named = [(p,it) for p,it in items if key in _words(it.criterion)]
        quoted = []
        for p, item in items:
            quote = item.source_quote
            if quote and (match_source_quote(quote, source_clause) or
                          (match_source_quote(source_clause, quote) and match_source_quote(quote, condition))):
                quoted.append((p, item))
        budget = scope[0].total_pts if len(scope) == 1 else rules.total_pts
        if named_bound and re.search(r"整题|总分", operator[0]) and "本问" not in operator[0]:
            budget = rules.total_pts
        expected = _amount_value(*amount.groups(), budget)
        group = []
        if not deduction and len(scope) > 1 and amount[2] in {"%", "％"}:
            # Unscoped percentages fund the named group across the question.
            group = named or quoted
            if not group and expected == Decimal(str(rules.total_pts)) and all(p.steps for p in scope):
                group = items
            if not group:
                raise ValueError(f"Identify the steps funded by «{clause}».")
        elif (not deduction and len(quoted) > 1 and len({p.id for p, _ in quoted}) == 1
              and not (named and "分别" in source_clause)):
            # A teacher award can fund several substeps. Each must cite this
            # specific allocation, not an entire sentence containing other awards.
            if all(match_source_quote(source_clause, it.source_quote) for _, it in quoted):
                group = quoted
        if (not deduction and len(quoted) > 1 and expected > 0
                and (policy := _distributive_policy(rules, ordinary, quoted, expected))):
            if allocation_policies is None:
                raise TeacherPolicyUnresolved([policy])
            if policy not in allocation_policies:
                allocation_policies.append(policy)
            for part, item in quoted:
                identity = (part.id, item.id)
                if identity in anchors and anchors[identity][1] != policy["source_quote"]:
                    raise ValueError(f"Conflicting teacher allocations for {part.id}/{item.id}.")
                anchors[identity] = (item.criterion, policy["source_quote"])
            continue
        if group:
            actual = sum((Decimal(str(it.total_pts)) for _, it in group), Decimal(0))
            if actual != expected:
                raise ValueError(f"Steps funded by «{clause}» total {actual}; the teacher allocated {expected}.")
            for part, item in group:
                identity = (part.id, item.id)
                if identity in anchors:
                    raise ValueError(f"Duplicate teacher allocation for {part.id}/{item.id}: «{clause}».")
                description = item.criterion if key in _words(item.criterion) else f"{condition} · {item.criterion}"
                anchors[identity] = (description, source_clause.strip())
            continue
        matches = named or quoted or (items if len(items) == 1 else [])
        if len(matches) > 1 and quoted:
            matches = [(p,it) for p,it in matches if (p,it) in quoted]
        # A clause can describe a part-wide limit or a different condition.
        # A sole deduction with a different rate is no evidence of a match.
        if (document_check and deduction and not (named or quoted)
                and (len(matches) != 1 or Decimal(str(matches[0][1].deduct_pts)) != expected)):
            if allocation_policies is None:
                raise TeacherPolicyUnresolved([document_check])
            allocation_policies.append(document_check)
            return {}
        if len(matches) != 1:
            raise ValueError(f"Teacher allocation «{clause}» must identify exactly one {'deduction' if deduction else 'step'} in "
                             f"{[p.label or p.id for p in scope]}. Quote that condition on its scoring item.")
        p, item = matches[0]
        actual = Decimal(str(item.deduct_pts if deduction else item.total_pts))
        if actual < expected or (not conditional_minimum and actual != expected):
            raise ValueError(f"{p.id}/{item.id}: teacher allocation «{clause}» requires {expected} points, received {actual}.")
        if quoted and (p,item) not in quoted:
            raise ValueError(f"{p.id}/{item.id}: the source quote belongs to a different teacher condition: «{clause}».")
        identity = (p.id, item.id)
        if identity in anchors and _words(anchors[identity][0]) != key:
            raise ValueError(f"{p.id}/{item.id}: distinct teacher allocations require distinct scoring items: «{clause}».")
        anchors[identity] = (condition, source_clause.strip())
    for part in parts:
        if part.id in ordered_parts and any((part.id, s.id) not in anchors for s in part.steps):
            raise ValueError(f"{part.id}: the listed awards and other teacher allocations must account for the part budget.")
    return anchors


def teacher_award_splits(parts):
    """Find one teacher award funding several steps after source binding."""
    from backend.services.math_rubric_plan import _amount_value, _scoring_amounts

    for part in parts:
        by_quote = {}
        for step in part.steps:
            if quote := step.source_quote.strip():
                by_quote.setdefault(quote, []).append(Decimal(str(step.total_pts)))
        for quote, values in by_quote.items():
            if len(values) < 2:
                continue
            amounts = _scoring_amounts(quote)
            if len(amounts) != 1:
                continue
            # Per-item awards repeat the unit rate. An explicit equal split
            # also determines the individual amounts without AI input.
            try:
                award = _amount_value(*amounts[0], part.total_pts)
            except ValueError:
                continue
            if award != sum(values) or award <= 0:
                continue
            if len(set(values)) == 1 and re.search(
                r"(?:平分|均分|平均分配|均摊)\s*(?:\d|[一二三四五六七八九十两]+分|[该此]?分值|[，。；,;]|$)"
                r"|(?:步骤|给分|分值|得分|占分)各半|\b(?:marks?|points?|split|divided|shared|allocated)"
                r"\s+(?:equally|evenly)\b|\bequal shares?\b", quote, re.I
            ):
                continue
            yield part.label, award, values


def bind_step_conditions(parts, ordinary, anchors):
    """Resolve explicit no-credit clauses to funded steps, retaining ambiguous sources for review."""
    from backend.services.math_rubric_plan import _source_clauses

    requirements = {}
    unresolved = []
    labels = [(p, re.compile(_allocation_marker_pattern(p.label), re.I)) for p in parts if p.label]
    scope = parts
    previous = ""
    for clause in _source_clauses(ordinary):
        preceding, previous = previous, clause
        heading = next(((p, m) for p, pattern in labels if (m := pattern.match(clause))), None)
        if heading:
            scope = (heading[0],)
            preceding = ""
            clause = clause[heading[1].end():].strip(" :：")
        if not re.search(r"不得分|不给分|不计分|no credit|zero points", clause, re.I):
            continue
        condition_word = r"未|缺|漏|没有|若|如|否则|without|unless|if\b"
        if not re.search(condition_word, clause, re.I):
            if not re.search(condition_word, preceding, re.I):
                continue
            joined = re.search(re.escape(preceding) + r"\s*[，,]\s*" + re.escape(clause), ordinary)
            if joined is None:
                continue
            clause = joined[0]
        items = [(p, s) for p in scope for s in p.steps]
        if not items:
            unresolved.append(clause)
            continue
        # Match the named award, not the condition whose absence triggers the loss.
        target = re.split(r"时|则|[，,]", clause)[-1]
        named = []
        for part, step in items:
            name = anchors.get((part.id, step.id), (step.criterion, ""))[0]
            if re.search(re.escape(_words(name)) + r"(?:项)?(?:不得分|不给分|不计分)", _words(target)):
                named.append((part, step))
        if not named:
            named = [(part, step) for part, step in items if clause in step.required_conditions]
        if len(named) == 1:
            part, step = named[0]
            requirements.setdefault((part.id, step.id), []).append(clause)
        else:
            unresolved.append(clause)
    # Explicit source-bound conditions expressed in other words can also be
    # judged separately. Never accept an invented condition as a scoring gate.
    for part in parts:
        for step in part.steps:
            key = (part.id, step.id)
            for condition in step.required_conditions:
                if not (match_source_quote(ordinary, condition) and re.search(
                    r"必须|须|要求|只有|仅当|未|缺|漏|不得分|should|must|required|only if|without|unless",
                    condition, re.I
                )):
                    raise ValueError(f"{part.id}/{step.id}: quote the teacher's required condition. "
                                     "Use required_conditions only for a teacher rule that withholds this step’s credit. "
                                     "Put ordinary task instructions in criterion and omit that gate.")
                if condition in unresolved:
                    continue
                if any(condition in values for identity, values in requirements.items() if identity != key):
                    raise ValueError(f"{part.id}/{step.id}: condition belongs to a different scoring step.")
                values = requirements.setdefault(key, [])
                if condition not in values:
                    values.append(condition)
    gaps = [f"请核对该条件适用的评分项 / Check which scoring item this condition applies to: {clause}"
            for clause in unresolved]
    return {key: tuple(values) for key, values in requirements.items()}, gaps


def teacher_awards_match(rules, *, verified_policy_ids=(), verified_policy_checks=()):
    from backend.services.part_rubric import (
        _NOT_FULL, _REQUIRED, _method_scope_check, _requires_method, _teacher_alternative_fields, primary_rule_text, verify_teacher_numbers,
    )

    if not rules:
        return True
    method_checks = [c for c in verified_policy_checks if c.get("policy_type") == "method_scope"]
    if any(p.alternative.use_primary for p in rules.parts) and not method_checks:
        return False
    if method_checks and (_method_scope_check(rules.teacher_rubric, rules)["policy_id"] not in verified_policy_ids):
        return False
    for part in rules.parts:
        policy = part.alternative
        if method_checks:
            # The complete original and every part's policy are already bound together.
            continue
        if policy.max_deduction is not None and policy.source_quote:
            try:
                fields = _teacher_alternative_fields(policy.source_quote, policy)
            except ValueError:
                fields = {}
            if "deduct_per_error" in fields and "max_deduction" not in fields:
                return False
        if _NOT_FULL.search(policy.source_quote) and policy.maximum.resolve(part.total_pts) == part.total_pts:
            return False
        if (policy.source_quote in {rules.stem, part.stem} and _REQUIRED.search(policy.source_quote)
                and not _requires_method(policy.source_quote)):
            return False
    try:
        ordinary = primary_rule_text(rules.teacher_rubric or "", rules, interpreted_methods=bool(method_checks))
        allocation_policies = []
        anchors = validate_teacher_point_items(rules, ordinary, allocation_policies=allocation_policies,
                                              verified_policy_ids=verified_policy_ids, shared_source=(rules.teacher_rubric if
            any(c.get("policy_type") == "shared_primary_deductions" for c in verified_policy_checks) else ""))
        verify_teacher_numbers(rules.teacher_rubric or "", rules, rules.total_pts,
                               anchors=anchors, allocation_policies=allocation_policies, verified_policy_ids=verified_policy_ids, verified_policy_checks=verified_policy_checks)
        conditions, gaps = bind_step_conditions(rules.parts, ordinary, anchors)
        if any(step.required_conditions != conditions.get((part.id, step.id), ())
               for part in rules.parts for step in part.steps) or set(gaps) - set(rules.teacher_gaps):
            return False
    except ValueError:
        return False
    return True
