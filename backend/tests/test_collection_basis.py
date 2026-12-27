"""No external models: real provider selection and real frozen document index."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.api.collections import publish
from backend.db import workflow_repository as workflows
from backend.db.knowledge_repository import set_task_documents
from backend.db.models import CollectionEvidence
from backend.db.session import session_scope
from backend.db.shared_key_models import SharedKeyModelOffer
from backend.domain.errors import VersionConflict
from backend.knowledge.retriever import PersistentKnowledgeRetriever
from backend.models import TaskGradingSetup
from backend.services import collection_basis, grading_checkpoints
from backend.services.model_quota import ModelQuotaError
from backend.services.shared_keys import select_route
from backend.tests.shared_pool_fixtures import seed_model
from backend.tests.test_knowledge_retrieval_versions import document
from backend.tests import test_student_work as personal
from backend.tests.test_student_work import group
from backend.tests.test_teacher_collection import submitted
from backend.tests.test_task_collection import prepared


def configured(owner, task, provider_id, knowledge="none"):
    setup = TaskGradingSetup(selected_provider_ids=[provider_id], primary_provider_id=provider_id,
                             knowledge_scope=knowledge)
    w = workflows.update_workflow(task, owner_id=owner, grading_setup=setup.model_dump(mode="json"))
    publish(task, owner, w.workflow_revision, "recognition", [])


@pytest.mark.parametrize("change", ["effort", "model"])
def test_same_public_name_does_not_authorize_a_different_upstream(monkeypatch, change):
    owner, task, _ = prepared()
    config, _ = seed_model(monkeypatch)
    configured(owner, task, config.shared_model_id)
    monkeypatch.setattr(grading_checkpoints, "current_checkpoints",
        lambda: SimpleNamespace(manifest={"collection_task": task}))
    selected = select_route(config=config)
    with session_scope() as session:
        offer = session.scalar(select(SharedKeyModelOffer))
        if change == "effort":
            offer.reasoning_effort = "high"
        else:
            offer.model = "different"
    with pytest.raises(ModelQuotaError):
        select_route(config=config)
    # Same model with another Key is eligible for failover.
    seed_model(monkeypatch, secret="another-test-key")
    replacement = select_route(config=config)
    assert replacement.id != selected.id
    assert replacement.config.model == selected.config.model
    assert replacement.config.reasoning_effort == selected.config.reasoning_effort


@pytest.fixture
def with_knowledge(monkeypatch):
    def prepare():
        owner, task, _ = prepared()
        doc = document(owner, ["Newton force theorem", "Newton force and motion"])
        set_task_documents(assignment_id=task, owner_id=owner, document_ids=[doc.id])
        setup = TaskGradingSetup(selected_provider_ids=["test-provider"], primary_provider_id="test-provider",
                                 knowledge_scope="all_task_docs")
        w = workflows.update_workflow(task, owner_id=owner, grading_setup=setup.model_dump(mode="json"))
        return owner, task, w.workflow_revision
    monkeypatch.setattr(personal, "prepared", prepare)


@pytest.mark.asyncio
async def test_publication_with_rag_pins_order_and_reuses_existing_chunks(with_knowledge, group):
    from backend.db.models import CollectionMember
    owner, task, _, _ = group
    from backend.tests.test_task_collection import client
    selection = client(owner).put("/assignments/" + task + "/knowledge-documents", json={"document_ids": []})
    assert selection.status_code == 409 and "collection_inputs_locked" in selection.text

    def start(sid):
        api, path = submitted(group, sid)
        row, = api.get(path).json()["rows"]
        result = api.post(path+"/grade", json={"revision": row["revision"]})
        assert result.is_success, result.text
        with session_scope() as session:
            run = session.get(CollectionMember, (task, sid+"@example.edu")).run_id
        return workflows.get_run_setup(run).input_manifest, "grading-run:" + run
    from asyncio import to_thread
    manifest, scope = await to_thread(start, "first")
    second, other_scope = await to_thread(start, "second")
    query = "Newton force"
    async def load():
        return await PersistentKnowledgeRetriever().retrieve(query, 3, scope=scope)
    async def unexpected():
        pytest.fail("A second student must use the same evidence")
    first = await collection_basis.shared_retrieval(manifest, query, 3, scope, load)
    assert len(first) == 2
    assert first == await collection_basis.shared_retrieval(second, query, 3, other_scope, unexpected)
    with session_scope() as session:
        rows = session.scalar(select(CollectionEvidence)).data
        assert all("content" not in row for row in rows)
    collection_basis.require_material(manifest, "test_suite", "q1", ["same tests"])
    with pytest.raises(VersionConflict):
        collection_basis.require_material(manifest, "test_suite", "q1", ["different tests"])

