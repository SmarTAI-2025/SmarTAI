import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pymupdf as fitz
import pytest

from backend.services import submission_program_literals as literals, task_facade
from backend.services.question_source_batches import saved_page_evidence
from backend.tests.test_programming_source_answers import seed
from backend.tests.test_submission_incremental import _claim, _registry
from backend.tools.file_processing import RawUploadSource
from backend.tools.pdf_evidence import PdfPagesRequest, read_pdf_evidence


NATIVE = 'def label():\n    return "a-b"'
VISUAL = NATIVE.replace("a-b", "a_b")
TARGETS = {"2": "q2"}


def pdf(code=NATIVE, layer=None):
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((35, 40), "Question 2")
        for i, line in enumerate(code.splitlines()):
            page.insert_text((35, 75 + i * 20), line, fontsize=10, fontname="cour")
        if layer == "ink":
            page.add_ink_annot([[(100, 90), (115, 98)]]).update()
        if layer == "vector":
            page.draw_line((90, 94), (124, 94))
        if layer == "overprint":
            page.insert_text((35, 95), '    return "a_b"', fontsize=10, fontname="cour")
        if layer == "white cover":
            page.draw_rect(fitz.Rect(75, 81, 133, 98), fill=(1, 1, 1), color=None)
        if layer == "scan":
            pic = page.get_pixmap()
            with fitz.open() as image_doc:
                image_doc.new_page().insert_image(page.rect, pixmap=pic)
                return image_doc.tobytes()
        return doc.tobytes()


def reported(code=VISUAL):
    return f"Question 2\n\n```python\n{code}\n```"


def student(code=VISUAL):
    return {"stu_ans": [{"q_id": "q2", "content": reported(code), "flag": []}]}


async def pages(raw, shown):
    detail = await read_pdf_evidence(raw.content, PdfPagesRequest(pages=[1]))
    assembled = NS(
        page_number=1,
        geometry_unit="points",
        native_text=detail.pages[0].native_text,
        spans=[NS(final_text=shown, confidence="low")],
    )
    return [saved_page_evidence(assembled, include_program_native=True)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "original,seen",
    [
        (NATIVE, VISUAL), (VISUAL, NATIVE),
        (NATIVE.replace("a-b", "O"), VISUAL.replace("a_b", "0")),
        # The visible string is independent of the missing colon in both reads.
        (NATIVE.replace("label():", "label()"), VISUAL.replace("label():", "label()")),
    ],
)
async def test_uploaded_pdf_restores_only_a_printed_literal(original, seen):
    raw = RawUploadSource("work.pdf", pdf(original), "application/pdf")
    answer = student(seen)
    evidence = await literals.program_page_evidence(raw, await pages(raw, reported(seen)), TARGETS, None)
    literals.restore_program_literals(answer, evidence, TARGETS)
    assert answer["stu_ans"][0] == {"q_id": "q2", "content": reported(original), "flag": []}


@pytest.mark.asyncio
@pytest.mark.parametrize("layer", ["ink", "vector", "overprint", "white cover", "scan"])
async def test_unproven_native_layer_cannot_replace_visual_answer(layer):
    raw = RawUploadSource("work.pdf", pdf(layer=layer), "application/pdf")
    answer = student()
    evidence = await literals.program_page_evidence(raw, await pages(raw, reported()), TARGETS, None)
    literals.restore_program_literals(answer, evidence, TARGETS)
    assert answer["stu_ans"][0]["content"] == reported()
    if layer in ("ink", "vector", "white cover"):
        assert "recognition_needs_review" in answer["stu_ans"][0]["flag"]


@pytest.mark.asyncio
async def test_other_subjects_exact_reads_and_ambiguous_programs_skip_render(monkeypatch):
    rows = [
        NS(type=t, stem=stem, q_id=qid)
        for qid, t, stem in [
            ("q1", "计算题", "Python is mentioned in this math problem."),
            ("q2", "编程题", "Implement the Python function."),
            ("q3", "编程题", "Use Java."),
            ("q4", "推理题", "Read this Python program."),
        ]
    ]
    assert literals.python_answer_targets(rows, {r.q_id: [r.q_id[1:]] for r in rows}) == TARGETS
    raw = RawUploadSource("work.pdf", pdf(), "application/pdf")
    read = AsyncMock()
    monkeypatch.setattr(literals, "read_pdf_evidence", read)
    for observed in (
        reported(NATIVE),
        reported(VISUAL + '\nprint("extra")'),
        reported(VISUAL).replace("Question 2", "Question 1"),
        reported() + "\n" + reported(),
    ):
        page = {"page_number": 1, "text": observed, "native_program_page": "Question 2\n" + NATIVE}
        await literals.program_page_evidence(raw, [page], TARGETS, None)
    read.assert_not_awaited()


def test_duplicate_pages_different_student_code_and_flags_preserve_answer():
    for text, flags, proof in [
        (VISUAL, [], {1: {"q2": (NATIVE, VISUAL, True)}, 2: {"q2": None}}),
        (VISUAL.replace("a_b", "a+b"), [], {1: {"q2": (NATIVE, VISUAL, True)}}),
        (VISUAL, ["recognition_manual_pending"], {1: {"q2": (NATIVE, VISUAL, True)}}),
    ]:
        answer = student(text)
        answer["stu_ans"][0]["flag"] = flags
        literals.restore_program_literals(answer, proof, TARGETS)
        assert answer["stu_ans"][0]["content"] == reported(text)


@pytest.mark.asyncio
async def test_durable_pdf_parse_saves_corrected_program(monkeypatch):
    owner, task = seed("Implement the Python 3 function label().")
    content = pdf()

    async def read(**kwargs):
        assert kwargs["include_program_native"]
        output = await pages(RawUploadSource("S1.pdf", content, "application/pdf"), reported())
        await kwargs["on_pages"](output)
        return NS(
            text=reported(), recognition={"coverage": {"requested_pages": [1], "processed_pages": [1]}}
        )

    async def parse(_messages):
        return NS(
            content=json.dumps(
                dict(
                    stu_id="S1",
                    stu_name="Student One",
                    stu_ans=[
                        dict(
                            q_id="q2",
                            number="2",
                            type="编程题",
                            content=reported(),
                            flag=[],
                            recognition_confidence=1,
                        )
                    ],
                )
            )
        )

    registry = _registry(monkeypatch, parse)
    monkeypatch.setattr(task_facade, "read_question_source", read)
    queued = task_facade.queue_task_submission_parsing(
        task_id=task,
        owner_id=owner,
        filename="S1.pdf",
        content=content,
        content_type="application/pdf",
        registry=registry,
    )
    await task_facade.run_durable_submission_recognition(_claim(owner, queued["job_id"]))
    saved = task_facade.get_task(task_id=task, owner_id=owner, full=True)
    assert saved["student_data"]["S1"]["stu_ans"][0]["content"] == reported(NATIVE)


@pytest.mark.parametrize(
    "original, seen",
    [
        ('return "a-b" + "c-d"', 'return "a_b" + "c_d"'),
        (NATIVE.replace("label():", "label()"), VISUAL),
        (NATIVE + "\nother = 'unclosed", VISUAL + "\nother = 'unclosed"),
        ("value = 1", "value = 2"),
        ('def f():\n    return "a-b"', 'def f():\n    return\n    "a_b"'),
        ("x = f'a-b'", "x = f'a_b'"),
        ("x = " + chr(34) * 3 + "a-b" + chr(34) * 3, "x = " + chr(34) * 3 + "a_b" + chr(34) * 3),
        ('x = "a-b"  # dash', 'x = "a_b"  # mark'),
        ('x = r"a-b"', 'x = r"a_b"'),
    ],
)
def test_differing_syntax_multiple_literals_and_comments_remain_unchanged(original, seen):
    assert literals._literal_correction(original, seen) is None


@pytest.mark.asyncio
async def test_repeated_native_label_on_page_unread_by_vision_blocks_restoration():
    raw = RawUploadSource("work.pdf", pdf(), "application/pdf")
    another_page = {
        "page_number": 2,
        "text": "Unclear writing",
        "native_program_page": "Question 2\n" + NATIVE,
    }
    evidence = await literals.program_page_evidence(
        raw, [*(await pages(raw, reported())), another_page], TARGETS, None
    )
    answer = student()
    literals.restore_program_literals(answer, evidence, TARGETS)
    assert answer["stu_ans"][0]["content"] == reported()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_submission_read_preserves_pdf_native_evidence_only_when_requested(
    tmp_path, monkeypatch, enabled
):
    from backend.db import file_repository
    from backend.services import question_sources
    from backend.services.stage_provider_routing import StageProviderRoute
    from backend.tests.test_recognition_v2_artifacts import setup

    _, request, _, results = setup(tmp_path)
    data = pdf()
    storage = results.store.storage
    stored = file_repository.save_file(
        storage=storage,
        owner_id=request.source.owner_id,
        assignment_id=request.source.business_id,
        kind="problem_source",
        original_name="work.pdf",
        content=data,
        content_type="application/pdf",
    )
    monkeypatch.setattr(question_sources, "get_storage", lambda: storage)
    emitted = []

    async def save(pages):
        emitted.extend(pages)

    await question_sources.read_question_source(
        owner_id=request.source.owner_id,
        task_id=request.source.business_id,
        content=data,
        filename=stored.original_name,
        stored_file_id=stored.id,
        registry=None,
        purpose="submissions",
        include_program_native=enabled,
        on_pages=save,
        route=StageProviderRoute(route_id="native", kind="llm", provider=None),
    )
    assert len(emitted) == 1
    if enabled:
        assert NATIVE in emitted[0]["native_program_page"]
    else:
        assert "native_program_page" not in emitted[0]
