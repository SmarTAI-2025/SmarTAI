"""The original-file ceiling follows the purpose, independently of container and model budgets."""
import hashlib
import io
import random
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile
from PIL import Image, ImageDraw

from backend.api import submissions, task_preparation, tasks
from backend.db import knowledge_storage_repository as library
from backend.services import source_files, task_facade
from backend.storage import get_storage
from backend.tests.test_library_source_display_names import offline_registry  # noqa: F401
from backend.tests.test_question_preparation_recovery import _RecoveryRegistry
from backend.tests.test_submission_upload_retry_policy import finish
from backend.services import upload_contract as policy
from backend.tests.test_task_background_workflows import _BackgroundTasks, _Registry, _seed_task
from backend.tests.test_upload_contract import payload
from backend.tools import file_processing

MIB = 1024 ** 2
ANSWER = 20 * MIB
ROSTER = 5 * MIB


@pytest.mark.parametrize("limit,role", [(20, "student_submission"), (20, "rubric"), (30, "course_knowledge")])
def test_large_docx_still_checks_its_internal_parts(limit, role):
    output = io.BytesIO(payload("docx"))
    with zipfile.ZipFile(output, "a") as doc:
        for i in range(limit // 5):
            doc.writestr(f"word/media/page{i}.jpg", b"x" * (5 * MIB - 1024))
        doc.comment = b""
    missing = limit * MIB - output.tell()
    for delta in (-1, 0, 1):
        with zipfile.ZipFile(output, "a") as doc:
            doc.comment = b" " * (missing + delta)
        body = output.getvalue()
        assert len(body) == limit * MIB + delta
        if delta <= 0:
            policy.validate_upload(role, "paper.docx", body)
        else:
            with pytest.raises(policy.UploadContractError) as caught:
                policy.validate_upload(role, "paper.docx", body)
            assert caught.value.details["max_bytes"] == limit * MIB


def test_nginx_only_expands_the_teacher_submission_request():
    from pathlib import Path
    snippet = (Path(__file__).parents[2] / "scripts/ops/aws/class-submission-upload.nginx.conf").read_text()
    assert snippet.count("location ") == 1 and "location ~ ^/tasks/[^/]+/parse_submissions$ {" in snippet
    assert snippet.count("client_max_body_size") == 1 and "client_max_body_size 160m;" in snippet


@pytest.mark.parametrize("ext", ["txt", "pdf", "md", "png"])
def test_library_and_local_question_originals_use_distinct_limits(ext):
    body = payload(ext).ljust(30 * MIB, b"\0" if ext == "png" else b" ")
    for data in (body[:-1], body):
        policy.validate_upload("course_knowledge", f"book.{ext}", data)
        policy.validate_upload("problem_reference", f"book.{ext}", data, from_library=True)
        with pytest.raises(policy.UploadContractError) as caught:
            policy.validate_upload("problem_reference", f"book.{ext}", data)
        assert caught.value.details["max_bytes"] == ANSWER
    with pytest.raises(policy.UploadContractError) as caught:
        policy.validate_upload("course_knowledge", f"book.{ext}", body + b"x")
    assert caught.value.details["max_bytes"] == 30 * MIB


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["problem", "reference_answer", "rubric", "programming_tests"])
async def test_direct_question_sources_check_actual_bytes(role):
    body = large_png().ljust(ANSWER, b"\0")
    args = dict(library_material_id=None, inline_text=None, owner_id="T", registry=_RecoveryRegistry(), role=role)
    for data in (body[:-1], body):
        descriptor = await task_preparation._select_source(file=upload("question.png", data), **args)
        assert descriptor["_body"] == data
    with pytest.raises(HTTPException) as caught:
        await task_preparation._select_source(file=upload("question.png", body + b"x"), **args)
    assert caught.value.status_code == 413 and caught.value.detail["max_bytes"] == ANSWER


def textured_photo(width, height, quality):
    # Retain fine paper texture, which expands substantially in lossless PNG.
    rand = random.Random(102)
    gray = rand.randbytes(width * height).translate(bytes(224 + i % 32 for i in range(256)))
    image = Image.frombytes("L", (width, height), gray).convert("RGB")
    draw = ImageDraw.Draw(image)
    for y in range(80, height - 100, 100):
        draw.text((80, y), f"Question {y // 100 + 1}.  x + 4 = 7     x = 7 - 4     x = 3",
                  fill=(0, 0, 50), font_size=48)
    output = io.BytesIO()
    image.save(output, "JPEG", quality=quality)
    return output.getvalue()


@pytest.mark.asyncio
async def test_zip_preserves_large_image_and_explains_lossless_limit(offline_registry, monkeypatch):
    from backend.tests import test_library_source_display_names as fixture
    from backend.tests.test_submission_incremental import _response
    registry, engines = offline_registry
    monkeypatch.setattr(fixture, "TEXT", "S1 Student One\n1. Saved answer")
    registry.provider.ainvoke = AsyncMock(return_value=_response())
    registry.pick_vision = lambda *_: registry.provider
    owner, task = _seed_task(with_question=True)
    photos = {"S1_Student One.png": large_png(), "paper.jpg": textured_photo(3600, 4800, 99)}
    assert all(10 * MIB < len(data) <= ANSWER for data in photos.values())
    original = io.BytesIO()
    with zipfile.ZipFile(original, "w") as package:
        for filename, data in photos.items():
            package.writestr(filename, data)
        package.writestr("over.txt", b"X" * (ANSWER + 1))
    queued = await tasks.parse_submissions_endpoint(task_id=task, background_tasks=_BackgroundTasks(),
        file=upload("class.zip", original.getvalue()), roster_file=None, identity_mode="filename",
        recognition_provider_id="test-provider", replace_confirmed=False,
        current=SimpleNamespace(id=owner, auth_scope="user"), registry=registry)
    await finish(queued["job_id"], owner)
    snapshot = task_facade.get_task(task_id=task, owner_id=owner)
    sources = {s["file_name"]: s for s in snapshot["submission_sources"]}
    assert any(s["file_name"].endswith("over.txt") and s["reason_code"] == "submission_archive_member_too_large"
               for s in sources.values())
    assert sources["paper.jpg"]["reason_code"] == "image_response_too_large", sources["paper.jpg"]
    assert sources["S1_Student One.png"]["status"] == "parsed", sources["S1_Student One.png"]
    assert sum(len(engine.requests) for engine in engines) == 1
    assert registry.provider.ainvoke.await_count == 1
    for name, body in photos.items():
        original = source_files.read_source_file_content(task_id=task, owner_id=owner, storage=get_storage(),
                                                       file_id=sources[name]["file_id"])
        assert original.content == body


async def question_preflight(owner, task, registry, body, *, save=True, defer=False):
    return await task_preparation.preflight_problem_source(task_id=task, file=upload("paper.png", body),
        library_material_id=None, stored_file_id=None, inline_text=None, role="problem", structure_mode="organized",
        extraction_hint="", save_to_library=save, recognition_provider_id="test-provider", recognition_options=None,
        defer_recognition=defer, current=SimpleNamespace(id=owner), registry=registry)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [12, 20])
async def test_question_image_can_also_be_saved_and_deduplicated(offline_registry, monkeypatch, size):
    from backend.config import settings
    registry, engines = offline_registry
    registry.pick_vision = lambda *_: registry.provider
    owner, task = _seed_task()
    body = payload("png").ljust(size * MIB, b"\0")
    monkeypatch.setattr(settings, "knowledge_storage_quota_bytes", len(body))
    result = await question_preflight(owner, task, registry, body)
    assert isinstance(result, dict) and result["source"]["library_material_id"], getattr(result, "body", result)
    assert library.knowledge_storage_usage(owner).used_bytes == len(body)
    assert len(engines) == 1
    repeat = await question_preflight(owner, task, registry, body)
    assert repeat["source_token"] == result["source_token"]
    assert library.knowledge_storage_usage(owner).used_bytes == len(body)
    assert len(engines) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("defer", [False, True])
async def test_library_space_checked_before_question_recognition(offline_registry, defer):
    registry, engines = offline_registry
    registry.pick_vision = lambda *_: registry.provider
    owner, task = _seed_task()
    body = large_png()
    assert library.knowledge_storage_usage(owner).limit_bytes == 512 * MIB
    reserved = 512 * MIB - len(body) + 1
    library.reserve_upload(owner_id=owner, original_name="pending.txt", size_bytes=reserved,
                           sha256=hashlib.sha256(b"pending").hexdigest())
    result = await question_preflight(owner, task, registry, body, defer=defer)
    assert not engines
    assert result.status_code == 413 and b"knowledge_storage_quota_exceeded" in result.body
    assert library.knowledge_storage_usage(owner).used_bytes == reserved
    assert isinstance(await question_preflight(owner, task, registry, body, save=False, defer=defer), dict)


def upload(name, data):
    return UploadFile(io.BytesIO(data), filename=name, size=len(data))


def large_png():
    output = io.BytesIO()
    Image.new("RGB", (2560, 2560), "white").save(output, format="PNG", compress_level=0)
    assert 10 * MIB < output.tell() < ANSWER
    return output.getvalue()


@pytest.mark.asyncio
async def test_large_answer_retry_after_class_zip_cleanup(offline_registry, monkeypatch):
    from backend.tests import test_class_zip_lifecycle as lifecycle
    from backend.tests import test_library_source_display_names as fixture

    _, engines = offline_registry
    case = lifecycle.teacher(monkeypatch, fail=2)
    case.registry.provider.supports_vision = True
    case.registry.pick_vision = lambda *_: case.registry.provider
    monkeypatch.setattr(fixture, "TEXT", "S2 Student2\nStudentCode2. 1. Answer 2")
    text, photo = b"StudentCode1. 1. Answer 1", large_png()
    total = len(text) + len(photo)
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("S1_Student1.txt", text)
        archive.writestr("S2_Student2.png", photo)

    storage = get_storage()
    reads, unpacked = lifecycle.watch_reads(monkeypatch)
    job = (await lifecycle.submit(case, package.getvalue()))["job_id"]
    container = lifecycle.originals(case)[lifecycle.operation(case, job).payload["input_file_id"]]
    assert container.source_quota_bytes == total > package.tell()
    manifest = await lifecycle.run(case, job)
    assert manifest["complete"] and lifecycle.state(case)["submission_source_summary"]["failed"] == 1
    await lifecycle.retire()
    assert not storage.exists(container.storage_key)
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total

    reads.clear()
    unpacked.clear()
    await lifecycle.run(case, await lifecycle.retry(case, job))
    member = manifest["members"]["1"]
    assert reads == [member["key"]] and not unpacked
    assert case.calls == {1: 1, 2: 2}
    assert sum(len(engine.requests) for engine in engines) == 1
    assert lifecycle.state(case)["submission_source_summary"]["failed"] == 0
    assert tasks.get_source_storage_usage(case.user)["used_bytes"] == total
    preview = source_files.read_source_file_content(
        task_id=case.task, owner_id=case.user.id, file_id=member["id"], storage=storage)
    assert preview.content == photo


@pytest.mark.parametrize("ext", ["pdf", "py", "cpp", "txt", "md"])
def test_answer_limit_is_inclusive(ext):
    body = (payload("pdf") if ext == "pdf" else b"1").ljust(ANSWER, b" ")
    for data in (body[:-1], body):
        policy.validate_submission_upload(f"S1.{ext}", data)
    with pytest.raises(policy.UploadContractError) as caught:
        policy.validate_submission_upload(f"S1.{ext}", body + b" ")
    assert caught.value.code == "submission_source_too_large"
    assert caught.value.details["max_bytes"] == ANSWER


@pytest.mark.asyncio
@pytest.mark.parametrize("ext,format", [("jpg", "JPEG"), ("png", "PNG"), ("tiff", "TIFF"),
                                       ("webp", "WEBP"), ("bmp", "BMP")])
async def test_submission_images_decode_at_boundary_by_role(ext, format):
    from backend.tests.test_recognition_image_executor import ImageEngine, read_image_plan, setup
    output = io.BytesIO()
    Image.new("RGB", (32, 16), "white").save(output, format=format)
    body = output.getvalue().ljust(ANSWER, b"\0")
    name = "S1." + ext
    policy.validate_submission_upload(name, body[:-1])
    policy.validate_submission_upload(name, body)
    await file_processing.validate_submission_upload(body, name)
    engine = ImageEngine()
    kwargs = setup(body, engine, purpose="submissions", content_type=Image.MIME[format])
    kwargs["source"] = kwargs["source"].model_copy(update={"scope": "submission_source"})
    result = await read_image_plan(body, **kwargs)
    assert len(engine.requests) == 1 and not result.stop_codes
    assert result.pages[0].width_pixels == 32
    policy.validate_upload("course_knowledge", name, body)
    for role in ("problem_reference", "rubric", "programming_tests"):
        policy.validate_upload(role, name, body)
        with pytest.raises(policy.UploadContractError) as caught:
            policy.validate_upload(role, name, body + b"x")
        assert caught.value.details["max_bytes"] == ANSWER
    with pytest.raises(policy.UploadContractError) as caught:
        policy.validate_submission_upload(name, body + b"x")
    assert caught.value.details["max_bytes"] == ANSWER


@pytest.mark.asyncio
@pytest.mark.parametrize("teacher", [True, False])
async def test_individual_routes_enforce_bytes_before_parsing(monkeypatch, teacher):
    endpoint = submissions.teacher_upload if teacher else submissions.submit_upload
    handler = AsyncMock(return_value=SimpleNamespace(id="saved"))
    monkeypatch.setattr(submissions.submission_service,
        "teacher_import_file_with_ocr" if teacher else "submit_student_file_with_ocr", handler)
    monkeypatch.setattr(submissions, "_serialize_revision", lambda result: result.id)
    monkeypatch.setattr(submissions, "track_usage_event", lambda **kwargs: None)
    args = dict(current=SimpleNamespace(id="T" if teacher else "S", role="teacher" if teacher else "student"),
                assignment_id="task", registry=_Registry())
    if teacher:
        args["student_id"] = "S"
    body = b"a" * ANSWER
    for data in (body[:-1], body):
        assert await endpoint(file=upload("answer.txt", data), **args) == "saved"
        assert handler.await_args.kwargs["content"] == data
    with pytest.raises(HTTPException) as caught:
        await endpoint(file=upload("answer.txt", body + b"x"), **args)
    assert caught.value.status_code == 413 and caught.value.detail["max_bytes"] == ANSWER
    assert handler.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", ["txt", "csv", "tsv"])
async def test_teacher_roster_has_its_own_limit(monkeypatch, ext):
    owner, task = _seed_task(with_question=True)
    monkeypatch.setattr(tasks.task_facade, "queue_task_submission_parsing", lambda **kwargs: kwargs)
    args = dict(task_id=task, background_tasks=_BackgroundTasks(), identity_mode="roster",
        recognition_provider_id=None, replace_confirmed=False, current=SimpleNamespace(id=owner, auth_scope="user"),
        registry=_Registry())
    header = b"student_id\nS1\n"
    for size in (ROSTER - 1, ROSTER, ROSTER + 1):
        result = await tasks.parse_submissions_endpoint(**args, file=upload("answer.txt", b"answer"),
            roster_file=upload("roster." + ext, header + ((b" " * 65535 + b"\n") * 80)[:size - len(header)]))
        if size <= ROSTER:
            assert result["roster_entries"][0]["stu_id"] == "S1"
        else:
            assert result.status_code == 413 and b"submission_roster_too_large" in result.body
    with pytest.raises(HTTPException) as caught:
        await tasks.parse_submissions_endpoint(**args, file=upload("answer.txt", b"x" * (ANSWER + 1)),
                                               roster_file=None)
    assert caught.value.status_code == 413 and caught.value.detail["max_bytes"] == ANSWER
