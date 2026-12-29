import asyncio
import io
import time
import zipfile

import pymupdf
import pytest

from backend.db import submission_upload_repository, workflow_repository
from backend.db.models import CollectionMember, TaskCollection
from backend.db.session import session_scope
from backend.domain.errors import LeaseLost, RecognitionError, ValidationError
from backend.services import recognition_artifacts
from backend.services.workflow_worker import LeasedOperation, WorkflowWorker
from backend.tests.test_student_work import (
    client,
    group,
    recognize,
    root,
    student_work,
    submission_uploads,
    upload,
)


@pytest.mark.parametrize("archive", [False, True])
def test_student_pdf(group, archive, monkeypatch):
    owner, task, code, _ = group
    api = client("first", "student")
    path = root + "/" + task
    assert api.post(root + "/join", json=code).is_success
    with pymupdf.open() as doc:
        doc.new_page().insert_text(
            (50, 50), "Question 1: I wrote my solution to this question here. It has a complete proof."
        )
        body = doc.tobytes()
    name, media = "answer.pdf", "application/pdf"
    if archive:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr(name, body)
        name, media, body = "handin.zip", "application/zip", buf.getvalue()
    resp = api.post(
        path + "/upload",
        data=dict(revision=0, provider_id="test-provider"),
        files={"file": (name, body, media)},
    )
    assert resp.status_code == 202, resp.text
    verified = []
    verify = recognition_artifacts._verified_original

    def check(source, binding, teacher):
        verified.append((source, binding, teacher))
        return verify(source, binding, teacher)

    monkeypatch.setattr(recognition_artifacts, "_verified_original", check)
    recognize(owner, task, "first")
    (row,) = api.get(path).json()["rows"]
    assert len(row["answers"]) == 1
    source, binding, teacher = verified[0]
    assert source.content_type == "application/pdf"
    with pytest.raises(RecognitionError, match="recognition_source_mismatch"):
        verify(source.model_copy(update={"content_type": "image/png"}), binding, teacher)
    if archive:
        with pytest.raises(RecognitionError, match="recognition_source_mismatch"):
            verify(source.model_copy(update={"original_name": "other.pdf"}), binding, teacher)
    assert api.delete("/tasks/source-storage/originals/" + row["original_id"]).is_success
    assert not verify(source, binding, teacher)


def test_stale_recognizer_cannot_adopt_reclaimed_lease_after_staging(group, monkeypatch):
    owner, task, code, _ = group
    api = client("first", "student")
    path = root + "/" + task
    assert api.post(root + "/join", json=code).is_success
    assert upload(api, path).is_success
    stage = submission_upload_repository.stage_revision
    replacement = None

    def reclaim(**kwargs):
        nonlocal replacement
        revision = stage(**kwargs)
        op = kwargs["operation"]
        with session_scope() as session:
            session.get(workflow_repository.WorkflowOperationRecord, op.id).lease_expires_at = time.time() - 1
        replacement = workflow_repository.claim_operation(op.id, owner_id=owner, worker_id="test", lease_seconds=120)
        return revision

    with monkeypatch.context() as m:
        m.setattr(submission_upload_repository, "stage_revision", reclaim)
        with pytest.raises(LeaseLost):
            recognize(owner, task, "first")
    current = workflow_repository.get_operation(replacement.id, owner_id=owner)
    assert current.status == "running" and current.lease_token == replacement.lease_token
    assert current.checkpoint_stage == "submission_staged"
    asyncio.run(student_work.run_student_recognition(LeasedOperation(replacement, worker_id="test", lease_seconds=120)))
    assert api.get(path).json()["rows"][0]["recognition"] == "completed"


@pytest.mark.parametrize("remove_original", [False, True])
def test_failed_recognition_stops_and_retry_requires_authorization(group, monkeypatch, remove_original):
    owner, task, code, _ = group
    teacher = client(owner)
    api = client("first", "student")
    path = root + "/" + task

    def row():
        return api.get(path).json()["rows"][0]

    assert api.post(root + "/join", json=code).is_success
    assert upload(api, path).is_success
    original = row()

    async def fail(*args, **kwargs):
        raise ValidationError(code="provider_zero_quota")

    async def drain():
        worker = WorkflowWorker(handlers={"student_recognition": student_work.run_student_recognition})
        assert await worker.poll_once() == 1
        await asyncio.gather(*worker._in_flight)
        assert await worker.poll_once() == 0

    with monkeypatch.context() as m:
        m.setattr(submission_uploads, "parse_student_answer_sources", fail)
        asyncio.run(drain())
    assert row()["recognition"] == "failed"
    with session_scope() as session:
        session.get(TaskCollection, task).hard_due = time.time() - 1
    url = "/tasks/" + task + "/collection/first/review"
    rev = row()["revision"]

    def retry(version, acknowledge=True):
        return api.post(
            path + "/retry-recognition",
            data={"provider_id": "test-provider", "revision": version, "acknowledge_cost": acknowledge},
        )

    assert retry(rev).status_code == 409
    grant = {"until": (int(time.time()) // 60 + 10) * 60, "revision": rev}
    assert teacher.post(url, data=grant).is_success
    assert row()["locked"] and row()["can_edit"]
    assert upload(api, path, b"changed", rev + 1).status_code == 409
    assert not retry(rev + 1, False).is_success
    assert not retry(rev).is_success
    with session_scope() as session:
        session.get(CollectionMember, (task, "first@example.edu")).review_until = time.time() - 1
    assert retry(rev + 1).status_code == 409
    grant["revision"] += 1
    assert teacher.post(url, data=grant).is_success
    if remove_original:
        assert api.delete("/tasks/source-storage/originals/" + original["original_id"]).is_success
        assert row()["original_id"] is None
        assert teacher.get("/tasks/" + task + "/collection").json()["rows"][0]["original_id"] is None
        assert retry(rev + 2).status_code == 409
        assert teacher.post(url, data=dict(grant, revision=rev + 2)).status_code == 409
        return
    assert retry(rev + 2).status_code == 202
    assert not retry(rev + 2).is_success
    recognize(owner, task, "first")
    after = row()
    assert after["recognition"] == "completed"
    assert after["submitted"] == original["submitted"] and after["uploaded"] == original["uploaded"]
    assert after["original_id"] == original["original_id"]
    assert not retry(after["revision"]).is_success
