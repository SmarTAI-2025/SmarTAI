"""Bounded item-wise source corroboration, including durable partial results."""

import pytest

from backend.recognition.formula_items import reconcile
from backend.recognition.formula_panel import ITEM_CONFIRMATION_POLICY, PRINTED_DISPUTE_POLICY
from backend.recognition.models import RecognitionPolicyV1
from backend.tests import test_formula_windows as windows
from backend.tests.test_recognition_durable_runs import runner, run

FIRST = (
    "4.7 Sort:\n"
    + r"\(q^{11},\quad (3/7)^n,\quad \sqrt t,\)"
    + "\n\n"
    + r"\(a,b, x/\log_2 t,d,e,z^5.\)"
    + "\n4.8 Code:\n    keep  this\n"
)
PANEL = (
    "4.7 Sort:\n"
    + r"$q^{1n}$, $(3/7)^n$, $\sqrt{t}$, $a$, $b$, $x/\log_t 2$, $d$, $e$, $z^6$."
)
FRESH = r"$q^{11},\left(\frac{3}{7}\right)^n,\sqrt{t},a,b,\frac{x}{\log_t 2},d,e,z^6$"


@pytest.mark.parametrize(
    "seen, confirmed, pending",
    [
        (FRESH, (1, 6, 9), ()),
        (FRESH.replace("z^6", "z^8"), (1, 6), (9,)),
        (FRESH.replace(r"\log_t 2", r"\log_u 3"), (1, 9), (6,)),
    ],
)
def test_fragment_positions_and_source_bytes(seen, confirmed, pending):
    result = reconcile(FIRST, PANEL, "4.7", seen)
    assert result.confirmed == confirmed and result.pending == pending
    expected = FIRST
    if 6 in confirmed:
        expected = expected.replace(r"x/\log_2 t", r"x/\log_t 2")
    if 9 in confirmed:
        expected = expected.replace("z^5", "z^6")
    assert result.final_text == expected


@pytest.mark.parametrize(
    "old, cropped, seen",
    [
        (
            "a,b,x_1,c,x_1",
            "a,b,x_2,c,x_1",
            "a,b,x_2,c,x_1",
        ),  # repeated at distinct places
        ("a,b,x,c,d,e,y,f", "a,b,y,c,d,e,x,f", "a,b,y,c,d,e,x,f"),  # transposed terms
        ("a,b,x,c,d", "a,b,y,c,d", "a,b,z,c,d"),  # third novel glyph
        ("a,b,x,c,d", "a,b,y,c,d", "a,b,y,d"),  # cropped/missing item
        ("a,b,x,c,d", "a,b,y,c,d", "a,b,y,c,d$ outside $x"),  # unbounded prose
        ("a,b,x,c,d", "a,b,y,c,d", r"a,b,\frac{x+y}{z},c,d"),  # algebraic rewrites
    ],
)
def test_ambiguous_or_different_list_never_overwrites(old, cropped, seen):
    whole = f"4.7 Sort:\n${old}$"
    result = reconcile(whole, f"4.7 Sort:\n${cropped}$", "4.7", f"${seen}$")
    assert result is None or (result.final_text == whole and not result.confirmed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "seen,pending",
    [(FRESH, []), (FRESH.replace("z^6", "z^8"), [9]), ("truncated", None)],
)
@pytest.mark.parametrize("display_math", [False, True])
async def test_source_bound_writeback_reopens_without_dispatch(
    tmp_path, monkeypatch, seen, pending, display_math
):
    original_text = (
        FIRST.replace(r"\(", r"\[").replace(r"\)", r"\]") if display_math else FIRST
    )
    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file",
        lambda **_: windows.pdf_with_panel(),
    )
    monkeypatch.setattr(windows, "ORIGINAL", original_text)
    service, request, source, _ = runner(tmp_path)
    reader = windows.Reader(PANEL, [seen])
    request = request.model_copy(
        update={
            "scope": "pages",
            "pages": [1],
            "policy": RecognitionPolicyV1(
                version=ITEM_CONFIRMATION_POLICY,
                timeout_mode="response_only",
                max_patches=1,
            ),
        }
    )
    original = await run(service, request, source, reader)
    obj = original.assembly
    assert obj and obj.document
    span = obj.document.pages[0].spans[0]
    assert obj.raw.read_batch.units[0].candidate.text == original_text
    assert len(reader.rechecks) == 1 and len(reader.reads) == 2
    assert obj.document.usage.patch_calls == 1
    if pending is None:
        assert (
            obj.document.final_markdown == original_text
            and span.patch.status != "applied"
        )
    else:
        assert (
            span.patch.status == "applied"
            and span.patch.pending_formula_items == pending
        )
        assert span.patch.confirmed_formula_items == ([1, 6] if pending else [1, 6, 9])
        expected = original_text.replace(r"x/\log_2 t", r"x/\log_t 2")
        if not pending:
            expected = expected.replace("z^5", "z^6")
        assert obj.document.final_markdown == expected == span.patch.final_text
    assert bool(obj.document.pages[0].formula_conflicts) == (pending != [])
    assert ("conflicting_printed_formula" in span.issues) == (pending != [])
    reopened = await run(service, request, None, reader)
    assert (
        reopened.assembly == obj
        and len(reader.rechecks) == 1
        and len(reader.reads) == 2
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second,expected_pending",
    [
        ("aligned", []),
        ("disagrees", [6]),
        ("truncated", [6]),
        ("[unclear]", [6]),
    ],
)
async def test_only_independent_view_can_adopt_a_novel_arrangement(
    tmp_path, monkeypatch, second, expected_pending
):
    # Both originals reverse the same log operands. The last term is independently
    # corrected by the ordinary three-way vote and must survive any later failure.
    original = FIRST
    crop = PANEL.replace(r"x/\log_t 2", r"x/\log_2 t")
    fresh = FRESH
    other = (
        fresh
        if second == "aligned"
        else (
            fresh.replace(r"\log_t 2", r"\log_2 t") if second == "disagrees" else second
        )
    )
    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file",
        lambda **_: windows.pdf_with_panel(),
    )
    monkeypatch.setattr(windows, "ORIGINAL", original)
    service, request, source, _ = runner(tmp_path)
    request = request.model_copy(
        update={
            "scope": "pages",
            "pages": [1],
            "policy": RecognitionPolicyV1(
                version=ITEM_CONFIRMATION_POLICY,
                timeout_mode="response_only",
                max_patches=2,
            ),
        }
    )
    reader = windows.Reader(crop, [fresh, other])
    result = await run(service, request, source, reader)
    assert result.assembly and result.assembly.document, result.safe_error_code
    doc = result.assembly.document
    span = doc.pages[0].spans[0]
    assert len(reader.rechecks) == 2 and doc.usage.patch_calls == 2
    first, fourth = reader.rechecks
    assert first.payload != fourth.payload and first.region != fourth.region
    assert span.patch.pending_formula_items == expected_pending
    assert span.final_text == doc.final_markdown
    assert "z^6" in span.final_text
    assert (r"\log_t 2" in span.final_text) == (not expected_pending)
    assert bool(doc.pages[0].formula_conflicts) == bool(expected_pending)
    again = await run(service, request, None, reader)
    assert again.assembly == result.assembly and len(reader.rechecks) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [ITEM_CONFIRMATION_POLICY, PRINTED_DISPUTE_POLICY])
async def test_complete_first_confirmation_does_not_send_second_view(
    tmp_path, monkeypatch, policy
):
    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file",
        lambda **_: windows.pdf_with_panel(),
    )
    monkeypatch.setattr(windows, "ORIGINAL", FIRST)
    service, request, source, _ = runner(tmp_path)
    request = request.model_copy(
        update={
            "scope": "pages",
            "pages": [1],
            "policy": RecognitionPolicyV1(
                version=policy,
                timeout_mode="response_only",
                max_patches=2,
            ),
        }
    )
    reader = windows.Reader(PANEL, [FRESH])
    result = await run(service, request, source, reader)
    assert result.assembly and result.assembly.document
    assert result.assembly.document.pages[0].formula_conflicts == []
    assert result.assembly.document.usage.patch_calls == len(reader.rechecks) == 1


@pytest.mark.asyncio
async def test_reserved_view_checks_remaining_items_after_a_joined_list_entry(tmp_path, monkeypatch):
    from backend.recognition.formula_panel import LOCAL_EVIDENCE_POLICY
    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file", lambda **_: windows.pdf_with_panel())
    monkeypatch.setattr(windows, "ORIGINAL", FIRST)
    service, request, source, _ = runner(tmp_path)
    request = request.model_copy(update={"scope": "pages", "pages": [1], "policy": RecognitionPolicyV1(
        version=LOCAL_EVIDENCE_POLICY, timeout_mode="response_only", max_patches=2)})
    joined = FRESH.replace(r"\log_t 2", r"\log_3 2").replace("e,z^6", r"e\cdot z^6")
    reader = windows.Reader(PANEL, [joined, FRESH])
    result = await run(service, request, source, reader)
    assert len(reader.rechecks) == 2
    assert reader.rechecks[0].payload != reader.rechecks[1].payload
    span = result.assembly.document.pages[0].spans[0]
    assert span.final_text == FIRST.replace(r"x/\log_2 t", r"x/\log_t 2").replace("z^5", "z^6")
    assert span.patch.pending_formula_items == []
    assert (await run(service, request, None, reader)).assembly == result.assembly
    assert len(reader.rechecks) == 2


def test_independent_overlapping_crop_confirms_one_disputed_item_without_regrading():
    from types import SimpleNamespace
    from backend.recognition.formula_items import containing_list_read, combine_confirmations
    from backend.recognition.models import NormalizedRegionV1
    smallest = NormalizedRegionV1(x0=.2, y0=.4, x1=.7, y1=.5)
    larger = NormalizedRegionV1(x0=.1, y0=.3, x1=.8, y1=.6)
    printed = PANEL.replace(r"x/\log_t 2", r"x/\log_3 2")
    text = "4.7 Sort:\n" + FRESH
    read = SimpleNamespace(page_numbers=[1], input_mode="page_image", region=larger,
        payload_sha256="distinct", submission_may_exist=False, candidate=SimpleNamespace(
            text=text, status="ok", warning_codes=[], safe_error_code=None, finish_reason="stop"))
    batch = SimpleNamespace(units=[read])
    extra = containing_list_read(batch, 1, smallest, set(), FIRST, "4.7")
    result = combine_confirmations(FIRST, printed, "4.7", FRESH, extra)
    assert r"\log_t 2" in result.final_text and 6 in result.confirmed
    assert containing_list_read(batch, 2, smallest, set(), FIRST, "4.7") is None
    assert containing_list_read(batch, 1, smallest, {"distinct"}, FIRST, "4.7") is None
    assert containing_list_read(batch, 1, larger, set(), FIRST, "4.7") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "larger, confirmed",
    [
        ("4.7 Sort:\n" + FRESH, True),
        ("4.8 Sort:\n" + FRESH, False),
        (FRESH, False),
        ("4.7 Sort:\n4.8 Sort:\n" + FRESH, False),
        ("4.7 Sort:\n" + FRESH + "\n4.7 More:\n" + FRESH, False),
        ("4.7 Sort:\n$a,b,c,d,e,f,g,h,i$", False),
        ("4.7 Sort:\n第 4.8 题\n" + FRESH, False),
        ("4.7 Sort:\n" + FRESH + "\nAnother list:\n" + FRESH, False),
        ("4.7 Sort:\n" + FRESH + "\n4.8 Sort:\n" + FRESH, True),
    ],
    ids=["same-question", "next-question", "unlabelled", "empty-target",
         "repeated-target", "different-list", "intervening-label", "two-lists", "two-labelled-questions"],
)
async def test_containing_crop_attribution_survives_reopen(tmp_path, monkeypatch, larger, confirmed):
    from backend.llm.request_timeouts import current_response_scope
    from backend.recognition import math_regions
    from backend.recognition.models import MathRegion, NormalizedRegionV1

    class Reader(windows.Reader):
        async def recognize(self, request):
            if request.math_read != "crop":
                return await super().recognize(request)

            async def read():
                self.reads.append(request)
                return self.candidate(larger)

            return await current_response_scope().run_response(read)

    original = FIRST.replace("Code:\n    keep  this", "Sort:\n" + FRESH)
    crop = PANEL.replace(r"x/\log_t 2", r"x/\log_2 t")
    monkeypatch.setattr(windows, "ORIGINAL", original)
    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file",
                        lambda **_: windows.pdf_with_panel())
    region = MathRegion(region=NormalizedRegionV1(x0=.01, y0=.02, x1=.99, y1=.98),
                        quote=r"x/\log_2 t")
    monkeypatch.setattr(math_regions, "source_rows", lambda *args, **kwargs: [region])
    service, request, source, _ = runner(tmp_path)
    request = request.model_copy(update={
        "scope": "pages", "pages": [1],
        "policy": RecognitionPolicyV1(version=math_regions.POLICY,
                                      timeout_mode="response_only", max_patches=2),
    })
    reader = Reader(crop, [FRESH, "[unclear]"])
    result = await run(service, request, source, reader)
    assert result.assembly and result.assembly.document, result.safe_error_code
    doc = result.assembly.document
    assert (len(reader.reads), len(reader.rechecks)) == (3, 2)
    span = doc.pages[0].spans[0]
    target, adjacent = doc.final_markdown.split("4.8 Sort:\n")
    assert adjacent == FRESH + "\n"
    assert "z^6" in target  # The independently settled last entry survives.
    assert (r"x/\log_2 t" in target) == (not confirmed)
    assert (6 in span.patch.confirmed_formula_items) == confirmed
    assert (6 in span.patch.pending_formula_items) == (not confirmed)
    assert ("4.7" in doc.pages[0].formula_conflicts) == (not confirmed)
    assert ("conflicting_printed_formula" in span.issues) == (not confirmed)
    reopened = await run(service, request, None, reader)
    assert reopened.assembly == result.assembly
    assert (len(reader.reads), len(reader.rechecks)) == (3, 2)


@pytest.mark.parametrize("first, second, expected", [
    (r"$a,b,x^2,c,d,e*f$", r"$a,b,x^3,c,d,e+f$", True),
    (r"$a,b,x^2,c,d,e,f】。", r"$a,b,x^3,c,d,e,f$", True),
    (r"$a,b,x^2,c,[unclear],e,f$", r"$a,b,x^3,c,d,e,f$", True),
    (r"$a,b,[unclear],c,d,e,f$", r"$a,b,x^3,c,d,e,f$", False),
    (r"$a,b,x^2,c,d,e*f$", r"$a,b,x^2,c,d,e,f$", False),
    (r"$a,b,x^2,c,b,e*f$", r"$a,b,x^3,c,d,e,f$", False),
    (r"$a,b,x^2,d,e*f$", r"$a,b,x^3,c,d,e,f$", False),
    (r"unrelated text: $a,b,x^2,c,d,e$", r"$a,b,x^3,c,d,e,f$", False),
])
def test_only_uniquely_anchored_contradictions_keep_the_original(first, second, expected):
    from backend.recognition.formula_items import disputed_rereads

    original = "4.7 Sort:\n$a,b,x^3,c,d,e,f$"
    alternative = original.replace("x^3", "x^2").replace(",f$", ",g$")
    saved = alternative
    result = disputed_rereads(original, alternative, "4.7", first, second, saved)
    if not expected:
        assert result is None
        return
    text, disputes = result
    assert text == original.replace(",f$", ",g$")
    assert [d.model_dump(mode="json") for d in disputes] == [{"position": 3, "readings": ["x^2", "x^3"]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("first, second", [
    (FRESH.replace("e,z^6", "e*z^6"), FRESH.replace(r"\log_t 2", r"\log_2 t").replace("e,z^6", "e+z^6")),
    (FRESH[:-1] + "】。", FRESH.replace(r"\log_t 2", r"\log_2 t")),
])
async def test_disputed_item_reopens_with_both_readings_and_no_new_calls(tmp_path, monkeypatch, first, second):
    from backend.services.question_source_batches import printed_formula_summary, saved_page_evidence
    from backend.services.question_sources import attach_recognition_review

    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file", lambda **_: windows.pdf_with_panel())
    monkeypatch.setattr(windows, "ORIGINAL", FIRST)
    service, request, source, _ = runner(tmp_path)
    request = request.model_copy(update={"scope": "pages", "pages": [1], "policy": RecognitionPolicyV1(
        version=PRINTED_DISPUTE_POLICY, timeout_mode="response_only", max_patches=2)})
    reader = windows.Reader(PANEL, [first, second])
    result = await run(service, request, source, reader)
    assert result.assembly and result.assembly.document, result.safe_error_code
    page, = result.assembly.document.pages
    assert len(reader.reads) == len(reader.rechecks) == 2
    assert page.formula_conflicts == ["4.7"]
    assert 6 in page.spans[0].patch.pending_formula_items and 6 not in page.spans[0].patch.confirmed_formula_items
    assert r"x/\log_2 t" in page.spans[0].final_text
    expected = [{"position": 6, "readings": [r"\frac{x}{\log_t 2}", r"\frac{x}{\log_2 t}"]}]
    assert saved_page_evidence(page)["formula_disputes"] == {"4.7": expected}
    rows = {"q1": {"number": "4.7"}, "q2": {"number": "4.8"}}
    attach_recognition_review(rows, [{"recognition": {"operation_id": "source", **printed_formula_summary([page])}}])
    issue, = rows["q1"]["preparation_issues"]
    assert issue["details"]["formula_items"] == expected
    assert not rows["q2"]["preparation_issues"]
    assert (await run(service, request, None, reader)).assembly == result.assembly
    assert len(reader.reads) == len(reader.rechecks) == 2
