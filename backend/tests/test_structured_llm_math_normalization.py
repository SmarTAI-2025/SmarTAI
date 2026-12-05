import json

import pytest

from pydantic import BaseModel

from backend.tools.structured_llm import (
    _clean_strings,
    extract_and_parse_json,
    format_math_and_quotes,
    normalize_code_line_breaks,
)


class _MathPayload(BaseModel):
    prose: str
    solution_code: str


class _EvidencePayload(BaseModel):
    quote: str
    context_quote: str
    source_quote: str
    reason: str


@pytest.mark.parametrize("source", [
    r"\(x^2=1\)", r"\frac{a}{b}=1", '"x=1"',
    "First line\n  second line", r"$x \neq y$",
    "$a\bbar$", r"literal\ntext", r"$$x=1$",
])
def test_json_evidence_preserves_original_text_while_explanation_renders(source):
    parsed = extract_and_parse_json(json.dumps({
        "quote": source, "context_quote": source, "source_quote": source,
        "reason": r"Check \(x^2=1\).",
    }), _EvidencePayload)
    assert parsed.quote == parsed.context_quote == parsed.source_quote == source
    assert parsed.reason == "Check $x^2=1$."


def test_prose_linebreaks_preserve_code_and_tex_escapes():
    assert format_math_and_quotes(r"first\nsecond\n$x \neq y$") == "first\nsecond\n$x \\neq y$"
    code = '```python\nprint("\\n")\n```\n`\\n` and $\\nu+\\nabla f$'
    assert format_math_and_quotes(code) == code


def test_wraps_formula_only_bare_latex_as_one_expression():
    value = "Evaluate\n\\int_{0}^{1} x e^{x^2} dx.\nShow the substitution."

    assert format_math_and_quotes(value) == (
        "Evaluate\n$\\int_{0}^{1} x e^{x^2} dx$.\nShow the substitution."
    )


def test_wraps_bare_inline_latex_atoms_without_swallowing_prose():
    value = r"For a 30^\circ incline with \mu_k=0.20, use m \times n matrices."

    assert format_math_and_quotes(value) == (
        "For a $30^\\circ$ incline with $\\mu_k$=0.20, use m $\\times$ n matrices."
    )


def test_preserves_existing_math_and_code_verbatim():
    value = "Already $\\mu_k=0.2$.\n```python\npattern = r'\\mu'\n```\nUse `r'\\theta'`."

    assert format_math_and_quotes(value) == value


def test_normalizes_standard_latex_delimiters_before_bare_fallback():
    assert format_math_and_quotes(r"Solve \(x^2=1\) now.") == "Solve $x^2=1$ now."


@pytest.mark.parametrize("value,expected", [
    (r"$$x+y=z$（说明 $x=y$）。", r"$x+y=z$（说明 $x=y$）。"),
    (r"Proof: $x+y=z$$. Next $x=y$.", r"Proof: $x+y=z$. Next $x=y$."),
    (r"\[x+y=z\]", r"$$x+y=z$$"),
    (r"Cost: $5 and $$10", r"Cost: $5 and $$10"),
    ("$$x=1\ny=2$$ where x = $1$.", "$$x=1\ny=2$$ where x = $1$."),
    (r"$$\text{value $x$}$$", r"$$\text{value $x$}$$"),
    (r"`\(x=1\)` and `$$x=1$`", r"`\(x=1\)` and `$$x=1$`"),
    ("```tex\n\\[x=1\\]\n$$x=1$\n```", "```tex\n\\[x=1\\]\n$$x=1$\n```"),
])
def test_math_delimiter_repairs_are_local_and_leave_code_or_ambiguous_text(value, expected):
    assert format_math_and_quotes(value) == expected


def test_preserves_unfenced_source_code_and_code_fields():
    implementation = "def parse(value):\n    return r'\\mu:' + value"

    assert format_math_and_quotes(implementation) == implementation
    assert _clean_strings({"solution_code": implementation}) == {
        "solution_code": implementation
    }


def test_json_output_normalizes_prose_but_preserves_solution_code():
    parsed = extract_and_parse_json(
        json.dumps(
            {
                "prose": r"Use \mu_k on a 30^\circ incline.",
                "solution_code": r"pattern = r'\mu'",
            }
        ),
        _MathPayload,
    )

    assert parsed.prose == "Use $\\mu_k$ on a $30^\\circ$ incline."
    assert parsed.solution_code == "pattern = r'\\mu'"


def test_decodes_model_escaped_code_line_breaks_after_json_parsing():
    escaped = r"import math\n\ndef stable_softmax(xs):\n    return []"

    assert normalize_code_line_breaks(escaped) == (
        "import math\n\ndef stable_softmax(xs):\n    return []"
    )
    assert _clean_strings({"solution_code": escaped}) == {
        "solution_code": "import math\n\ndef stable_softmax(xs):\n    return []"
    }


def test_code_line_break_repair_preserves_escapes_inside_source_strings():
    escaped = 'print("\\\\n")\\npattern = r"\\n"\\nreturn pattern'

    assert normalize_code_line_breaks(escaped) == (
        'print("\\\\n")\npattern = r"\\n"\nreturn pattern'
    )


def test_does_not_reinterpret_test_input_or_output_fields_as_source_code():
    payload = {"input": r"first\nsecond", "expected_output": r"line\n"}

    assert _clean_strings(payload) == payload


def test_repairs_double_escaped_generated_markdown_without_touching_math_meaning():
    value = (
        r"1. **Substitution:** Let $u=x^2$.\\n\\n"
        r"2. Evaluate $$$\\frac{1}{2}\\left(e-1\\right)$$$."
    )

    assert format_math_and_quotes(value) == (
        "1. **Substitution:** Let $u=x^2$.\n\n"
        r"2. Evaluate $$\frac{1}{2}\left(e-1\right)$$."
    )


def test_does_not_decode_real_latex_nu_or_nabla_as_newlines():
    value = r"Use \nu and \nabla f in the proof."

    assert format_math_and_quotes(value) == r"Use $\nu$ and $\nabla$ f in the proof."
    uncommon = r"$x \nrightarrow y$, $x \neqslant y$"
    assert format_math_and_quotes(uncommon) == uncommon


def test_repairs_overescaped_group_notation_without_inserting_new_math_spans():
    value = r"$G=\\langle r,s\\rangle$, $x \\star y$, $r,\\dots,r^n$."
    assert format_math_and_quotes(value) == r"$G=\langle r,s\rangle$, $x \star y$, $r,\dots,r^n$."


def test_bare_multiline_environment_remains_one_complete_math_block():
    environment = "\\begin{align*}\nx &= 1 \\\\\ny &= 2\n\\end{align*}"
    assert format_math_and_quotes(environment) == "\n$$\n" + environment + "\n$$\n"
    assert format_math_and_quotes("$$\n" + environment + "\n$$") == "$$\n" + environment + "\n$$"
    assert format_math_and_quotes("```tex\n" + environment + "\n```") == "```tex\n" + environment + "\n```"
    assert format_math_and_quotes(r"\begin{align*}") == r"\begin{align*}"


def test_provider_and_decoded_model_text_are_storable_without_rewriting_literal_escapes():
    import json
    from pydantic import BaseModel
    from backend.llm.providers import LLMResponse
    from backend.tools.structured_llm import extract_and_parse_json

    class Output(BaseModel):
        source_excerpt: str

    expected = "式子 α🙂\n" + r"\u0000" + " \ufffd \ufffd"
    assert LLMResponse("a\x00b", "p", "m", 0).content == "a\ufffdb"
    encoded = json.dumps({"source_excerpt": "式子 α🙂\n" + r"\u0000" + " \x00 \ud800"})
    for strict in (False, True):
        assert extract_and_parse_json(encoded, Output, require_complete=strict).source_excerpt == expected
