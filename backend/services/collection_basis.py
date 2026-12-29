"""Immutable, assignment-scoped inputs shared by all personal grading intents."""
import hashlib
import json
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select, update

from backend.db.models import AssignmentRecord, CollectionEvidence, TaskCollection
from backend.db.session import session_scope
from backend.domain.errors import VersionConflict


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


@lru_cache(maxsize=1)
def engine():
    # Include provider adapters and the grading harness, not just template files.
    root = Path(__file__).resolve().parents[1]
    paths = [p for folder in ("skills", "prompts", "agents", "llm", "tools", "knowledge", "services", "domain")
             for p in (root / folder).rglob("*") if p.is_file() and p.suffix in {".py", ".txt", ".jinja", ".md"}]
    return digest([(str(p.relative_to(root)), hashlib.sha256(p.read_bytes()).hexdigest()) for p in sorted(paths)])


def signature(setup, questions, provider, refs):
    from backend.services.programming_runs import runtime_identity
    return digest(dict(engine=engine(), runtime=runtime_identity(), setup=setup, provider=provider,
        questions=[q.model_dump(mode="json") for q in sorted(questions, key=lambda q: q.id)], knowledge=refs))


def at_publication(task_id, owner, setup, questions):
    from backend.knowledge.snapshots import freeze_documents
    from backend.services.grading_input_security import provider_configuration_fingerprint
    from backend.services.task_facade import _selected_knowledge
    provider = provider_configuration_fingerprint(owner_id=owner, selected_provider_ids=setup["selected_provider_ids"])
    ids = sorted(_selected_knowledge(task_id, owner)) if setup.get("knowledge_scope") != "none" else []
    return signature(setup, questions, provider, freeze_documents(owner, ids) if ids else [])


def require_basis(task_id, setup, questions, manifest):
    current = signature(setup, questions, manifest["provider_configuration_fingerprint"],
        manifest["knowledge_content_versions"])
    with session_scope() as session:
        if current != session.scalar(select(TaskCollection.grading_basis).where(TaskCollection.assignment_id == task_id)):
            raise VersionConflict(code="collection_grading_basis_changed")


def pin(task_id, key, value=None):
    """First writer wins, including an empty result. No model call under a lock."""
    with session_scope() as session:
        if value is not None:
            session.execute(update(TaskCollection).where(TaskCollection.assignment_id == task_id)
                .values(grading_basis=TaskCollection.grading_basis))
        if not session.scalar(select(AssignmentRecord.id).where(AssignmentRecord.id == task_id,
                AssignmentRecord.deletion_requested_at.is_(None))):
            raise VersionConflict(code="task_deleted")
        record = session.get(CollectionEvidence, (task_id, key))
        if record:
            return record.data
        if value is not None:
            session.add(CollectionEvidence(assignment_id=task_id, key=key, data=value))
        return value


def require_material(manifest, kind, q_id, value):
    task_id = manifest.get("collection_task")
    if task_id:
        item = {"hash": digest(value)}
        if pin(task_id, digest([kind, q_id]), item) != item:
            raise VersionConflict(code="collection_grading_basis_changed")


async def shared_retrieval(manifest, query, k, scope, load):
    """Freeze the ordered citations, then resolve bytes through live document permissions."""
    from starlette.concurrency import run_in_threadpool
    from backend.knowledge.retriever import resolve_scope, live_references
    from backend.knowledge.index import INDEX_CACHE
    from backend.tools.knowledge import KnowledgeChunk
    from backend.services.grading_checkpoints import CheckpointWriteError

    task = manifest["collection_task"]
    key = digest(["rag", query, k])
    try:
        owner, _, refs = await run_in_threadpool(resolve_scope, scope)
        if not owner or refs != manifest["knowledge_content_versions"]:
            raise VersionConflict()
        saved = await run_in_threadpool(pin, task, key)
        if saved is None:
            chunks = await load()
            rows = [dict(source=c.source, score=c.score, citation=c.citation, sha=digest(c.content)) for c in chunks]
            saved = await run_in_threadpool(pin, task, key, rows)
        index = await run_in_threadpool(INDEX_CACHE.get, owner, refs)
        output = []
        for row in saved:
            citation = row["citation"]
            chunk = index.chunks[index.positions[citation["chunk_id"]]]
            if chunk.document_id != citation["document_id"] or digest(chunk.content) != row["sha"]:
                raise VersionConflict()
            output.append(KnowledgeChunk(content=chunk.content, source=row["source"], score=row["score"], citation=citation))
        visible = await run_in_threadpool(live_references, owner, refs)
        if any(ref["document_id"] not in visible for ref in refs):
            raise VersionConflict()
        return output
    except Exception as exc:
        raise CheckpointWriteError("collection_knowledge_unavailable") from exc
