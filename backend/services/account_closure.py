"""Close accounts only after restart-safe task and object cleanup has finished.

A request blocks login immediately. Username/email are released atomically at
completion, never while old producers might still publish user data.
"""
from __future__ import annotations
import asyncio
import time
import uuid
from sqlalchemy import delete, func, select, update
from backend.db.session import session_scope
from backend.domain.errors import InvalidTransition, NotFound
from backend.db.models import (AccountClosureRecord, BlockedRegistrationEmailRecord, UserRecord,
    AssignmentRecord, KnowledgeDocumentRecord, KnowledgeStorageRecord, StoredFileRecord,
    SourceStorageReservationRecord, EmailVerificationRequestRecord, InviteCodeRecord,
    KnowledgeIngestionRecord, AdminUsageEventRecord, AdminAuditLogRecord)
from backend.services.admin_transactions import lock_administration
from backend.services.email_registration import normalize_email
from backend.storage import get_storage


def _claim(*, frontier_only=False):
    now = time.time()
    with session_scope() as session:
        lock_administration(session)
        candidates = select(AccountClosureRecord).where(
            AccountClosureRecord.status != "completed",
            (AccountClosureRecord.lease_until.is_(None)) | (AccountClosureRecord.lease_until < now),
        )
        if frontier_only:
            candidates = candidates.where(AccountClosureRecord.mode == "frontier_demo")
        # Retry eligibility becomes the queue time after a failed/waiting pass.
        # An old failing guest must not reclaim every poll ahead of ready peers.
        row = session.scalar(candidates.order_by(
            func.coalesce(AccountClosureRecord.lease_until, AccountClosureRecord.created_at),
            AccountClosureRecord.created_at, AccountClosureRecord.id,
        ).limit(1).with_for_update())
        if row is None:
            return None
        row.lease_token = uuid.uuid4().hex
        row.lease_until = now + 120
        return row.id, row.user_id, row.lease_token


def _release(closure_id, token, code=None):
    with session_scope() as session:
        row = session.get(AccountClosureRecord, closure_id)
        if row and row.lease_token == token:
            row.lease_token = None
            row.lease_until = time.time() + 5
            row.error_code = code


def _cleanup_each(items, cleanup):
    """Try independent items in this phase, then require retry before advancing."""
    failure = None
    for item in items:
        try:
            cleanup(item)
        except (NotFound, InvalidTransition, OSError) as exc:
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure


def process_one_closure(*, raise_errors: bool = False, frontier_only: bool = False) -> bool:
    claimed = _claim(frontier_only=frontier_only)
    if claimed is None:
        return False
    closure_id, user_id, token = claimed
    try:
        with session_scope() as session:
            closure = session.get(AccountClosureRecord, closure_id)
            user = session.get(UserRecord, user_id)
            from backend.services.frontier_demo import is_frontier_user
            if closure.mode == "frontier_demo" and user is not None and not is_frontier_user(user):
                raise RuntimeError("invalid_frontier_cleanup_identity")
            task_ids = list(session.scalars(select(AssignmentRecord.id).where(AssignmentRecord.teacher_id == user_id)))
        if task_ids:
            from backend.services.task_facade import delete_task
            _cleanup_each(task_ids, lambda task_id: delete_task(task_id=task_id, owner_id=user_id))
            _release(closure_id, token, "waiting_for_task_cleanup")
            return True
        with session_scope() as session:
            # Stop durable knowledge producers. Publication checks their lease.
            for row in session.scalars(select(KnowledgeIngestionRecord).where(KnowledgeIngestionRecord.owner_id == user_id).with_for_update()):
                row.status = "cancelled"
                row.lease_token = None
                row.lease_expires_at = None
            documents = list(session.scalars(select(KnowledgeDocumentRecord.id).where(KnowledgeDocumentRecord.owner_id == user_id)))
        if documents:
            from backend.db.knowledge_storage_repository import request_document_cleanup
            _cleanup_each(documents, lambda document_id: request_document_cleanup(document_id, user_id))
            _release(closure_id, token, "waiting_for_knowledge_cleanup")
            return True
        with session_scope() as session:
            if (session.scalar(select(KnowledgeStorageRecord.id).where(KnowledgeStorageRecord.owner_id == user_id).limit(1))
                or session.scalar(select(SourceStorageReservationRecord.id).where(((SourceStorageReservationRecord.file_owner_id == user_id) | (SourceStorageReservationRecord.quota_owner_id == user_id))).limit(1))):
                _pending = True
            else:
                _pending = False
            files = [(row.storage_backend, row.storage_key) for row in session.scalars(select(StoredFileRecord).where(StoredFileRecord.owner_id == user_id))]
        if _pending:
            _release(closure_id, token, "waiting_for_upload_cleanup")
            return True
        storage = get_storage()
        from backend.config import settings
        if any(backend != getattr(storage, "name", settings.storage_backend) for backend, _ in files):
            raise RuntimeError("storage_backend_unavailable")
        keys = set(storage.list_keys(f"users/{user_id}/")) | {key for _, key in files}
        _cleanup_each(sorted(keys), storage.delete)
        if storage.list_keys(f"users/{user_id}/"):
            raise RuntimeError("storage_cleanup_pending")
        # Both idempotency and final-admin mutation use the same management lock.
        with session_scope() as session:
            lock_administration(session)
            closure = session.scalar(select(AccountClosureRecord).where(AccountClosureRecord.id == closure_id).with_for_update())
            if closure is None or closure.lease_token != token or (closure.lease_until or 0) <= time.time():
                return True
            user = session.scalar(select(UserRecord).where(UserRecord.id == user_id).with_for_update())
            if user is not None:
                if closure.mode == "frontier_demo" and not is_frontier_user(user):
                    raise RuntimeError("invalid_frontier_cleanup_identity")
                if (session.scalar(select(AssignmentRecord.id).where(AssignmentRecord.teacher_id == user_id).limit(1))
                    or session.scalar(select(KnowledgeDocumentRecord.id).where(KnowledgeDocumentRecord.owner_id == user_id).limit(1))
                    or session.scalar(select(KnowledgeStorageRecord.id).where(KnowledgeStorageRecord.owner_id == user_id).limit(1))
                    or session.scalar(select(SourceStorageReservationRecord.id).where(((SourceStorageReservationRecord.file_owner_id == user_id) | (SourceStorageReservationRecord.quota_owner_id == user_id))).limit(1))):
                    closure.lease_token = None
                    closure.lease_until = time.time() + 5
                    closure.error_code = "waiting_for_upload_cleanup"
                    return True
                email = normalize_email(user.email) if user.email else None
                if closure.mode == "blacklist":
                    if not email:
                        raise ValueError("blacklist_requires_email")
                    if session.get(BlockedRegistrationEmailRecord, email) is None:
                        session.add(BlockedRegistrationEmailRecord(normalized_email=email, created_at=time.time()))
                account_type = "student" if user.role == "student" else "teacher"
                session.execute(delete(EmailVerificationRequestRecord).where(
                    EmailVerificationRequestRecord.account_type == account_type,
                    (EmailVerificationRequestRecord.normalized_username == user.username)
                    | (EmailVerificationRequestRecord.normalized_email == email)))
                if email:
                    session.execute(delete(InviteCodeRecord).where(
                        InviteCodeRecord.email == email, InviteCodeRecord.role == account_type))
                if closure.mode == "frontier_demo":
                    session.execute(delete(AdminUsageEventRecord).where(AdminUsageEventRecord.user_id == user_id))
                else:
                    session.execute(update(AdminUsageEventRecord).where(AdminUsageEventRecord.user_id == user_id).values(user_id="closed_" + uuid.uuid4().hex, dimensions=None))
                from backend.services.shared_keys import DEMO_POOL_ID, POOL_ID, detach_unsettled_key_holds
                detach_unsettled_key_holds(session, user.id, scope=DEMO_POOL_ID if is_frontier_user(user) else POOL_ID)
                session.delete(user)
                session.flush()
            if closure.mode == "frontier_demo":
                # Temporary guests have no permanent closure/audit identity.
                # Ordinary account closure keeps its existing audit contract.
                session.execute(delete(AdminAuditLogRecord).where(
                    (AdminAuditLogRecord.target_user_id == user_id)
                    | (AdminAuditLogRecord.actor_id == user_id)))
                session.delete(closure)
                return True
            requested = session.scalar(select(AdminAuditLogRecord).where(
                AdminAuditLogRecord.target_user_id == user_id,
                AdminAuditLogRecord.action == "account_closure_requested"
            ).order_by(AdminAuditLogRecord.created_at.desc()).limit(1))
            if requested is not None:
                session.add(AdminAuditLogRecord(
                    id=uuid.uuid4().hex, actor_id=requested.actor_id, target_user_id=user_id,
                    action="account_closure_completed", reason=requested.reason, note="",
                    idempotency_key="closure-completed:" + closure_id, request_hash=requested.request_hash,
                    before_state={"status": "pending"}, after_state={"status": "completed", "mode": closure.mode},
                    result="success", created_at=time.time()))
            closure.status = "completed"
            closure.completed_at = time.time()
            closure.error_code = None
            closure.lease_token = None
            closure.lease_until = None
        return True
    except Exception:
        # Exception messages may contain storage paths or credentials.
        _release(closure_id, token, "cleanup_retry_required")
        if raise_errors:
            raise
        return True


async def account_closure_loop(*, frontier_only: bool = False):
    next_scan = 0.0
    while True:
        try:
            def run_pass():
                nonlocal next_scan
                if frontier_only and time.monotonic() >= next_scan:
                    from backend.services.frontier_demo import queue_cleanup
                    queue_cleanup()
                    next_scan = time.monotonic() + 60
                return process_one_closure(frontier_only=frontier_only)
            active_pass = asyncio.create_task(asyncio.to_thread(run_pass))
            try:
                await asyncio.shield(active_pass)
            except asyncio.CancelledError:
                # Cancelling an await does not stop its synchronous file/DB work.
                await active_pass
                raise
        except asyncio.CancelledError:
            raise
        except Exception:
            import logging
            logging.getLogger(__name__).warning("Account cleanup temporarily unavailable; will retry")
        await asyncio.sleep(5)
