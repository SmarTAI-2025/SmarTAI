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


def at_publication(session, task_id, owner, setup, questions):
    from backend.knowledge.snapshots import freeze_in_session
    from backend.services.grading_input_security import provider_configuration_fingerprint
    from backend.services.task_facade import _selected_knowledge
    provider = provider_configuration_fingerprint(owner_id=owner, selected_provider_ids=setup["selected_provider_ids"])
    ids = sorted(_selected_knowledge(task_id, owner)) if setup.get("knowledge_scope") != "none" else []
    return signature(setup, questions, provider, freeze_in_session(session, owner, ids) if ids else [])


def route_signature(offer, connection, effort):
    # Keys can rotate. The grading model, interface and effective effort cannot.
    return digest([connection.provider_type, connection.endpoint_identity, connection.base_url,
                   connection.wire_protocol, offer.model, effort or offer.reasoning_effort])


def managed_offers(session, selected):
    from backend.services.shared_connections import active_offers, published_configs
    managed = [pid for pid in selected if pid.startswith(("sg_", "sm_"))]
    if not managed:
        return
    configs = {config.shared_model_id: config for config in published_configs(include_legacy=True)}
    for pid in managed:
        config = configs.get(pid)
        if not config:
            raise VersionConflict(code="collection_grading_basis_changed")
        name, effort = config.display_name, config.reasoning_effort
        offers = active_offers(session, public_name=name, effort=effort, legacy=pid.startswith("sm_"))
        if not offers:
            raise VersionConflict(code="collection_grading_basis_changed")
        yield pid, name, effort, offers


def freeze_shared_routes(session, task_id, selected):
    from backend.db.shared_key_models import SharedKeyPool
    from backend.services.shared_connections import prioritized_keys, public_model_id
    from backend.services.shared_keys import POOL_ID
    for pid, name, effort, offers in managed_offers(session, selected):
        pool = session.get(SharedKeyPool, POOL_ID, with_for_update=True)
        if not pool:
            raise VersionConflict(code="collection_grading_basis_changed")
        first = prioritized_keys(pool, public_model_id(name), (key.id for key, _, _ in offers))[0]
        _, offer, connection = next(row for row in offers if row[0].id == first)
        session.add(CollectionEvidence(assignment_id=task_id, key=digest(["shared_route", pid]),
            data={"hash": route_signature(offer, connection, effort)}))


def locked_route(session, provider_id, task_id=None):
    from backend.services.grading_checkpoints import current_checkpoints
    task_id = task_id or (getattr(current_checkpoints(), "manifest", None) or {}).get("collection_task")
    if not task_id:
        return None
    saved = session.get(CollectionEvidence, (task_id, digest(["shared_route", provider_id])))
    if not saved:
        raise VersionConflict(code="collection_grading_basis_changed")
    return saved.data["hash"]


def require_basis(task_id, setup, questions, manifest):
    current = signature(setup, questions, manifest["provider_configuration_fingerprint"],
        manifest["knowledge_content_versions"])
    with session_scope() as session:
        if current != session.scalar(select(TaskCollection.grading_basis).where(TaskCollection.assignment_id == task_id)):
            raise VersionConflict(code="collection_grading_basis_changed")
        for pid, _, effort, offers in managed_offers(session, setup["selected_provider_ids"]):
            required = locked_route(session, pid, task_id)
            if not any(route_signature(offer, conn, effort) == required for _, offer, conn in offers):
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
