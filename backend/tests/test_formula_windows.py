"""Small synthetic scans; the OCR fixtures supply transcriptions independently."""

from io import BytesIO

from PIL import Image, ImageDraw
import pymupdf
import pytest
from pydantic import ValidationError

from backend.llm.request_timeouts import current_response_scope
from backend.recognition.formula_panel import PRINTED_FORMULA_POLICY
from backend.recognition.models import NormalizedRegionV1, RecognitionPolicyV1
from backend.recognition import submission_fraction
from backend.skills.recognition_reader import faithful_repair_prompt
from backend.tests.test_recognition_agent import Engine
from backend.tests.test_recognition_durable_runs import runner, run

ORIGINAL = "4.7 Compare:\n$a,b,v_i^2,c,d$\n4.8 Code:\n    keep  this\n"
PANEL = "4.7 Compare:\n$a,b,v_2^2,c,d$"
LOCAL = "$b,v_2^i,c$"


def pdf_with_panel():
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=640)
        for box, background in [
            ((25, 20, 350, 260), "gray"),
            ((25, 290, 350, 330), "white"),
        ]:
            image = Image.new("RGB", (600, 80), background)
            if background == "white":
                draw = ImageDraw.Draw(image)
                draw.text((16, 2), "Compare", fill="black", font_size=18)
                for index, term in enumerate(["a,", "b,", "v,", "c,", "d"]):
                    draw.text((16 + index * 116, 36), term, fill="black", font_size=22)
            out = BytesIO()
            image.save(out, format="PNG")
            page.insert_image(box, stream=out.getvalue(), keep_proportion=False)
        return doc.tobytes(), "application/pdf"


class Reader(Engine):
    def __init__(self, panel, replies):
        super().__init__()
        self.caps = self.caps.model_copy(
            update={"semantic_repair": True, "response_recheck": True}
        )
        self.panel = panel
        self.replies = replies
        self.rechecks = []

    async def recognize(self, request):
        async def read():
            self.reads.append(request)
            return self.candidate(
                ORIGINAL if request.region == NormalizedRegionV1() else self.panel
            )

        return await current_response_scope().run_response(read)

    async def repair(self, request):
        async def read():
            self.rechecks.append(request)
            prompt = faithful_repair_prompt(request)
            assert "v_i" not in prompt and "keep  this" not in prompt
            reply = self.replies[len(self.rechecks) - 1]
            if reply == "truncated":
                return self.candidate(LOCAL).model_copy(
                    update={"finish_reason": "length"}
                )
            return self.candidate(reply)

        return await current_response_scope().run_response(read)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies, panel, allowance, roles, expected, conflict",
    [
        (
            [LOCAL, LOCAL],
            PANEL,
            2,
            ["focus", "confirm"],
            ORIGINAL.replace("v_i^2", "v_2^i"),
            False,
        ),
        (["$b,v_i^2,c$"] * 2, PANEL, 2, ["focus", "confirm"], ORIGINAL, False),
        ([LOCAL, "$b,v_i^2,c$"], PANEL, 2, ["focus", "confirm"], ORIGINAL, True),
        ([LOCAL, "truncated"], PANEL, 2, ["focus", "confirm"], ORIGINAL, True),
        ([LOCAL, "[unclear]"], PANEL, 2, ["focus", "confirm"], ORIGINAL, True),
        (["[unclear]"], PANEL, 2, ["focus"], ORIGINAL, True),
        (["$a,v_2^i,c$"], PANEL, 2, ["focus"], ORIGINAL, True),
        (["$b,v_2^i,d,c$"], PANEL, 2, ["focus"], ORIGINAL, True),
        (["$b,x+y,c$"], PANEL, 2, ["focus"], ORIGINAL, True),
        (["[unclear]"], PANEL, 1, [None], ORIGINAL, True),
        ([], PANEL, 0, [], ORIGINAL, True),
        ([], PANEL.replace("v_2^2", "v_i^2"), 2, [], ORIGINAL, False),
    ],
)
async def test_durable_printed_list(
    tmp_path, monkeypatch, replies, panel, allowance, roles, expected, conflict
):
    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file",
        lambda **_: pdf_with_panel(),
    )
    service, request, source, _ = runner(tmp_path)
    reader = Reader(panel, replies)
    request = request.model_copy(
        update={
            "scope": "pages",
            "pages": [1],
            "policy": RecognitionPolicyV1(
                version=PRINTED_FORMULA_POLICY,
                timeout_mode="response_only",
                max_patches=allowance,
            ),
        }
    )
    invocation = await run(service, request, source, reader)
    assert (
        invocation.assembly and invocation.assembly.document
    ), invocation.safe_error_code
    obj = invocation.assembly
    assert [call.repair_context.formula_view for call in reader.rechecks] == roles
    assert obj.document.final_markdown == expected
    assert obj.raw.read_batch.units[0].candidate.text == ORIGINAL
    assert bool(obj.document.pages[0].formula_conflicts) == conflict
    assert obj.document.usage.patch_calls == len(roles)
    if roles == ["focus"]:
        assert (
            obj.repair_execution.calls[-1].safe_error_code
            == "formula_first_view_inconclusive"
        )
        assert obj.repair_execution.calls[-1].requested_output_tokens is None
    if roles and roles[0] == "focus":
        assert all(r.payload != reader.reads[1].payload for r in reader.rechecks)
        if len(roles) == 2:
            assert reader.rechecks[0].payload != reader.rechecks[1].payload
        tampered = obj.raw.read_batch.model_dump()
        tampered["formula_windows"][0]["views"][0]["box"] = [-1, 0, 5, 7]
        with pytest.raises(ValidationError):
            type(obj.raw.read_batch).model_validate(tampered)
    restored = await run(service, request, None, reader)
    assert (
        restored.assembly == obj
        and len(reader.reads) == 2
        and len(reader.rechecks) == len(roles)
    )


CHAIN = (
    r"Q7"
    + "\n"
    + r"$ (\frac{7}{5})^r < x^8 < a < b < $"
    + "\n"
    + r"$c=d < (\frac{7}{5})^r < z$"
)


@pytest.mark.parametrize(
    "reply,expected",
    [
        (r"$(5/7)^r < x^{8} <$", CHAIN.replace(r"\frac{7}{5}", r"\frac{5}{7}", 1)),
        (r"$(7/5)^r < x^8 <$", CHAIN),
        (r"$(5/7)^q < x^8 <$", None),
        (r"$(5/7)^r < x_8 <$", None),
        (r"$(5/7)^r < x^8$", None),
        (r"$(6/7)^r < x^8 <$", None),
        ("[unclear]", None),
        (r"$(5/7)^r < x^8 <$ extra", None),
    ],
)
def test_handwritten_read_has_literal_anchor_and_keeps_student_work(reply, expected):
    assert submission_fraction.confirmed_read(CHAIN, reply) == expected


@pytest.mark.parametrize(
    "text",
    [
        CHAIN.replace("7", "9", 1).replace(r"\frac{7}{5}", r"\frac{8}{5}", 1),
        CHAIN.replace("c=d", "x^8"),
        CHAIN.replace("\n$", " other question\n$", 2),
        CHAIN.replace(" < b < $", " < b$"),
        CHAIN + "\n" + CHAIN,
        CHAIN.replace(r"\frac{7}{5}", "t"),
    ],
)
def test_an_unlocated_or_ambiguous_repeat_cannot_trigger(text):
    assert submission_fraction.repeated_lead(text) is None


def _chain_scan(rows):
    canvas = Image.new("RGB", (480, 500), "white")
    draw = ImageDraw.Draw(canvas)
    for y in rows:
        for x in range(30, 350, 80):
            draw.rectangle((x, y, x + 8, y + 16), fill="black")
            draw.line(
                [(x + 48, y), (x + 35, y + 8), (x + 48, y + 16)], fill="black", width=3
            )
        draw.rectangle((368, y, 378, y + 16), fill="black")
    buf = BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize(
    "rows,native,expected",
    [
        ([120], "", True),
        ([120, 290], "", False),
        ([], "", False),
        ([120], "A substantive native transcription", False),
    ],
)
def test_localize_only_one_visually_anchored_row(rows, native, expected):
    from types import SimpleNamespace

    unit = SimpleNamespace(
        region=NormalizedRegionV1(), candidate=SimpleNamespace(text=CHAIN)
    )
    view = submission_fraction.chain_view(unit, _chain_scan(rows), native)
    assert bool(view) == expected
    if expected:
        assert view.box[0] < 30 and view.box[2] > 158
        assert view.box[2] < 190 and view.box[1] < 120 < view.box[3]


@pytest.mark.asyncio
async def test_student_rechecks_one_crop_then_reuses_the_final_artifact(
    tmp_path, monkeypatch
):
    def source_file(**kwargs):
        with pymupdf.open() as doc:
            doc.new_page(width=240, height=250).insert_image(
                (0, 0, 240, 250), stream=_chain_scan([120])
            )
            return doc.tobytes(), "application/pdf"

    monkeypatch.setattr(
        "backend.tests.test_recognition_v2_artifacts.source_file", source_file
    )
    service, req, source, _ = runner(tmp_path)
    policy = RecognitionPolicyV1(
        version=submission_fraction.POLICY, timeout_mode="response_only", max_patches=1
    )
    req = req.model_copy(
        update={
            "purpose": "submissions",
            "scope": "pages",
            "pages": [1],
            "policy": policy,
        }
    )
    reader = Reader("", [])

    async def primary(unit):
        async def read():
            reader.reads.append(unit)
            return reader.candidate(CHAIN)

        return await current_response_scope().run_response(read)

    async def handwriting(unit):
        async def read():
            reader.rechecks.append(unit)
            assert (
                unit.repair_context.formula_view == "handwritten"
                and unit.max_output_tokens == 2048
            )
            prompt = faithful_repair_prompt(unit)
            assert "7" not in prompt and "5" not in prompt and "Q7" not in prompt
            return reader.candidate(r"$(5/7)^r < x^8 <$")

        return await current_response_scope().run_response(read)

    reader.recognize, reader.repair = primary, handwriting
    first = await run(service, req, source, reader)
    assert first.assembly.document.final_markdown == CHAIN.replace(
        r"\frac{7}{5}", r"\frac{5}{7}", 1
    )
    second = await run(service, req, None, reader)
    assert first.assembly == second.assembly
    assert len(reader.reads) == len(reader.rechecks) == 1


def test_one_line_repeat_triggers_a_read_but_preserves_genuine_duplicates():
    line = "$(7/5)^r < t_2 < c < (7/5)^r < d$"
    assert submission_fraction.confirmed_read(line, "$(7/5)^r < t_2 <$") == line


def test_layout_command_without_a_math_atom_cannot_form_an_anchor():
    from backend.recognition.formula_focus import difference

    assert (
        difference(
            r"5.6 List: $a,\left,b,z_i,c$", r"5.6 List: $a,\left,b,z_j,c$", "5.6"
        )
        is None
    )


@pytest.mark.parametrize("positions,whole_row", [
    ([(20, 31), (61, 165), (197, 206), (235, 244), (270, 281)], False),
    ([(20, 31), (61, 165), (167, 175), (235, 244), (270, 281)], True),
])
def test_nonuniform_printed_terms_keep_both_anchors(positions, whole_row):
    from types import SimpleNamespace
    from backend.recognition.formula_focus import make_window

    img = Image.new("L", (310, 85), 255)
    draw = ImageDraw.Draw(img)
    draw.rectangle((15, 6, 70, 18), fill=0)
    for left, right in positions:
        draw.rectangle((left, 46, right, 65), fill=0)
    out = BytesIO()
    img.save(out, format="PNG")

    def unit(unit_id, text):
        return SimpleNamespace(unit_id=unit_id, page_numbers=[1], region=NormalizedRegionV1(),
                               candidate=SimpleNamespace(text=text), payload_sha256="1" * 64)

    # The third term differs; its unique neighbors are the second and fourth.
    window = make_window(unit("u0000", ORIGINAL), unit("u0001", PANEL), out.getvalue(), split_spans=True)
    assert window and not window.full_list
    for view in window.views:
        left, top, right, bottom = view.box
        assert left <= positions[1][0] and right > positions[3][1]
        assert top <= 46 and bottom > 65
        assert view.zoom > 1 and max(view.pixel_size) <= 2048
        if whole_row:
            assert left <= positions[0][0] and right > positions[-1][1]
        else:
            assert left > positions[0][1] and right <= positions[4][0]


def test_complete_row_witness_requires_matching_neighboring_context():
    from backend.recognition.formula_focus import difference, witnessed

    change = difference("4.7 Compare:\n$a,b,v_i^2,c,d$", PANEL, "4.7")
    assert change
    expected = witnessed(LOCAL, change)
    assert expected and witnessed("$a,b,v_2^i,c,d$", change) == expected
    for reading in ("$a,b,v_2^i,c,q$", "$q,b,v_2^i,c,d$", "$b,v_2^i,d$",
                    "$a,b,v_2^i,c,b$", "$a,b,v_2^i,z,c,d$"):
        assert witnessed(reading, change) is None
