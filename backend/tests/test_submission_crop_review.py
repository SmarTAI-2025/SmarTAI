"""Unconfirmed crop evidence helps a teacher review only its original answer."""
import pytest

from backend.recognition.math_regions import POLICY
from backend.recognition.models import RecognitionPolicyV1
from backend.services.question_source_batches import saved_page_evidence
from backend.services.review_diagnostics import public_answer_diagnostics
from backend.services.submission_crop_review import apply_crop_readings
from backend.tests import test_math_region_recognition as fixtures
from backend.tests.test_recognition_durable_runs import runner, run

QUOTE = r"a+v_{\text{[unclear]}}+z=\text{[crossed-out: unclear]}"
CROP = r"$a+v_{12}+z=\text{[crossed-out: unclear]}$"
FLAG = "formula_crop_review"


@pytest.mark.asyncio
@pytest.mark.parametrize("purpose, witness, advisory", [
    ("submissions", "[unclear]", True),
    ("submissions", CROP, False),
    ("problems", "[unclear]", False),
])
async def test_durable_crop_conflict_reaches_only_the_matching_answer(tmp_path, monkeypatch, purpose, witness, advisory):
    page_text = "Evidence\n$" + QUOTE + "$\n$1+1=3$"
    monkeypatch.setattr(fixtures, "ORIGINAL", page_text)
    monkeypatch.setattr("backend.tests.test_recognition_v2_artifacts.source_file",
                        lambda **_: fixtures.synthetic_source(True))
    service, req, data, _ = runner(tmp_path)
    req = req.model_copy(update={"purpose": purpose, "scope": "pages", "pages": [1],
                         "policy": RecognitionPolicyV1(version=POLICY, force_visual=True, timeout_mode="response_only")})
    reader = fixtures.IndexedReader(True, CROP, witness)
    result = await run(service, req, data, reader)
    assembly = result.assembly
    page, = assembly.document.pages
    saved = saved_page_evidence(page, submission_assembly=assembly)
    other = {"q_id": "q2", "content": "$1+1=3$", "flag": []}
    content = "$$ " + QUOTE.replace("+", " + ") + " $$"
    answer = {"q_id": "q1", "content": content, "flag": []}
    apply_crop_readings({"stu_ans": [answer, other]}, {1: saved.get("formula_crop_readings", {})})
    assert answer["content"] == (content.replace(r"\text{[unclear]}", "12") if advisory else content)
    assert (FLAG in answer["flag"]) == advisory
    assert not other["flag"]
    if advisory:
        assert assembly.document.final_markdown == page_text
        assert public_answer_diagnostics([answer, other])[0]["flag"] == [FLAG]
    assert len(reader.reads) == 2 and len(reader.rechecks) == 1


def test_competing_crops_keep_only_shared_glyphs_for_the_review_draft():
    quote = r"a+s_{[unclear]}+t^{[unclear]}=b"
    first = r"$a+s_2+t^3=b$"
    second = r"$a+s_2+t^4=b$"
    answer = {"content": "$" + quote + "$", "flag": []}
    apply_crop_readings({"stu_ans": [answer]}, {1: {quote: [first, second]}})
    assert answer == {"content": r"$a+s_{2}+t^{[unclear]}=b$", "flag": [FLAG]}


@pytest.mark.parametrize("content, pages, flags", [
    ("$" + QUOTE + "$ and $" + QUOTE + "$", {1: {QUOTE: [CROP]}}, [FLAG]),
    ("$" + QUOTE + "$", {1: {QUOTE: [CROP]}, 2: {QUOTE: [CROP]}}, [FLAG]),
    ("```text\n$" + QUOTE + "$\n```", {1: {QUOTE: [CROP]}}, []),
])
def test_ambiguous_or_code_occurrences_do_not_supply_a_draft(content, pages, flags):
    answer = {"content": content, "flag": []}
    apply_crop_readings({"stu_ans": [answer]}, pages)
    assert answer == {"content": content, "flag": flags}


def test_a_readable_disputed_glyph_is_retained_with_its_advisory():
    answer = {"content": "$a+v_7+z$", "flag": []}
    apply_crop_readings({"stu_ans": [answer]}, {1: {"a+v_7+z": ["$a+v_3+z$"]}})
    assert answer == {"content": "$a+v_7+z$", "flag": [FLAG]}


@pytest.mark.asyncio
async def test_review_draft_and_advisory_survive_save_and_reopen(monkeypatch):
    from types import SimpleNamespace
    from backend.services import task_facade
    from backend.tests.test_recognition_agent import pdf
    from backend.tests.test_submission_incremental import _claim, _registry, _response, _seed_task

    owner, task = _seed_task(with_question=True)
    body = "$" + QUOTE + "$"
    text = "Question 1: " + body
    async def read(**kwargs):
        await kwargs["on_pages"]([dict(page_number=1, text=text, formula_crop_readings={QUOTE: [CROP]})])
        return SimpleNamespace(text=text, recognition={})

    monkeypatch.setattr(task_facade, "read_question_source", read)
    registry = _registry(monkeypatch, lambda _: _response(content=body))
    queued = task_facade.queue_task_submission_parsing(task_id=task, owner_id=owner, filename="S1.pdf",
        content=pdf([text]), content_type="application/pdf", registry=registry)
    await task_facade.run_durable_submission_recognition(_claim(owner, queued["job_id"]))
    saved = task_facade.get_task(task_id=task, owner_id=owner)
    student, = saved["student_data"].values()
    answer, = student["stu_ans"]
    assert answer["content"] == body.replace(r"\text{[unclear]}", "12")
    assert FLAG in answer["flag"] and answer["review_status"] == "pending"
