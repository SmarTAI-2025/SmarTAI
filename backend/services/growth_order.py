"""Asymptotic ordering of a bounded list of elementary positive functions, n -> infinity."""

from fractions import Fraction
import re


# Accept a conventional ordering instruction, optionally with n -> positive
# infinity. Residual conditions (including unfamiliar notation) are outside
# the theorem implemented by _order.
_INFINITY = re.compile(
    r"(?:当|as|when)?\s*\bn\s*(?:\\(?:to|rightarrow)\b|→|->|"
    r"趋(?:于|近于?|向)|tends?\s+to|approaches?)\s*"
    r"(?:\+\s*)?(?:\\infty\b|∞|(?:正)?无穷(?:大)?|(?:positive\s+)?infinity)\s*(?:时)?",
    re.I | re.ASCII,
)
_INSTRUCTION_WORDS = re.compile(
    r"增长率|增长速度|从小到大|由小[到至]大|递增|升序|从低到高|排列|排序|顺序|"
    r"下面|下列|以下|下述|各个|函数|表达式|各式|渐近|增长|按照|依照|次序|大小|非降|依次|分别|进行|"
    r"[按将把请给出的各个依为和并序]|"
    r"\b(?:rank|arrange|sort|order|the|following|these|functions?|expressions?|in|by|of|"
    r"their|asymptotic|growth|rates?|increasing|ascending|please)\b",
    re.I,
)


def _infinity_ordering(instruction):
    header = re.sub(r"^\s*(?:第\s*)?\d+(?:\.\d+)*(?:题|[.)、])?\s*(?:[①-⑳]|[(（]\d{1,2}[)）])?\s*", "", instruction)
    header = _INFINITY.sub(" ", header.replace("$", ""))
    return re.fullmatch(r"[\s，,。.;；()（）:：]*", _INSTRUCTION_WORDS.sub("", header)) is not None


def _normalize(expr):
    value = re.sub(r"\\(?:left|right|quad|,|;|!)", "", expr)
    # A space between numeric tokens is not permission to concatenate them.
    if re.search(r"[\d.]\s+[\d.]", value):
        return ""
    value = re.sub(r"\s+", "", value)
    for _ in range(3):
        value = re.sub(r"\\(?:d?frac)\{([^{}]+)\}\{([^{}]+)\}", r"((\1)/(\2))", value)
    value = value.replace(r"\log", "log").replace(r"\sqrt", "sqrt").replace("√", "sqrt")
    value = value.replace("{", "(").replace("}", ")").replace(r"\cdot", "*")
    value = re.sub(r"\^\((\d+|n)\)(?![\d.])", r"^\1", value)
    value = re.sub(r"log_\((\d+)\)(?![\d.])", r"log_\1", value)
    value = value.replace("log_(n)", "log_n")
    value = re.sub(r"(log_\d+|sqrt)\(n\)", r"\1n", value)
    value = re.sub(r"log_n\((\d+)\)(?![\w.])", r"log_n\1", value)
    value = re.sub(r"(?<![\w.)])\((n|\d+)\)(?![\w.(])", r"\1", value)
    return _ungroup(value)


def _ungroup(value):
    while value.startswith("(") and value.endswith(")") and _outer(value):
        value = value[1:-1]
    return value


def _outer(value):
    depth = 0
    for i, c in enumerate(value):
        depth += (c == "(") - (c == ")")
        if depth == 0 and i != len(value) - 1:
            return False
    return depth == 0


def _order(raw):
    if len(raw) > 512:
        return None
    t = _normalize(raw)
    depth = 0
    for char in t:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return None
    if depth:
        return None
    number = r"(?:\d{1,5}(?:\.\d{1,5})?|\.\d{1,5})"

    # A slash belongs to a power operand only inside a grouped fraction.
    # Outside the power a positive constant factor does not change its order.
    quotient = re.fullmatch(rf"(n\^{number})/({number})", t)
    if quotient and Fraction(quotient[2]) > 0:
        t = quotient[1]
    reciprocal = re.fullmatch(rf"({number})/({number})\^n", t)
    if reciprocal and min(Fraction(value) for value in reciprocal.groups()) > 0:
        t = f"({1 / Fraction(reciprocal[2])})^n"

    def power_operand(token):
        value = _ungroup(token)
        pattern = rf"{number}(?:/{number})?" if token != value else number
        return Fraction(value) if re.fullmatch(pattern, value) else None

    if re.fullmatch(r"\d{1,6}(?:\^\d{1,5})?", t) and not t.startswith("0"):
        return (1, 0, 0, 0)
    if t == "n!":
        return (4, 0, 0, 0)
    if t in {"n^n", "n^(n)"}:
        return (5, 0, 0, 0)
    if t == "n":
        return (1, 1, 0, 0)
    if t == "sqrtn":
        return (1, Fraction(1, 2), 0, 0)
    exponent = power_operand(t[2:]) if t.startswith("n^") else None
    if exponent is not None:
        return (1, exponent, 0, 0)
    base = power_operand(t[:-2]) if t.endswith("^n") else None
    if base is not None:
        if base <= 0:
            return None
        return (3 if base > 1 else 0, base, 0, 0) if base != 1 else (1, 0, 0, 0)
    log = r"log_([2-9]|[1-9][0-9]{1,4})n"
    if re.fullmatch(log, t):
        return (1, 0, 1, 0)
    if re.fullmatch(r"log_([2-9]|[1-9][0-9]{1,4})\(?" + log + r"\)?", t):
        return (1, 0, 0, 1)
    m = re.fullmatch(r"\(" + log + r"\)\^(\d{1,4})", t) or re.fullmatch(
        r"log_(\d+)\^(\d{1,4})n", t
    )
    if m and int(m[1]) > 1:
        return (1, 0, int(m[2]), 0)
    if re.fullmatch(r"n\*?" + log, t) or re.fullmatch(
        r"n/\(?log_n(?:[2-9]|[1-9][0-9]{1,4})\)?", t
    ):
        return (1, 1, 1, 0)
    if t.startswith("n/") and re.fullmatch(log, _ungroup(t[2:])):
        return (1, 1, -1, 0)
    m = re.fullmatch(r"n\^\(?" + log + r"\)?", t)
    if m:
        return (2, Fraction(1, int(m[1])), 0, 0)
    return None


def ordered_growth_classes(stem):
    if (
        not stem
        or len(stem) > 12000
        or not re.search(r"增长率|order of growth|asymptotic growth", stem, re.I)
    ):
        return []
    if not re.search(r"(?:由|从)小[到至]大|递增|升序|increasing|ascending", stem, re.I):
        return []
    body = re.split(r"[:：]\s*", stem, maxsplit=1)
    if len(body) != 2 or not _infinity_ordering(body[0]):
        return []
    listing = body[1].strip().removesuffix("。").removesuffix(".").rstrip()
    if "$$" in listing or r"\[" in listing:
        # OCR can split one comma-separated list across display blocks. Only
        # unwrap complete blocks with an explicit separator between terms.
        blocks = re.split(r"(\$\$[^$]+\$\$|\\\[[\s\S]*?\\\])", listing)
        separators = {",", "，", "、", ";", "；"}
        if len(blocks) < 3 or blocks[0].strip() or blocks[-1].strip():
            return []
        blocks[1::2] = [block[2:-2].strip() for block in blocks[1::2]]
        if not all(blocks[1::2]):
            return []
        for index in range(2, len(blocks) - 1, 2):
            between = blocks[index].strip()
            if between and between not in separators:
                return []
            if not between and blocks[index - 1][-1] not in separators and blocks[index + 1][0] not in separators:
                return []
        listing = " ".join(blocks).strip().removesuffix("。").removesuffix(".")
    if listing.startswith("$") and listing.endswith("$") and listing.count("$") == 2:
        listing = listing[1:-1]
    terms = []
    for raw in re.split(r"[,，、;；]", listing):
        term = raw.strip()
        if term.startswith("$") and term.endswith("$"):
            term = term[1:-1]
        terms.append(re.sub(r"^(?:\\quad\b\s*)+", "", term))
    if not 3 <= len(terms) <= 60:
        return []
    try:
        keys = [_order(term) for term in terms]
    except (ValueError, ZeroDivisionError):
        return []
    if any(key is None for key in keys):
        return []
    groups = {}
    for key, term in zip(keys, terms):
        groups.setdefault(key, []).append(term)
    return [groups[key] for key in sorted(groups)]


def edited_order_materials(source, prior, language):
    """Derive the answer and disjoint scoring comparisons for a pure ranking edit."""
    from backend.services.rubric_drafts import RubricDefinition, generated_rubric

    # Only replace an existing generated, single-part ranking. The regular edit
    # path interprets teacher material, mixed questions and special policies.
    if (source["type"] != "推理题" or source.get("reference_answer") or source.get("criterion")
            or source.get("alternative_rules") or source.get("teacher_subpart_points")
            or source.get("code_output") or source["question_structure"].get("subparts")):
        return None
    rules = prior.plan.part_rubric if prior else None
    if (not rules or rules.rubric_origin != "ai" or rules.teacher_rubric or len(rules.parts) != 1
            or rules.parts[0].origin_overrides or prior.plan.binary_policy or not prior.plan.allow_partial_credit
            or not ordered_growth_classes(rules.stem)):
        return None
    groups = ordered_growth_classes(source["stem"])
    terms = [term for group in groups for term in group]
    if not groups or len(set(terms)) != len(terms):
        return None
    # The ordering hint normalizes conventional shorthand. Publishing an answer
    # requires unambiguous scripts and complete TeX command names.
    commands = {"left", "right", "quad", "frac", "dfrac", "log", "sqrt", "cdot"}
    for term in terms:
        if (not set(re.findall(r"\\([a-zA-Z]+)", term)) <= commands
                or re.search(r"[_^]\s*(?:\d[\d.]|\.|\\)|\d\s*\\(?:quad\b|[,;!])\s*\d", term)):
            return None
    relations = [r" \asymp " if i else r" \prec " for group in groups for i in range(len(group))][1:]

    def chain(start, end):
        return terms[start] + "".join(relations[i] + terms[i + 1] for i in range(start, end))

    zh = language == "zh"
    legend = (r"$\prec$ 表示增长更慢，$\asymp$ 表示同阶；同阶项可互换。" if zh else
              r"$\prec$ means slower growth and $\asymp$ means the same growth rate. Tied terms may be interchanged.")
    reference = "$$\n" + chain(0, len(relations)) + "\n$$\n\n" + legend
    if any("log_n" in _normalize(term) for term in terms):
        identity = r"$n/\log_n a = n\log_a n$"
        reference += (f" 由换底公式，{identity}。" if zh else f" By change of base, {identity}.")

    maximum = Fraction(str(source["max_score"]))
    cents = maximum * 100
    if cents.denominator != 1 or cents < 1:
        return None
    # Fund each adjacent comparison once. Prefer equal groups with exact
    # budgets; for uneven groups round cumulative shares to preserve the sum.
    edges = len(relations)
    limit = min(8, edges, max(1, int(maximum)))
    count = next((n for n in range(limit, 1, -1) if edges % n == 0 and cents % n == 0), limit)
    steps = []
    start = paid = 0
    instruction = "正确判断以下相邻项的增长率关系：" if zh else "Correctly compare these adjacent growth rates: "
    for i in range(1, count + 1):
        end = i * edges // count
        cumulative = round(cents * end / edges)
        steps.append({"id": f"s{i}", "criterion": f"{instruction}${chain(start, end)}$",
                      "total_pts": (cumulative - paid) / 100})
        start, paid = end, cumulative
    part = rules.parts[0]
    try:
        definition = RubricDefinition(part_rubric={
            "id": source["q_id"], "label": source["number"], "stem": source["stem"],
            "total_pts": float(maximum), "nonblank_floor": rules.nonblank_floor,
            "parts": [{"id": part.id, "label": None, "total_pts": float(maximum), "steps": steps,
                       "alternative": part.alternative}],
        })
        criterion, draft = generated_rubric({**source, "reference_answer": reference}, definition, language=language)
    except ValueError:
        # Historical scoring policies that cannot bind here still go through
        # the normal generator and all of its publication checks.
        return None
    return reference, criterion, draft
