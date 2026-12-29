from io import BytesIO
import time
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.api.collections import publish
from backend.auth import create_token
from backend.db import file_repository, source_storage_repository, workflow_repository
from backend.db.models import CollectionMember
from backend.db.session import session_scope
from backend.domain.errors import DomainError
from backend.main import app
from backend.models import TaskGradingSetup
from backend.services.roster_import import parse_email_roster
from backend.services import task_facade
from backend.storage import get_storage
from backend.tests.test_task_background_workflows import _seed_task
from backend.tests.test_task_finalization_contract import _prepared_task


def client(user, role="teacher"):
    return TestClient(app, headers={"Authorization": "Bearer " + create_token(user, role)})


def prepared():
    owner, task = _seed_task(with_question=True)
    setup = TaskGradingSetup(selected_provider_ids=["model"], primary_provider_id="model", knowledge_scope="none")
    workflow = workflow_repository.update_workflow(task, owner_id=owner,
        grading_setup=setup.model_dump(mode="json"), presentation_status="problems_ready")
    return owner, task, workflow.workflow_revision


def test_email_spreadsheet_and_csv():
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", "<sst><si><t>邮箱</t></si></sst>")
        archive.writestr("xl/worksheets/sheet1.xml", """
          <worksheet><sheetData><row><c t="s" r="B1"><v>0</v></c></row>
          <row><c r="B2" t="inlineStr"><is><t>A@EXAMPLE.EDU</t></is></c></row></sheetData></worksheet>""")
    assert parse_email_roster(buf.getvalue(), "list.xlsx") == ["a@example.edu"]
    assert parse_email_roster(b"email,name\na@example.edu,abc\nA@example.edu,def", "roster.csv") == ["a@example.edu"]
    with pytest.raises(DomainError):
        parse_email_roster(b"email\na@example.edu\ninvalid", "list.csv")


def test_issuance_requires_review_and_locks_teacher_input(monkeypatch):
    monkeypatch.setattr("backend.services.grading_input_security.provider_configuration_fingerprint", lambda **kw: "test")
    owner, task = _seed_task()
    with pytest.raises(DomainError):
        publish(task, owner, 0, "model", [])
    owner, task, revision = prepared()
    due = int(time.time() // 60 + 60) * 60
    with pytest.raises(HTTPException):
        publish(task, owner, revision, "model", [], due, due, .5)
    with pytest.raises(HTTPException):
        publish(task, owner, revision, "model", [], due, None, 1.1)
    result = publish(task, owner, revision, "model", ["a@example.edu"], due, due + 60, 0)
    assert len(result["code"]) == 12 and result["late_factor"] == 0
    assert result["allow_student_grading"] is False
    assert publish(task, owner, revision, "model", [], allow_student_grading=True) == result
    assert task_facade.get_task(task_id=task, owner_id=owner)["collection"] == result
    with session_scope() as session:
        assert session.scalars(select(CollectionMember.email)).all() == ["a@example.edu"]
    api = client(owner)
    assert api.post(f"/tasks/{task}/parse_submissions").status_code == 409
    assert api.put(f"/tasks/{task}/students/abc/answers/q1", json={"content": "edit"}).status_code == 409


def test_completion_retains_original_and_only_owner_can_remove():
    seeded = _prepared_task()
    owner, task = seeded["owner_id"], seeded["task_id"]
    f = file_repository.save_file(storage=get_storage(), owner_id=owner, kind="problem_source",
        original_name="test.txt", content=b"example", assignment_id=task)
    with session_scope() as session:
        assert source_storage_repository.enqueue_finalized_source_cleanup_in_session(session,
            owner_id=owner, assignment_id=task, grading_run_id=seeded["run_id"],
            final_result_version=1, finalized_at=time.time()) is None
    assert get_storage().exists(f.storage_key)
    stranger, _ = _seed_task()
    path = "/tasks/source-storage/originals/" + f.id
    assert client(stranger).delete(path).status_code == 404
    assert client(owner).delete(path).status_code == 200
    assert not get_storage().exists(f.storage_key)
    assert source_storage_repository.source_quota_usage(owner).used_bytes == 0
