"""Versioned search-only normalization; source text is never modified."""
from functools import lru_cache
import re
import threading
import unicodedata

import snowballstemmer

_LOCAL = threading.local()


@lru_cache(maxsize=32768)
def stem(word):
    if not hasattr(_LOCAL, "stemmer"):
        _LOCAL.stemmer = snowballstemmer.stemmer("english")
    return _LOCAL.stemmer.stemWord(word)


def stems(terms):
    return ["stem:" + stem(term) for term in terms if re.fullmatch(r"[a-z]{3,}", term)]


def windows(text):
    """Small overlapping passages prevent unrelated exercises diluting a hit."""
    normalized = unicodedata.normalize("NFKC", text).lower()
    positions = [m.start() for m in re.finditer(r"(?m)^\s*\d+[.)、]\s+|(?<=[.!?。])\s+", normalized)]
    positions = sorted({0, *positions, len(normalized)})
    for left, right in zip(positions, positions[1:]):
        part = normalized[left:right]
        for offset in range(0, len(part), 450):
            yield part[offset:offset + 600]

_SUPER = re.compile(r"(?<=[a-zA-Z0-9)])([⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)")

HIERARCHICAL_ID = r"(?<![a-z0-9_.])\d+(?:\.\d+){2,}(?![a-z0-9_]|\.\d)"
LABELLED_ID = re.compile(
    r"(?:\b(?:exercise|problem|chapter|section|sec\.?)|例题|习题|练习|题号|章节|第)"
    r"\s*[:：]?\s*(\d+\.\d+)(?![a-z0-9_]|\.\d)"
)
_NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)"
_MEASURE = re.compile(
    rf"(?<![a-zA-Z0-9_.+-])([+-]?{_NUMBER})[ \t]*"
    r"((?:[pnumkMGμ]?)(?:V|A|W|J|Hz|Pa|N|K|F|Ω|g|m|s|L|mol)(?:/[ms](?:\^?2)?)?|°C|%)"
    r"(?![a-zA-Z0-9_])"
)
_RELATION = re.compile(
    rf"(?<![a-zA-Z0-9_])([a-zA-Z_][a-zA-Z_0-9]*)[ \t]*(==|!=|<=|>=|<|>|=|≤|≥|≠)[ \t]*([+-]?{_NUMBER})(?![a-zA-Z0-9_]|\.\d)"
)
_OPERATORS = {"≤": "<=", "≥": ">=", "≠": "!="}
_NEGATED = re.compile(r"\b(?:not|never|without|no)\s+([a-z]+)\b|(?:不|非|无|没有)([\u3400-\u9fff]{2})")
_SYMBOL_PAIR = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z])\s*(==|!=|<=|>=|[+\-*/=<>≤≥≠×÷])\s*([A-Za-z])(?![A-Za-z0-9_])"
)


def notation(text):
    """Preserve exponent boundaries before NFKC folds x¹ to x1."""
    return unicodedata.normalize("NFKC", _SUPER.sub(r"^\1", text)).replace("−", "-")


def literal_terms(text):
    """Case-sensitive quantities and comparisons. No conversion of units or algebra."""
    values = ["qty:" + number + unit for number, unit in _MEASURE.findall(text)]
    values.extend("rel:" + name + _OPERATORS.get(op, op) + value
                  for name, op, value in _RELATION.findall(text))
    values.extend("pair:" + left + _OPERATORS.get(op, op) + right
                  for left, op, right in _SYMBOL_PAIR.findall(text))
    values.extend("signed:" + n for n in re.findall(
        rf"(?<![A-Za-z0-9_.])([+-]{_NUMBER})(?!\d|\.\d)", text))
    return values


def table_row_conflict(text, query, quantities):
    """Reject a reading found only under a different explicit row label."""
    if not quantities or "\t" not in text:
        return False
    rows = [line.split("\t", 1) for line in text.splitlines() if "\t" in line]
    if len(rows) < 2:
        return False
    for label, _ in rows:
        label = label.strip().casefold()
        if not label or label not in query.casefold():
            continue
        if not re.search(r"(?<![a-z0-9_])" + re.escape(label) + r"(?![a-z0-9_])", query.casefold()):
            continue
        readings = {t for key, cells in rows if key.strip().casefold() == label
                    for t in literal_terms(notation(cells)) if t.startswith("qty:")}
        if readings and readings.isdisjoint(quantities):
            return True
    return False


def numeric_conditions(text):
    # Preserve order, multiplicity and signs across translation. Units remain case sensitive.
    value = notation(text)
    numbers = re.findall(r"[+-]?\d+(?:\.\d+)?", value)
    relations = [(name, _OPERATORS.get(op, op), n) for name, op, n in _RELATION.findall(value)]
    return numbers, literal_terms(value), relations


def negated_words(normalized):
    return {a or b for a, b in _NEGATED.findall(normalized)}
