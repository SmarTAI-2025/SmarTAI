"""An upload receipt belongs to the published attempt, not a filename or an HTTP connection."""
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from backend.api import tasks
from backend.db import file_repository, workflow_repository
from backend.services import task_facade
from backend.tests.test_grading_checkpoints import migrated_postgres_when_selected, pg_database  # noqa: F401
from backend.tests.test_submission_incremental import _claim, _registry, _response
from backend.tests.test_task_background_workflows import _seed_task


@pytest.mark.asyncio
async def test_receipt_survives_lost_reply_but_cannot_authorize_or_replay_upload(monkeypatch):
    owner, task = _seed_task(with_question=True)
    other, other_task = _seed_task(with_question=True)
    registry = _registry(monkeypatch, lambda _: _response())
    actor = SimpleNamespace(id=owner, auth_scope="user")
    app = FastAPI()
    app.include_router(tasks.router)
    app.dependency_overrides[tasks.require_teacher] = lambda: actor
    app.dependency_overrides[tasks.get_scoped_expert_registry] = lambda: registry
    revision = workflow_repository.get_live_workflow(task, owner_id=owner).workflow_revision
    url = f"/tasks/{task}/parse_submissions"
    read = f"/tasks/{task}/submission-recognition/input"
    files = {"file": ("S1.txt", b"Student One S1\nAnswer one.", "text/plain")}
    form = {"upload_id": "a" * 32, "expected_workflow_revision": str(revision)}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(url, files=files, data={**form, "upload_id": "bad"})).status_code == 422
        assert (await client.post(url, files=files, data={"upload_id": form["upload_id"]})).status_code == 422
        assert (await client.get(read)).json()["input"] is None
        # A simultaneous identical upload can find a preparing operation.
        # An operation ID alone does not mean the workflow has accepted it.
        with monkeypatch.context() as staging:
            staging.setattr(task_facade, "queue_task_submission_parsing",
                            lambda **kwargs: {"status": "already_running", "job_id": "not-published"})
            assert (await client.post(url, files=files, data=form)).status_code == 409
            assert (await client.get(read)).json()["input"] is None
        first = (await client.post(url, files=files, data=form)).json()
        assert first["status"] == "started"
        job = first["job_id"]
        # Browser resends the body after the server committed but the socket closed.
        for upload_id in ("a" * 32, "b" * 32):
            duplicate = await client.post(url, files=files, data={**form, "upload_id": upload_id})
            assert duplicate.status_code == 409
        receipt = (await client.get(read)).json()["input"]
        assert receipt["job_id"] == job
        assert receipt["upload_receipt"] == {"id": form["upload_id"], "revision": revision, "done": False}
        actor.id = other
        assert (await client.get(read)).status_code in (403, 404)
        assert (await client.get(read.replace(task, other_task))).json()["input"] is None
        actor.id = owner
        await task_facade.run_durable_submission_recognition(_claim(owner, job))
        assert (await client.get(read)).json()["input"]["upload_receipt"] == {
            "id": form["upload_id"], "revision": revision, "done": True,
        }
        assert (await client.post(url, files=files, data=form)).status_code == 409
        assert registry.provider.ainvoke.await_count == 1
        originals = [f for f in file_repository.list_files(owner_id=owner, assignment_id=task)
                     if f.kind == "submission_source"]
        assert [f.size_bytes for f in originals] == [len(files["file"][1])]
        current = task_facade.get_task(task_id=task, owner_id=owner)
        assert current["status"] == "submissions_ready"
        assert current["submission_source_summary"]["parsed"] == 1
        student = next(iter(current["student_data"]))
        edit = await client.put(f"/tasks/{task}/students/{student}/answers/q1", json={
            "expected_workflow_revision": current["workflow_revision"], "content": "Teacher correction",
        })
        assert edit.status_code == 200, edit.text
        assert (await client.post(url, files=files, data=form)).status_code == 409
        current = task_facade.get_task(task_id=task, owner_id=owner)
        assert current["student_data"][student]["stu_ans"][0]["content"] == "Teacher correction"
        assert registry.provider.ainvoke.await_count == 1
        # The same filename, size and even supplied ID never bypass replacement consent.
        changed = {"file": ("S1.txt", b"Student One S1\nAnswer two.", "text/plain")}
        data = {**form, "expected_workflow_revision": str(current["workflow_revision"])}
        assert (await client.post(url, files=changed, data=data)).status_code == 409
        newer = (await client.post(url, files=changed, data={**data, "replace_confirmed": "true"})).json()
        assert newer["job_id"] != job
        assert (await client.get(read)).json()["input"]["upload_receipt"]["revision"] == current["workflow_revision"]
