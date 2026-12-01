import pytest

from backend.services.count_witnesses import counterexample, marked_counts, submitted_count_checks


CAPTION = "Let n be a positive integer. Determine the execution count of the marked statement:"
CASES = "(1) i=1; while(i<n){ @ i++; }\n(2) i=1; do {\n@ i++;\n} while(i<n);"


@pytest.mark.parametrize("layout", ["plain", "line_code", "text_fence", "c_fence"])
def test_page_layout_keeps_the_same_domain_and_marked_statements(layout):
    if layout == "line_code":
        body = "(1) `i=1; while(i<n){ @ i++; }`\n$\\blacklozenge$\n(2) `i=1; do {`\n`@ i++;`\n`} while(i<n);`"
        source = "(4) 1.8(4) " + CAPTION + "\n" + body
    elif layout in ("text_fence", "c_fence"):
        language = layout.split("_")[0]
        source = CAPTION + "\n```" + language + "\n" + CASES + "\n```"
    else:
        source = CAPTION + "\n" + CASES
    results = marked_counts(source)
    assert results == marked_counts(CAPTION + "\n" + CASES)
    assert results["(1)"]["samples"]["1"] == 0
    assert "n=1" in submitted_count_checks("(1) n-1\n(2) n-1", results)["(2)"]["counterexample"]
    assert counterexample("max(1,n-1)", results["(2)"]) is None
    restricted = source.replace("positive integer.", "positive integer and n >= 2.")
    assert "1" not in marked_counts(restricted)["(2)"]["samples"]
    assert "(2)" not in marked_counts(source.replace("positive integer.", "positive integer that is a prime."))


def test_line_code_preserves_domain_comments_and_requires_paired_wrappers():
    source = CAPTION + "\n(1) `i=1; // only when n is prime`\n`do { @ i++; } while(i<n);`\n(2) `i=0; while(i<3){ @ i++; }`"
    assert marked_counts(source) == {"(2)": {"exact": 3}}
    assert not marked_counts(CAPTION + "\n(1) `i=1; while(i<n){ @ i++; }")


def test_unmatched_fence_never_enables_a_parametric_counterexample():
    source = CAPTION + "\n```text\n" + CASES
    assert "(2)" not in marked_counts(source)
