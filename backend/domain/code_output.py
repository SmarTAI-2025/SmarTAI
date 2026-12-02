"""Source-bound admission for the given-program, given-stdin reasoning exercise."""

from decimal import Decimal
import hashlib
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class CodeOutputSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    form: Literal["choice", "blank", "explanation"]
    language: str = Field(max_length=24)
    code: str = Field(min_length=1, max_length=32_768)
    stdin: str = Field(max_length=8192)
    input_quote: str = Field(min_length=1, max_length=8448)
    choices: dict[str, str] = Field(default_factory=dict, max_length=12)


class CodeOutputQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    stem_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: CodeOutputSource | None = None


_FENCE = re.compile(r"^```(?P<language>[^\r\n]*)\r?\n(?P<code>.*?)^```[ \t]*(?=\r?$)", re.M | re.S)
_LANGUAGES = {"py": "python", "python": "python", "c": "c", "cpp": "cpp", "c++": "cpp"}
_INPUT_LABEL = r"^[ \t]*(?:sample input|given input|standard input|stdin|input|示例输入|样例输入|标准输入|输入示例|给定输入|输入)[ \t]*[:：]"
_INPUT = re.compile(_INPUT_LABEL + r"(?:[ \t]|\r?\n)?(?P<payload>.+)\Z", re.I | re.S)
_INPUT_HEADER = re.compile(_INPUT_LABEL + r"[ \t]*", re.I)
_NUMERIC_INPUT_LINE = re.compile(r"[ \t]*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
                                 r"(?:[ \t]+[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)*[ \t]*")
_INLINE_INPUT = re.compile(
    r"(?:\b(?:input (?:is|of)|stdin is)\b|(?:输入(?:是|为)))"
    r"[ \t]*(?P<payload>`[^`\r\n]+`|[+-]?\d+(?:\.\d+)?)(?=[ \t]*(?:[,，。;；?？]|$))",
    re.I,
)
_ONES = dict(zip("zero one two three four five six seven eight nine".split(), range(10)))
_TEENS = dict(zip("ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(), range(10, 20)))
_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
_NONZERO_ONES = "|".join(list(_ONES)[1:])
_UNDER_HUNDRED = rf"(?:{'|'.join(_TENS)})(?:[ -](?:{_NONZERO_ONES}))?|{'|'.join(_TEENS)}|{_NONZERO_ONES}|zero"
ENGLISH_CARDINAL = rf"(?:(?:{_NONZERO_ONES}) hundred(?: (?:and )?(?:{_UNDER_HUNDRED}))?|{_UNDER_HUNDRED})"
_ENGLISH_CARDINAL = re.compile(ENGLISH_CARDINAL, re.I)
_OPTION = re.compile(r"^[ \t]*[(（]?([A-Za-zＡ-Ｚａ-ｚ]|[0-9０-９]+|[一二三四五六七八九十]+)"
                     r"[.．、)）:：][ \t]*(.*?)[ \t]*$", re.M)
_BLANK = re.compile(r"(?<!\\)_{2,}|(?:\\_){2,}|\\underline\{\s*(?:\\hspace\*?\{[^{}]+\}|_+)?\s*\}|□+")
_BLANK_COUNT = re.compile(r"(?<![第0-9])([1-9][0-9]*|[一二两三四五六七八九十]+)\s*(?:(?:个)?空(?!格|白|间)|blanks?\b)"
                          r"|\b(one|two|three|four|five|six|seven|eight|nine|ten)\s+blanks?\b", re.I)
_MULTIPLE_CHOICE = re.compile(r"多选|多项选择|不定项|可选多项|\b(?:multiple[- ]select|select all|choose all|"
                              r"more than one (?:answer|option))\b", re.I)
_PRINTED_ITEMS = re.compile(r"\b(?:which|select all|choose all)\b[^.?\n]{0,80}\b(?:values|numbers|lines)\b"
                            r"[^.?\n]{0,80}\b(?:print(?:s|ed)?|output|appear(?:s)?)\b"
                            r"|\b(?:select|choose) all (?:printed|output) (?:values|numbers|lines)\b"
                            r"|(?:选出|选择|哪些)[^。？\n]{0,36}(?:输出|打印)[^。？\n]{0,24}(?:数值|数字|行)", re.I)


def choice_number(text):
    from backend.services.math_rubric_plan import _number_value

    text = unicodedata.normalize("NFKC", text).strip().casefold().replace("−", "-")
    sign = re.match(r"^(?:[+负-]|minus\s+|negative\s+)", text)
    digits = text[sign.end():] if sign else text
    if _ENGLISH_CARDINAL.fullmatch(digits):
        words = re.split(r"[ -]+", digits)
        hundreds = 100 * _ONES[words.pop(0)] if len(words) > 1 and words[1] == "hundred" else 0
        vocabulary = _ONES | _TEENS | _TENS
        value = Decimal(hundreds + sum(vocabulary.get(word, 0) for word in words))
    else:
        value = _number_value(digits)
    return value.copy_negate() if sign and sign[0] != "+" else value


def choice_key(label):
    try:
        value = choice_number(label)
        fixed = format(value, "f")
        return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed
    except ValueError:
        return unicodedata.normalize("NFKC", label).strip().upper()


def multiple_choice(stem):
    return bool(_MULTIPLE_CHOICE.search(_OPTION.sub("", _FENCE.sub("", stem))))


def choice_output_items(stem, stdout):
    prose = _OPTION.sub("", _FENCE.sub("", stem))
    match = _PRINTED_ITEMS.search(prose)
    if match:
        return stdout.strip().splitlines() if re.search(r"\blines\b|行", match[0], re.I) else stdout.split()
    return [stdout]


def blank_count(stem, input_quote):
    from backend.services.math_rubric_plan import _number_value

    prose = _FENCE.sub("", stem).replace(input_quote, "", 1)
    markers = len(_BLANK.findall(re.sub(r"`[^`\n]*`", "", prose)))
    declared = {int(_number_value(match[1] or match[2])) for match in _BLANK_COUNT.finditer(prose)}
    if markers:
        declared.add(markers)
    if len(declared) > 1:
        raise ValueError("The stated number of blanks conflicts with the blank markers.")
    return next(iter(declared), 1)


def stem_digest(stem):
    return hashlib.sha256(stem.encode("utf-8")).hexdigest()


def _option_text(value):
    return value[1:-1] if re.fullmatch(r"`[^`]*`", value) else value


def bind_code_output(candidate, *, stem, document, incomplete=False):
    """Accept original bytes or retain an unavailable descriptor for manual grading."""
    unavailable = CodeOutputQuestion(stem_sha256=stem_digest(stem))
    if incomplete:
        return unavailable
    try:
        source = CodeOutputSource.model_validate(candidate)
    except ValidationError:
        return unavailable
    if source.language not in {"python", "c", "cpp"}:
        return unavailable
    blocks = list(_FENCE.finditer(stem))
    if len(blocks) != 1:
        return unavailable
    block, = blocks
    declared = block["language"].strip().lower()
    if (block["code"] != source.code or not source.code.strip()
            or (declared and _LANGUAGES.get(declared) != source.language)
            or not re.search(r"^" + re.escape(source.code), document, re.M)):
        return unavailable
    for original in _FENCE.finditer(document):
        if source.code in original["code"] and (
            original["code"] != source.code
            or (original["language"].strip() and _LANGUAGES.get(original["language"].strip().lower()) != source.language)
        ):
            return unavailable
    prose = stem[:block.start()] + stem[block.end():]
    quote = source.input_quote
    original_input = re.compile(r"^" + re.escape(quote) + r"(?=\r?$)", re.M)
    payload = _INPUT.fullmatch(quote)
    inputs = [payload["payload"]] if payload else _INLINE_INPUT.findall(quote)
    if (len(inputs) != 1 or _option_text(inputs[0]) != source.stdin
            or not original_input.search(prose) or not original_input.search(document)):
        return unavailable
    if source.form == "choice":
        option_rows = _OPTION.findall(prose)
        options = {label: _option_text(value) for label, value in option_rows}
        if (len(options) < 2 or len(options) != len(option_rows) or source.choices != options
                or len({choice_key(label) for label in options}) != len(options)):
            return unavailable
        if not all(line in document for line in prose.splitlines() if _OPTION.fullmatch(line)):
            return unavailable
    elif source.choices:
        return unavailable
    return CodeOutputQuestion(stem_sha256=unavailable.stem_sha256, source=source)


_RECOGNIZED_HEADING = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?(?:question\s*|problem\s*|q\s*|第\s*)"
    r"(\d+(?:\.\d+)*)(?=[ \t.:：、题*]|$)", re.I | re.M)


def _without_heading_bold(line):
    match = re.fullmatch(r"([ \t]*(?:#{1,6}[ \t]+)?)\*\*(.+)\*\*[ \t]*(\r?)", line)
    return match[1] + match[2] + match[3] if match and "**" not in match[2] else line


def _header_words(line):
    # Only the repeated page furniture is compared this way. The exercise,
    # including the program and labelled input, is returned from its original bytes.
    text = re.sub(r"^[ ]{0,3}#{1,6}[ \t]+", "", line.strip("\r\n"))
    return _without_heading_bold(text).split()


def _without_repeated_page_header(section, preamble):
    """Ignore layout of a complete repeated document header, never part of one."""
    expected = [word for line in preamble.splitlines() for word in _header_words(line)]
    if not expected or "```" in preamble or "~~~" in preamble:
        return section
    lines = section.splitlines(keepends=True)
    remaining, end = len(expected), len(lines)
    while remaining and end:
        end -= 1
        words = _header_words(lines[end])
        if words:
            start = remaining - len(words)
            if start < 0 or words != expected[start:remaining]:
                return section
            remaining = start
    if remaining or end < 2 or lines[end - 1].strip():
        return section
    return "".join(lines[:end]).rstrip("\r\n")


def recognized_question_section(stem, document, number):
    """Identify the original section without normalizing any executable evidence."""
    stem, document = stem.strip("\r\n"), document.strip("\r\n")
    # A heading-looking comment in a program belongs to the program.
    masked = _FENCE.sub(lambda m: " " * len(m[0]), document)
    headings = list(_RECOGNIZED_HEADING.finditer(masked))
    if not headings:
        return document if document == stem else None
    label = re.fullmatch(r"(?:question\s*|problem\s*|q\s*|第\s*)?(\d+(?:\.\d+)*)(?:题)?", str(number), re.I)
    indexes = [i for i, heading in enumerate(headings) if label and heading[1] == label[1]]
    if len(indexes) != 1:
        return None
    i, = indexes
    end = headings[i + 1].start() if i + 1 < len(headings) else len(document)
    section = document[headings[i].start():end].strip("\r\n")
    if section == stem:
        return section

    def displayed(text):
        title, newline, body = text.partition("\n")
        title = _without_heading_bold(title)
        heading = _RECOGNIZED_HEADING.match(title)
        if heading and heading[1] == label[1]:
            text = title[heading.end():].lstrip(" \t.:：、题*") + newline + body
        # Ignore presentation only when comparing complete sections. Always
        # bind the program, choices and input against the original below.
        pieces, start = [], 0
        for block in _FENCE.finditer(text):
            pieces.extend((re.sub(r" {2}(?=\r?$)", "", text[start:block.start()], flags=re.M), block[0]))
            start = block.end()
        pieces.append(re.sub(r" {2}(?=\r?$)", "", text[start:], flags=re.M))
        return "".join(pieces).strip("\r\n")
    extracted = displayed(stem)
    if displayed(section) == extracted:
        return section
    # OCR can give the same running header different paragraph spacing on adjacent pages.
    preamble = document[:headings[0].start()].strip("\r\n")
    if preamble and i + 1 < len(headings):
        section = _without_repeated_page_header(section, preamble)
        if displayed(section) == extracted:
            return section
    # A reader may omit a Markdown title while copying the complete exercise below it.
    # Freeze the original title too, including any instructions it carries.
    title, _, body = section.partition("\n")
    if (title.lstrip().startswith("#") and not _RECOGNIZED_HEADING.match(stem)
            and body and displayed(body) == extracted):
        return section
    return None


_PRINTED_OUTPUT_FORM = re.compile(
    r"(?:output prediction|predict(?:ing)? the output|输出预测|预测输出)\s*[-–—:：·(（]\s*"
    r"(?:(?P<choice>multiple[- ]choice|单项选择|选择题?)|(?P<blank>fill[- ]in(?: the blanks?)?|填空题?)|"
    r"(?P<explanation>(?:short )?explanation|简答题?|简短解释))[)）]?\s*[.。]?", re.I)


def explicitly_typed_output(stem, document, number):
    """Bind an explicitly labelled answer format and its literals from the same source."""
    if "```" not in stem:
        return None
    section = recognized_question_section(stem, document, number)
    if not section:
        return None
    title = section.splitlines()[0].strip()
    title = _RECOGNIZED_HEADING.sub("", title, count=1).strip(" \t.:：、题*#")
    found = _PRINTED_OUTPUT_FORM.fullmatch(title)
    if not found:
        return None
    descriptor = bind_recognized_code_output({"form": found.lastgroup}, stem=section, document=section, number=number)
    return (section, descriptor) if descriptor.source else None


def bind_recognized_code_output(candidate, *, stem, document, number, incomplete=False):
    """Recover model serialization differences only from one verbatim question."""
    bound = bind_code_output(candidate, stem=stem, document=document, incomplete=incomplete)
    if bound.source or incomplete or not isinstance(candidate, dict):
        return bound
    form = candidate.get("form")
    section = recognized_question_section(stem, document, number)
    if form not in ("choice", "blank", "explanation") or section is None:
        return bound
    blocks = list(_FENCE.finditer(section))
    if len(blocks) != 1:
        return bound
    block, = blocks
    language = _LANGUAGES.get(block["language"].strip().lower())
    code = block["code"]
    if not language or candidate.get("language", language) != language:
        return bound
    if candidate.get("code", code) not in (code, code.removesuffix("\n")):
        return bound

    prose = section[:block.start()] + section[block.end():]
    inputs = [(line, _INPUT.fullmatch(line)) for line in prose.splitlines()
              if _INPUT_HEADER.fullmatch(line) or _INPUT.fullmatch(line)]
    if len(inputs) != 1 or _INLINE_INPUT.search(prose):
        return bound
    quote, explicit = inputs[0]
    if not explicit:
        return bound
    stdin = _option_text(explicit["payload"])
    # A model may quote inline Markdown or append a read-line terminator.
    # Use exactly the bytes in the labelled source, including internal spaces.
    plain_quote = quote[:explicit.start("payload")] + stdin
    quotes, values = {quote, plain_quote}, {stdin, stdin + "\n"}
    # Numeric input followed by a Markdown hard break may be transcribed
    # without its two layout spaces. Retain the original bytes for execution.
    if stdin.endswith("  ") and _NUMERIC_INPUT_LINE.fullmatch(stdin):
        quotes.add(quote[:-2])
        values.update((stdin[:-2], stdin[:-2] + "\n"))
    if candidate.get("input_quote", quote) not in quotes:
        return bound
    if candidate.get("stdin", stdin) not in values:
        return bound

    choices = {label: _option_text(value) for label, value in _OPTION.findall(prose)}
    if bool(choices) != (form == "choice") or candidate.get("choices", choices) not in ({}, choices):
        return bound
    exact = dict(form=form, language=language, code=code, stdin=stdin, input_quote=quote, choices=choices)
    return bind_code_output(exact, stem=stem, document=section)


def _edited_output_parts(stem, source):
    blocks = list(_FENCE.finditer(stem))
    if len(blocks) != 1:
        return None
    block, = blocks
    # Keep the program's position as a boundary when comparing instructions.
    prose = stem[:block.start()] + "\n\x00program\n" + stem[block.end():]
    lines = prose.splitlines()
    choices = {key: _option_text(value) for key, value in _OPTION.findall(prose)}
    inputs, instructions = [], []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if _OPTION.fullmatch(line):
            continue
        explicit = _INPUT.fullmatch(line)
        if _INPUT_HEADER.fullmatch(line):
            # Undelimited text could also be a new grading instruction.
            # Rebind a changed multiline block only for unambiguous numeric input;
            # unchanged arbitrary text retains its original quoted boundary.
            start = index
            while index < len(lines) and _NUMERIC_INPUT_LINE.fullmatch(lines[index]):
                index += 1
            quote = "\n".join(lines[start - 1:index])
            if index == start:
                old = source.input_quote.splitlines()
                if len(old) < 2 or lines[start - 1:start - 1 + len(old)] != old:
                    return None
                index = start - 1 + len(old)
                quote = source.input_quote
            inputs.append((quote, _option_text(_INPUT.fullmatch(quote)["payload"])))
            instructions.append("\x00input")
        elif explicit:
            inputs.append((line, _option_text(explicit["payload"])))
            instructions.append("\x00input")
        else:
            inline = list(_INLINE_INPUT.finditer(line))
            inputs.extend((line, _option_text(value["payload"])) for value in inline)
            instructions.append(_INLINE_INPUT.sub(lambda m: m[0][:m.start("payload") - m.start()] + "\x00input", line))
    if len(inputs) != 1:
        return None
    return block, *inputs[0], choices, "\n".join(instructions).strip()


def rebind_edited_code_output(previous, stem, *, original_stem, display_only=False):
    """Reuse the previous form only while its source instructions still match."""
    unavailable = CodeOutputQuestion(stem_sha256=stem_digest(stem))
    descriptor = CodeOutputQuestion.model_validate(previous)
    source = descriptor.source
    if source is None or descriptor.stem_sha256 != stem_digest(original_stem):
        return unavailable
    if display_only:
        return bind_code_output(source, stem=stem, document=stem)
    original = _edited_output_parts(original_stem, source)
    edited = _edited_output_parts(stem, source)
    if not original or not edited or original[1:3] != (source.input_quote, source.stdin):
        return unavailable
    block, quote, stdin, choices, instructions = edited
    if instructions != original[4] or bool(choices) != (source.form == "choice"):
        return unavailable
    language = _LANGUAGES.get(block["language"].strip().lower(), source.language)
    candidate = source.model_copy(update={"code": block["code"], "language": language, "stdin": stdin,
                                          "input_quote": quote, "choices": choices})
    return bind_code_output(candidate.model_dump(), stem=stem, document=stem)


def code_output_data(problem):
    """Read the server-owned descriptor from preparation or persisted provenance."""
    if isinstance(problem, dict):
        if problem.get("type") != "推理题":
            return None
        direct = problem.get("code_output")
        provenance = problem.get("_math_rubric_source") or problem.get("source") or {}
    else:
        if problem.type != "推理题":
            return None
        direct = getattr(problem, "code_output", None)
        provenance = getattr(problem, "_math_rubric_source", None) or getattr(problem, "source", None) or {}
    data = direct or (provenance.get("presentation") or {}).get("code_output")
    return data.model_dump(mode="json") if isinstance(data, CodeOutputQuestion) else data


def code_output_form(problem):
    data = code_output_data(problem)
    if not data:
        return None
    parsed = CodeOutputQuestion.model_validate(data)
    return parsed.source.form if parsed.source else None


# An independently allocated format condition may accompany an executable
# scalar value. Match affirmative whole criteria so examples and optional
# formatting in nearby steps cannot become deductions.
_SCALAR = r"[`'\"]?[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?[`'\"]?"
_AWARD_VERB = (
    r"(?:(?:the\s+)?(?:student|response|answer)\s+)?(?:first\s+)?"
    r"(?:writ(?:e|es)|giv(?:e|es)|reports?|states?|shows?|identif(?:y|ies)|provides?)"
)
_OUTPUT_WORD = r"(?:the\s+)?(?:(?:exact|correct|final|actual|printed)\s+)*(?:output|value|result)"
_LABEL = r"(?P<label>output:)"
_QUOTED_LABEL = rf"(?P<quote>[`'\"]?){_LABEL}(?P=quote)"
_REQUIRED_LINE = re.compile(
    r"(?:(?:\d+(?:\.\d+)?\s+points?\s+for\s+)|"
    rf"(?:{_AWARD_VERB}\s+{_OUTPUT_WORD}(?:\s+(?:as\s+)?{_SCALAR})?\s+on\s+))?"
    rf"(?:a|the)\s+line\s+(?:beginning|starting)(?:\s+with)?\s+{_QUOTED_LABEL}"
    rf"(?:\s+(?:as|and\s+(?:reporting|showing|giving|stating|containing))\s+{_SCALAR})?"
    rf"(?:\s*\((?:e\.g\.|i\.e\.),?\s*[`'\"]?output:\s*{_SCALAR}[`'\"]?\))?\.?", re.I,
)
_EXACT_OUTPUT_LINE = re.compile(
    rf"{_AWARD_VERB}\s+{_OUTPUT_WORD}\s+(?:line(?:\s+as)?|as)\s+(?P<quote>[`'\"]?){_LABEL}\s*"
    r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?(?P=quote)"
    r"(?:\s+\(the final (?:running )?(?:total|value|output) after processing [+-]?\d+\))?\.?", re.I,
)


def required_output_line(text):
    lines = [line.strip().rstrip(".。") for line in text.splitlines() if line.strip()]
    matches = [_REQUIRED_LINE.fullmatch(line) or _EXACT_OUTPUT_LINE.fullmatch(line) for line in lines]
    if matches and all(matches) and len({m["label"] for m in matches}) == 1:
        return matches[0]
    return None


_FINAL_OUTPUT_RULE = re.compile(
    r"(?:(?:correctly\s+)?(?:report|state|give|write|provide|identify)s?\s+(?:the\s+)?)?"
    r"(?:(?:correct|exact|actual|final|printed|program)\s+)*(?:stdout|output)(?:\s+value)?"
    rf"(?:\s+(?:(?:of|as|is)\s+)?{_SCALAR})?\.?|"
    r"(?:正确)?(?:给出|写出|指出)(?:程序的?)?(?:正确|实际|最终)?输出(?:值)?[。.]?", re.I)


def bind_explanation_output_step(rules):
    """Bind the unique result-only award, preserving all model and teacher allocations."""
    if len(rules.parts) == 1 and len(rules.parts[0].steps) >= 2:
        part, = rules.parts
        candidates = [step.id for step in part.steps
                      if (required_output_line(step.source_quote or step.criterion)
                          or _FINAL_OUTPUT_RULE.fullmatch((step.source_quote or step.criterion).strip()))]
        if len(candidates) == 1:
            steps = tuple(step.model_copy(update={"code_output": True}) if step.id == candidates[0] else step
                          for step in part.steps)
            return rules.model_copy(update={"parts": (part.model_copy(update={"steps": steps}),)})
    raise ValueError("Mark exactly one independent final stdout step with code_output=true. "
                     "Keep the explanation and intermediate work in their own funded steps.")


def independent_output_steps(rules, count, *, allow_output_marker=False):
    if rules is None or len(rules.parts) != 1 or rules.nonblank_floor.resolve(rules.total_pts):
        raise ValueError("Use one funded point step per blank in source order.")
    part, = rules.parts
    if (len(part.steps) != count or part.deductions or part.alternative.source_quote or part.alternative.field_sources
            or any(step.required_conditions or (step.code_output and not allow_output_marker) or step.test_suite
                   for step in part.steps)):
        raise ValueError(f"Use exactly {count} independent point steps, one per blank in source order.")
    return part


_BLANK_POSITION = re.compile(r"第\s*([1-9][0-9]*|[一二两三四五六七八九十]+)\s*(?:个)?空"
                             r"|\bblank\s*#?([1-9][0-9]*)\b", re.I)


def ordered_blank_steps(rules, count):
    from backend.services.math_rubric_plan import _number_value

    part = independent_output_steps(rules, count)
    for index, step in enumerate(part.steps, 1):
        positions = {int(_number_value(match[1] or match[2])) for text in (step.criterion, step.source_quote)
                     for match in _BLANK_POSITION.finditer(text)}
        if positions - {index}:
            raise ValueError(f"Scoring step {index} must refer only to blank {index}, in source order.")
    return part


def selection_awards(text, maximum):
    """Read the complete fixed selection policy from the authoritative rubric."""
    from backend.services.binary_scoring import whole_question_policy
    from backend.services.math_rubric_plan import _NUMBER, _number_value

    if (re.match(r"\s*(?:全(?:部)?选对|全选正确)", text)
            and whole_question_policy(text, maximum)):
        return 0, 0
    award = rf"满分|full (?:credit|marks)|no credit|(?:{_NUMBER})\s*(?:分|points?|marks?)"
    clauses = {
        "full": r"全(?:部)?选(?:择)?(?:正确|对)|全对|all correct options",
        "wrong": r"(?:任一)?错选|选错|任何错误选项|any wrong option",
        "subset": r"少选(?:(?:且|但)?(?:无错选|未错选|没有错误选项))?|部分选对|partial selection",
    }
    scores = {}
    for clause in re.split(r"[；;。\n]|[,，](?=\s*(?:全|错|选错|少选|部分|all |any |partial ))", text, flags=re.I):
        if not clause.strip():
            continue
        for role, subject in clauses.items():
            match = re.fullmatch(rf"\s*(?:{subject})\s*(?:(?:得|给|计|earns?|gets?)\s*|[:：=]\s*)?"
                                 rf"({award})\s*\.?\s*", clause, re.I)
            if match and role not in scores:
                amount = match[1].casefold()
                if amount in {"满分", "full credit", "full marks"}:
                    scores[role] = Decimal(str(maximum))
                elif amount == "no credit":
                    scores[role] = 0
                else:
                    points = re.match(_NUMBER, amount, re.I)
                    try:
                        scores[role] = _number_value(points[0])
                    except ValueError as exc:
                        raise ValueError("Set full, wrong-selection and partial-selection awards explicitly.") from exc
                break
        else:
            raise ValueError("Set full, wrong-selection and partial-selection awards explicitly.")
    maximum = Decimal(str(maximum))
    if scores.get("full") != maximum or not all(0 <= scores.get(role, -1) <= maximum for role in ("wrong", "subset")):
        raise ValueError("Set full, wrong-selection and partial-selection awards explicitly.")
    return float(scores["wrong"]), float(scores["subset"])


def code_output_rubric_context(problem):
    data = code_output_data(problem)
    source = CodeOutputQuestion.model_validate(data).source if data else None
    if source is None:
        return {}
    stem = problem["stem"] if isinstance(problem, dict) else problem.stem
    context = {"code_output_form": source.form}
    if source.form == "blank":
        try:
            context["code_output_blank_count"] = blank_count(stem, source.input_quote)
        except ValueError:
            pass  # The server reports the conflicting source when validating a proposal.
    if source.form == "choice" and multiple_choice(stem):
        context["code_output_multi_select"] = True
    return context


RUBRIC_INSTRUCTION = (
    "For code_output_form=blank, fund exactly one independent part_rubric step per blank, "
    "in source order, using code_output_blank_count. Name each step by blank position and keep each explicit teacher award. "
    "Omit the code_output marker for blanks and single-choice items. Output whitespace or line breaks never create more blanks. For code_output_form=choice, "
    "fund only the option selection, without quoting or predicting the output. When code_output_multi_select "
    "is true, state the full-set, wrong-selection, and nonempty proper-subset awards in the single funded step. "
    "Preserve teacher rules. Without a teacher rule, use 'All correct options: full credit; "
    "Any wrong option: 0 points; Partial selection: 0 points' (or '全选正确：满分；错选：0分；少选：0分'). "
    "For code_output_form=explanation, use separate ordinary point steps for explanation and output. "
    "Preserve the teacher's explicit allocations. Mark only the independent final stdout step with code_output=true. "
    "Do not award the output again in any explanation step. Omit code_output for all other questions and steps."
)
