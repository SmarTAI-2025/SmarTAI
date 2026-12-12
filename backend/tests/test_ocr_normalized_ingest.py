from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import json

import pytest

from backend.db import assignment_repository, course_repository
from backend.db.file_repository import list_files
from backend.db.models import UserRecord
from backend.db.session import session_scope
from backend.services import assignments as assignment_service
from backend.services import submissions as submission_service
from backend.skills.ocr_ingest import OCRResult


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4"
    "//8/AAX+Av4N70a4AAAAAElFTkSuQmCC"
)


class FakeOCRSkill:
    def __init__(self, text: str):
        self.text = text
        self.calls = []

    async def recognize_images(self, images, purpose):
        self.calls.append({"images": images, "purpose": purpose})
        return OCRResult(text=self.text, provider="fake:ocr")


def _provider():
    provider = MagicMock()
    provider.provider_id = "mock:text"
    provider.supports_vision = False
    return provider


def _seed_user(user_id: str, role: str) -> None:
    with session_scope() as session:
        session.add(
            UserRecord(
                id=user_id,
                username=user_id,
                email=f"{user_id}@test.local",
                role=role,
                password_hash="hash",
                is_active=True,
            )
        )


def _published_assignment(suffix: str) -> tuple[str, str, str]:
    teacher_id = f"teacher_{suffix}"
    student_id = f"student_{suffix}"
    _seed_user(teacher_id, "teacher")
    _seed_user(student_id, "student")
    course = course_repository.create_course(
        teacher_id=teacher_id, name=f"OCR course {suffix}"
    )
    course_repository.enroll(
        course.id, student_id=student_id, actor_id=teacher_id
    )
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher_id,
        course_id=course.id,
        name=f"OCR assignment {suffix}",
    )
    assignment_repository.add_question(
        assignment.id,
        teacher_id=teacher_id,
        q_id="q1",
        order_index=0,
        number="1",
        type="concept",
        stem="Question",
        criterion="rubric",
    )
    assignment_repository.publish(
        assignment.id, teacher_id=teacher_id, expected_version=1
    )
    return teacher_id, student_id, assignment.id


@pytest.mark.asyncio
async def test_problem_upload_ocr_persists_normalized_questions(monkeypatch):
    teacher_id = "teacher_ocr_questions"
    _seed_user(teacher_id, "teacher")
    course = course_repository.create_course(
        teacher_id=teacher_id, name="OCR questions"
    )
    assignment = assignment_repository.create_assignment(
        teacher_id=teacher_id,
        course_id=course.id,
        name="Imported questions",
    )
    seen = {}

    async def fake_extract(text, provider, store, reporter=None):
        seen["text"] = text
        store["q1"] = {
            "q_id": "q1",
            "number": "1",
            "type": "calculation",
            "stem": text,
            "criterion": "Show the calculation",
        }
        return store

    monkeypatch.setattr(
        "backend.services.assignments.extract_problems", fake_extract
    )
    from backend.tests.test_recognition_reader import llm
    provider, _engine = llm(text="OCR problem text")
    registry = SimpleNamespace(list_configs=lambda: [dict(provider_id=provider.provider_id, enabled=True)])
    from backend.tests.test_recognition_recheck import source_file
    valid_image, _ = source_file()

    created = await assignment_service.import_questions_from_upload(
        assignment_id=assignment.id,
        teacher_id=teacher_id,
        filename="problems.png",
        content=valid_image,
        content_type="image/png",
        provider=provider,
        registry=registry,
    )

    assert [question.q_id for question in created] == ["q1"]
    assert created[0].stem == "OCR problem text"
    assert created[0].source["origin"] == "file_upload"
    assert created[0].source["filename"] == "problems.png"
    structure = created[0].source["presentation"]["question_structure"]
    assert structure["scoring_unit"] == "major_question"
    assert structure["major_number"] == "1"
    assert structure["subparts"] == []
    assert seen["text"] == "OCR problem text"
    assert provider.ainvoke_vision.await_count == 1
    assert "problem statements" in provider.ainvoke_vision.call_args.args[0]
    stored_files = list_files(
        owner_id=teacher_id, assignment_id=assignment.id
    )
    assert [item.original_name for item in stored_files if item.kind == "problem_source"] == ["problems.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", ["student", "student_large", "teacher_large"])
async def test_student_upload_ocr_creates_answer_revision(monkeypatch, actor):
    _teacher_id, student_id, assignment_id = _published_assignment(
        "student_upload"
    )
    seen = {}

    async def fake_parse(
        files_data, problems_data, student_store, provider, reporter=None
    ):
        seen["files_data"] = files_data
        seen["problems_data"] = problems_data
        student_store["ocr_identity_is_not_trusted"] = {
            "stu_id": "ocr_identity_is_not_trusted",
            "stu_name": "OCR Name",
            "stu_ans": [
                {
                    "q_id": "q1",
                    "number": "1",
                    "type": "concept",
                    "content": "OCR answer text",
                    "flag": [],
                }
            ],
        }
        return student_store

    from backend.tests.test_recognition_reader import llm
    from backend.tests.test_recognition_recheck import source_file
    provider, _ = llm(text="OCR answer text")
    provider.ainvoke = AsyncMock(return_value=SimpleNamespace(content=json.dumps({
        "stu_id": "wrong-ocr-id", "stu_name": "Untrusted identity",
        "stu_ans": [{"q_id": "q1", "number": "1", "type": "concept", "content": "OCR answer text", "flag": []}],
    })))
    registry = SimpleNamespace(list_configs=lambda: [dict(provider_id=provider.provider_id, enabled=True)])
    image, _ = source_file()
    if actor.endswith("_large"):
        from backend.tests.test_submission_original_limits import large_png
        image = large_png()
    teacher = actor == "teacher_large"
    submit = (submission_service.teacher_import_file_with_ocr if teacher
              else submission_service.submit_student_file_with_ocr)
    revision = await submit(
        **({"teacher_id": _teacher_id} if teacher else {}),
        student_id=student_id,
        assignment_id=assignment_id,
        filename="answer.png",
        content=image,
        content_type="image/png",
        provider=provider,
        registry=registry,
    )

    assert revision.source == ("teacher_import" if teacher else "online")
    assert revision.answers[0].q_id == "q1"
    assert revision.answers[0].content == "OCR answer text"
    assert "OCR answer text" in provider.ainvoke.call_args.args[0][1].content
    assert "student" in provider.ainvoke_vision.call_args.args[0].lower()
    assert provider.ainvoke_vision.await_count == 1
    stored_files = list_files(
        owner_id=_teacher_id if teacher else student_id, submission_revision_id=revision.id
    )
    # The teacher also owns the OCR evidence linked to the same revision.
    if teacher:
        assert any(item.kind != "submission" for item in stored_files)
        stored_files = [item for item in stored_files if item.kind == "submission"]
    assert [item.original_name for item in stored_files] == ["answer.png"]
    assert stored_files[0].size_bytes == len(image)
    import hashlib
    assert stored_files[0].sha256 == hashlib.sha256(image).hexdigest()


@pytest.mark.asyncio
async def test_teacher_upload_uses_selected_student_and_teacher_import_source(
    monkeypatch,
):
    teacher_id, student_id, assignment_id = _published_assignment(
        "teacher_upload"
    )

    async def fake_parse(
        files_data, problems_data, student_store, provider, reporter=None
    ):
        student_store["filename-derived-id"] = {
            "stu_id": "filename-derived-id",
            "stu_name": "Ignored OCR identity",
            "stu_ans": [
                {
                    "q_id": "q1",
                    "number": "1",
                    "type": "concept",
                    "content": "teacher imported answer",
                    "flag": [],
                }
            ],
        }
        return student_store

    provider = SimpleNamespace(provider_id="mock:text", config=None, supports_vision=False,
        ainvoke=AsyncMock(return_value=SimpleNamespace(content=json.dumps({
            "stu_id": "wrong-ocr-id", "stu_name": "Ignored identity",
            "stu_ans": [{"q_id": "q1", "number": "1", "type": "concept", "content": "teacher imported answer", "flag": []}],
        }))))
    registry = SimpleNamespace(list_configs=lambda: [dict(provider_id=provider.provider_id, enabled=True)])

    from backend.llm.providers import ProviderRequestError
    from backend.domain.errors import ValidationError
    provider.ainvoke.side_effect = [ProviderRequestError("provider_daily_quota_exceeded", status_code=429),
                                    provider.ainvoke.return_value]
    with pytest.raises(ValidationError) as first:
        await submission_service.teacher_import_file_with_ocr(
            teacher_id=teacher_id, student_id=student_id, assignment_id=assignment_id,
            filename="answer.txt", content=b"teacher imported answer", content_type="text/plain",
            provider=provider, registry=registry)
    assert first.value.code == "provider_daily_quota_exceeded" and provider.ainvoke.await_count == 1
    revision = await submission_service.teacher_import_file_with_ocr(
        teacher_id=teacher_id,
        student_id=student_id,
        assignment_id=assignment_id,
        filename="answer.txt",
        content=b"teacher imported answer",
        content_type="text/plain",
        provider=provider,
        registry=registry,
    )

    assert revision.source == "teacher_import"
    assert revision.answers[0].content == "teacher imported answer"
    stored_files = list_files(
        owner_id=teacher_id, submission_revision_id=revision.id
    )
    assert [item.original_name for item in stored_files if item.kind == "submission"] == ["answer.txt"]
    replay = await submission_service.teacher_import_file_with_ocr(
        teacher_id=teacher_id, student_id=student_id, assignment_id=assignment_id,
        filename="answer.txt", content=b"teacher imported answer", content_type="text/plain",
        provider=provider, registry=registry)
    assert replay.id == revision.id
    assert provider.ainvoke.await_count == 2
