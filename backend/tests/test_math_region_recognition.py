"""Synthetic source math, with independent whole-page and localized transcriptions."""

from io import BytesIO

import pymupdf
import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError

from backend.llm.request_timeouts import current_response_scope
from backend.recognition import math_regions as regions
from backend.recognition.models import RecognitionCandidateV1, RecognitionPolicyV1
from backend.skills.recognition_reader import faithful_repair_prompt
from backend.tests.test_formula_windows import Reader
from backend.tests.test_recognition_durable_runs import runner, run


@pytest.mark.parametrize(
    "original,local",
    [
        (r"p+v_i^3=q", r"p+v_j^3=q"),
        (r"L=\sum_{b=1}^{m} f(b)", r"L=\sum_{b=0}^{m} f(b)"),
        (r"U=\int_2^5 t\,dt", r"U=\int_3^5 t\,dt"),
        (r"z=\frac{4}{7}+s", r"z=\frac{7}{4}+s"),
        (
            r"M=\begin{pmatrix}a&b\\c&d\end{pmatrix}",
            r"M=\begin{pmatrix}a&e\\c&d\end{pmatrix}",
        ),
        (r"h+(q^{7}-j)=0", r"h+(q!-j)=0"),
        (r"k+u^2=t", r"k-u^2=t"),
    ],
)
def test_grounded_math_changes_in_any_notation(original, local):
    page = f"Outside. ${original}$ Then $1+1=3$."
    reading = rf"\[{local}\]"
    assert regions.confirmed(page, original, reading, reading) == page.replace(
        original, local
    )


def test_changed_ink_beside_a_deletion_preserves_the_original_deletion():
    quote = r"p+q^{\log_j 4}<\text{[crossed-out: x]} q^u"
    local = r"$p+q!<\cancel{7}\,q^u$"
    assert (
        regions.confirmed("$" + quote + "$", quote, local, local)
        == "$" + quote.replace(r"^{\log_j 4}", "!") + "$"
    )


@pytest.mark.parametrize(
    "quote,first,second",
    [
        ("a+b+c", "$a-b+c$", "$a=b+c$"),
        ("a+b+c", "$a-b+c$", "$a[unclear]c$"),
        ("a+b+c", "$a+b$", "$a+b$"),
        ("a+b+c", "$a+b+c+d$", "$a+b+c+d$"),
        ("x,y,z", "$x y z$", "$x y z$"),
        (r"a+\text{two words}+b", r"$a+\text{twowords}+b$", r"$a+\text{twowords}+b$"),
        ("a+b+c", r"$a+\input{x}+c$", r"$a+\input{x}+c$"),
        ("x^{a}=z", "$x^a=z$", "$x^a=z$"),
    ],
)
def test_unsettled_or_layout_only_readings_cannot_change_math(quote, first, second):
    assert regions.confirmed("$" + quote + "$", quote, first, second) is None


MATH = r"z+u^{9}+t=\cancel{x}v"
ORIGINAL = f"Evidence\n${MATH}$\n$1+1=3$"
LOCAL = "$" + MATH.replace("^{9}", "!") + "$"


def synthetic_source(pdf):
    im = Image.new("RGB", (420, 160), "white")
    draw = ImageDraw.Draw(im)
    for y, line in [(8, "Evidence"), (56, "z+u!+t=x v"), (110, "1+1=3")]:
        draw.text((40, y), line, fill="black", font_size=20)
    out = BytesIO()
    im.save(out, format="PNG")
    if not pdf:
        return out.getvalue(), "image/png"
    with pymupdf.open() as doc:
        page = doc.new_page(width=210, height=80)
        page.insert_image(page.rect, stream=out.getvalue())
        return doc.tobytes(), "application/pdf"


class IndexedReader(Reader):
    def __init__(self, hint, local, confirm):
        super().__init__(local, [confirm])
        self.hint = hint

    async def recognize(self, request):
        async def read():
            self.reads.append(request)
            if request.math_read is None:
                return self.candidate(
                    ORIGINAL if self.hint else ORIGINAL.replace(r"\cancel{x}", "")
                )
            assert request.math_read == "crop"
            return self.candidate(self.panel)

        return await current_response_scope().run_response(read)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pdf,purpose,hint,local,confirm,reads,patches,changed,unresolved",
    [
        (True, "problems", True, LOCAL, LOCAL, 2, 1, True, False),
        (True, "submissions", True, LOCAL, LOCAL, 2, 1, True, False),
        (False, "submissions", True, LOCAL, LOCAL, 2, 1, True, False),
        (False, "problems", True, LOCAL, "[unclear]", 2, 1, False, True),
        (True, "submissions", True, LOCAL, "truncated", 2, 1, False, True),
        (False, "problems", False, "", "", 1, 0, False, False),
        (False, "submissions", True, "$" + MATH + "$", "", 2, 0, False, False),
        (True, "problems", True, LOCAL, "$" + MATH + "$", 2, 1, False, False),
    ],
)
async def test_shared_durable_route(
    tmp_path,
    monkeypatch,
    pdf,
    purpose,
    hint,
    local,
    confirm,
    reads,
    patches,
    changed,
    unresolved,
):
    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file",
        lambda **_: synthetic_source(pdf),
    )
    service, request, data, _ = runner(tmp_path)
    request = request.model_copy(
        update={
            "purpose": purpose,
            "scope": "pages",
            "pages": [1],
            "policy": RecognitionPolicyV1(
                version=regions.POLICY, force_visual=True, timeout_mode="response_only"
            ),
        }
    )
    reader = IndexedReader(hint, local, confirm)
    result = await run(service, request, data, reader)
    assert result.assembly and result.assembly.document, result.safe_error_code
    doc = result.assembly.document
    primary = ORIGINAL if hint else ORIGINAL.replace(r"\cancel{x}", "")
    assert doc.final_markdown == (primary.replace("^{9}", "!") if changed else primary)
    assert doc.usage.initial_calls == len(reader.reads) == reads
    assert doc.usage.patch_calls == len(reader.rechecks) == patches
    assert ("formula_region_conflict" in doc.pages[0].spans[0].issues) == unresolved
    assert result.assembly.raw.read_batch.units[0].candidate.text == primary
    if patches:
        (repair,) = reader.rechecks
        assert (
            repair.payload == reader.reads[-1].payload
            and repair.payload != reader.reads[0].payload
        )
        assert faithful_repair_prompt(repair) == regions.CROP_PROMPT
        assert MATH not in regions.CROP_PROMPT and LOCAL not in regions.CROP_PROMPT
        invalid = result.assembly.raw.read_batch.model_dump()
        invalid["units"][0]["candidate"]["math_regions"] = []
        with pytest.raises(ValidationError):
            type(result.assembly.raw.read_batch).model_validate(invalid)
    if changed:
        again = await run(service, request, None, reader)
        assert (
            again.assembly == result.assembly
            and len(reader.reads) == reads
            and len(reader.rechecks) == patches
        )


def test_native_formula_disagreement_and_surrounding_prose():
    original = "Evidence\n$P(b)=7b^4+5$\n$1+1=3$"
    native = original.replace("b^4", "b^2")
    image, _ = synthetic_source(False)
    (hint,) = regions.source_rows(image, original, native)
    assert hint.quote == "P(b)=7b^4+5"
    assert not regions.source_rows(
        image, original, native.replace("Evidence", "Another problem")
    )
    assert not regions.source_rows(image, original, original)


def test_unique_attribution_and_latex_lexing():
    original = r"f(r)=\cancel{q}+7r^3-4"
    a = r"$f(r)=\cancel{s}+7r^{2}-4$"
    b = r"$f(r)=\cancel{t}+7r^2-4$"
    assert (
        regions.confirmed("$" + original + "$", original, a, b)
        == "$" + original.replace("r^3", "r^2") + "$"
    )
    assert not regions.confirmed("$" + original + "$", original, a, "I think " + b)
    assert not regions.confirmed("$" + original + "$ and " + b, original, a, b)
    assert regions.attributed_quote("Code only `$" + original + "$`", a) is None


@pytest.mark.asyncio
async def test_existing_independent_pdf_panel_confirms_nonlist(tmp_path, monkeypatch):
    from backend.tests.test_formula_windows import pdf_with_panel

    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file",
        lambda **_: pdf_with_panel(),
    )
    service, request, source, _ = runner(tmp_path)
    request = request.model_copy(
        update={
            "scope": "pages",
            "pages": [1],
            "policy": RecognitionPolicyV1(
                version=regions.POLICY, timeout_mode="response_only"
            ),
        }
    )
    page = "4.7 Solve\n$R(x)=3x^4+7$\n4.8 Answer\n$1+1=3$"
    panel = "4.7 Solve\n$R(x)=3x^2+7$"
    reader = Reader(panel, ["$R(x)=3x^2+7$"])

    async def initial(req):
        async def message():
            reader.reads.append(req)
            return reader.candidate(page if len(reader.reads) == 1 else panel)

        return await current_response_scope().run_response(message)

    reader.recognize = initial
    result = await run(service, request, source, reader)
    assert result.assembly.document.final_markdown == page.replace("x^4", "x^2")
    assert len(reader.reads) == 2 and len(reader.rechecks) == 1
    assert reader.rechecks[0].payload == reader.reads[1].payload


@pytest.mark.asyncio
async def test_window_admission_can_decline_a_crop_and_still_deliver_the_page(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file",
        lambda **_: synthetic_source(True),
    )
    service, req, source, _ = runner(tmp_path)
    req = req.model_copy(
        update={
            "scope": "pages",
            "pages": [1],
            "policy": RecognitionPolicyV1(
                version=regions.POLICY, force_visual=True, timeout_mode="response_only"
            ),
        }
    )
    reader = IndexedReader(True, LOCAL, LOCAL)
    reservations = []

    async def exhausted(kind):
        reservations.append(kind)
        return False

    result = await service.run(
        req,
        source,
        engine=reader,
        prompt_version="faithful-reader-v1",
        authorized_owner_id=req.source.owner_id,
        repair_admission=exhausted,
    )
    assert len(reservations) == 1 and reservations[0].startswith("math_region:p1:")
    assert result.assembly.document.final_markdown == ORIGINAL
    assert len(reader.reads) == 1 and not reader.rechecks


def test_unclear_operand_requires_readable_matching_neighbors_in_both_crops():
    source = "Work: $T=5x+[unclear]-v$"
    quote = "T=5x+[unclear]-v"
    new = "$T=5x+3-v$"
    assert regions.confirmed(source, quote, new, new) == "Work: $T=5x+3-v$"
    assert regions.confirmed(source, quote, new, "$T=5x+4-v$") is None


@pytest.mark.parametrize("edge", ["start", "end"])
def test_opaque_edge_only_narrows_with_a_distinct_mark_and_operator_context(edge):
    import numpy as np

    left = r"\cancel{d} + " if edge == "start" else ""
    right = r" + \cancel{d}" if edge == "end" else ""
    expr = left + " + ".join(r"(w_{" + str(k) + "})^p" for k in range(8)) + right
    atoms = regions.tokens(expr)
    mark = next(i for i, t in enumerate(atoms) if t.key == "<opaque>")
    center = max(20, min(479, round(500 * mark / len(atoms))))
    row = np.zeros((30, 500), dtype=bool)
    for x in range(7, 495, 12):
        row[13:16, x : x + 3] = True
    assert regions.readable_context(row, 0, 500, expr, atoms) == (0, 500, expr)
    row[5:25, center - 8 : center + 8] = True
    x0, x1, quote = regions.readable_context(row, 0, 500, expr, atoms)
    assert 0 <= x0 < x1 <= 500 and (x0, x1) != (0, 500)
    assert (
        quote in expr
        and "cancel" not in quote
        and quote.startswith("+")
        and quote.endswith("+")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose,pdf,pending,fail_primary", [
    ("problems", True, True, False),
    ("submissions", False, True, False),
    ("submissions", True, False, False),
    ("problems", False, False, False),
    ("problems", True, True, True),
    ("submissions", False, False, True),
])
async def test_formula_crop_failure_keeps_complete_source(tmp_path, monkeypatch, purpose, pdf, pending, fail_primary):
    from backend.domain.errors import RecognitionError
    from backend.services.question_source_batches import read_with_truncation_recovery

    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file", lambda **_: synthetic_source(pdf))
    service, req, source, _ = runner(tmp_path)
    req = req.model_copy(update={"purpose": purpose, "scope": "pages", "pages": [1],
        "policy": RecognitionPolicyV1(version=regions.POLICY, force_visual=True, timeout_mode="response_only")})
    reader = IndexedReader(True, LOCAL, LOCAL)
    normal = reader.recognize

    async def read(unit):
        is_primary = unit.math_read != "crop"
        if is_primary != fail_primary:
            return await normal(unit)

        async def failed():
            reader.reads.append(unit)
            if pending:
                raise RecognitionError("provider_upstream_unavailable", submission_may_exist=True)
            return RecognitionCandidateV1(kind="vision", status="error", provider_route_id=reader.capabilities.route_id,
                                          safe_error_code="provider_content_blocked", finish_reason="refused",
                                          input_tokens=6, output_tokens=1)

        return await current_response_scope().run_response(failed)

    reader.recognize = read
    opts = dict(engine=reader, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    result = await read_with_truncation_recovery(service, req, source, **opts)
    code = "provider_submit_uncertain" if pending else "provider_content_blocked"
    if fail_primary:
        assert result.status == "needs_review" and result.safe_error_code == code
        assert len(reader.reads) == 1 and not result.assembly.document.coverage.complete
        return

    assert result.status == "completed" and result.safe_error_code is None
    assert result.assembly.document.final_markdown == ORIGINAL
    assert "optional_formula_read_unavailable" in result.assembly.document.warning_codes
    row = service.repository.get_operation(result.operation_id, owner_id=req.source.owner_id)
    last = row.checkpoint["calls"][-1]
    assert last["math_crop"] and last["state"] == ("pending" if pending else "stored")
    if pending:
        assert row.terminal_summary["error_code"] == code
        assert not result.operation_usage.usage_complete
    elif pdf:
        # Reopen a receipt written by a version that promoted a settled crop failure to a source error.
        from backend.db.session import session_scope
        from backend.db.workflow_repository import WorkflowOperationRecord

        with session_scope() as db:
            prior = db.get(WorkflowOperationRecord, result.operation_id)
            prior.status = "needs_review"
            prior.terminal_summary = {**prior.terminal_summary, "error_code": code}
    for key in (None, "retry-another-page"):
        saved = await read_with_truncation_recovery(service, req, source, retry_key=key, **opts)
        assert saved.operation_id == result.operation_id and saved.status == "already_done"
        assert saved.current_usage.total_calls == 0 and saved.assembly.document == result.assembly.document
    assert len(reader.reads) == 2 and not reader.rechecks


def test_script_suspicion_selects_a_crop_and_writes_only_a_corroborated_read():
    source = r"a^k(b^{-1})^k=a^{k-1}a b^{-1}(b^{-1})^{k-1}=a^k(b^{-1})^{k-1}"
    fixed = source.replace("=a^k(", "=a^{k-1}(")
    text = "Heading\n$" + source + "$\nNext"
    image, _ = synthetic_source(False)
    assert not regions.source_rows(image, text, verify_suspects=False)
    hint, = regions.source_rows(image, text)
    assert hint.quote == source
    crop = r"\[\begin{aligned}&\text{then }" + fixed + r"\\ &p=q\end{aligned}\]"
    assert regions.confirmed(text, source, crop, "$" + fixed + "$") == text.replace(source, fixed)
    assert regions.confirmed(text, source, crop, "$" + source + "$") == text


@pytest.mark.asyncio
async def test_unsent_optional_formula_crop_preserves_page_and_recovers_old_receipt(tmp_path, monkeypatch):
    from backend.domain.errors import RecognitionError
    from backend.services.question_source_batches import read_with_truncation_recovery
    from backend.services.submission_page_recovery import completed_submission_pages

    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file", lambda **_: synthetic_source(True))
    service, req, pdf, _ = runner(tmp_path)
    req = req.model_copy(update={
        "source": req.source.model_copy(update={"scope": "submission_source"}),
        "purpose": "submissions", "scope": "pages", "pages": [1],
        "policy": RecognitionPolicyV1(version=regions.POLICY, force_visual=True, timeout_mode="response_only"),
    })
    reader = IndexedReader(True, LOCAL, LOCAL)
    normal_read = reader.recognize
    async def read(unit):
        if unit.math_read == "crop":
            raise RecognitionError("provider_vision_not_supported")  # before the send boundary
        return await normal_read(unit)
    reader.recognize = read
    opts = dict(engine=reader, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    result = await read_with_truncation_recovery(service, req, pdf, **opts)
    assert result.status == "completed" and result.safe_error_code is None
    assert result.assembly.document.final_markdown == ORIGINAL and len(reader.reads) == 1
    assert result.assembly.raw.read_batch.unprocessed_regions
    from backend.recognition.fusion import only_optional_formula_regions_pending
    repair = result.assembly.repair_execution
    different_failure = result.assembly.model_copy(update={
        "repair_execution": repair.model_copy(update={"stop_codes": ["repair_initial_persistence_failed"]}),
    })
    assert not only_optional_formula_regions_pending(different_failure)
    row = service.repository.get_operation(result.operation_id, owner_id=req.source.owner_id)
    old = row  # detached historical row
    old.status = "needs_review"
    old.terminal_summary = dict(row.terminal_summary, error_code="provider_vision_not_supported")
    monkeypatch.setattr(service.repository, "get_operation", lambda *a, **kw: old)
    prior = [(row.id, req.source.stored_file_id)]
    restored = await completed_submission_pages(service.store.storage, req, prior, [1])
    assert restored[1].current_usage.total_calls == 0
    old.checkpoint = {**row.checkpoint, "final_artifact_id": None}
    old.terminal_summary = {"error_code": "recognition_timeout"}
    old.artifact_refs = [c["artifact_id"] for c in old.checkpoint["calls"]]
    restored = await completed_submission_pages(service.store.storage, req, prior, [1])
    assert restored[1].assembly.document.final_markdown == ORIGINAL
    old.checkpoint = {**old.checkpoint, "calls": [{**old.checkpoint["calls"][0], "artifact_id": "other-call"}]}
    assert not await completed_submission_pages(service.store.storage, req, prior, [1])


@pytest.mark.asyncio
async def test_final_save_timeout_reassembles_from_stored_calls_without_new_model_reads(tmp_path, monkeypatch):
    from backend.domain.errors import RecognitionError
    from backend.services.question_source_batches import read_with_truncation_recovery
    from backend.services.recognition_results import RecognitionResultService

    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file", lambda **_: synthetic_source(True))
    service, req, data, _ = runner(tmp_path)
    req = req.model_copy(update={
        "source": req.source.model_copy(update={"scope": "submission_source"}),
        "purpose": "submissions", "scope": "pages", "pages": [1],
        "policy": RecognitionPolicyV1(version=regions.POLICY, force_visual=True, timeout_mode="response_only"),
    })
    reader = IndexedReader(True, "$" + MATH + "$", "")
    options = dict(engine=reader, prompt_version="faithful-reader-v1", authorized_owner_id=req.source.owner_id)
    async def fail_before_final_write(self, assembly, *, timeout_seconds, retry_local):
        assert timeout_seconds is None and retry_local
        raise RecognitionError("recognition_result_save_timeout")

    with monkeypatch.context() as failure:
        failure.setattr(RecognitionResultService, "record", fail_before_final_write)
        first = await read_with_truncation_recovery(service, req, data, **options)
    assert first.safe_error_code == "recognition_result_save_timeout"
    assert len(reader.reads) == 2 and not reader.rechecks
    row = service.repository.get_operation(first.operation_id, owner_id=req.source.owner_id)
    assert not row.terminal_summary.get("final_artifact_id")
    assert all(c["state"] == "stored" for c in row.checkpoint["calls"])

    recovered = await read_with_truncation_recovery(service, req, data, retry_key="continuation:1", **options)
    assert recovered.status == "completed" and recovered.safe_error_code is None
    assert recovered.assembly.document.final_markdown == first.assembly.document.final_markdown
    assert recovered.current_usage.total_calls == 0
    assert len(reader.reads) == 2 and not reader.rechecks
