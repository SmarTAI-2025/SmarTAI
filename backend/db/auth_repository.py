from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from contextlib import contextmanager
from threading import RLock
from typing import Iterator, Literal

from sqlalchemy import func, select

from backend.auth import create_token, verify_password
from backend.db.models import InviteCodeRecord, RefreshSessionRecord, UserRecord
from backend.db.session import session_scope as database_session
from backend.analytics.admin_usage import record_usage_event_in_session
from backend.models import User
from backend.config import settings


class AuthRepositoryError(ValueError):
    pass


# PostgreSQL row locks provide cross-process serialization. SQLite ignores
# SELECT ... FOR UPDATE, so a small striped lock set supplies the equivalent
# guarantee inside the application process used for local development/tests.
_USER_AUTH_LOCKS = tuple(RLock() for _ in range(64))


def _user_auth_lock_for(user_id: str) -> RLock:
    prefix = hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:8]
    return _USER_AUTH_LOCKS[int(prefix, 16) % len(_USER_AUTH_LOCKS)]


@contextmanager
def user_auth_lock(user_id: str) -> Iterator[None]:
    lock = _user_auth_lock_for(user_id)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _session_is_active(record: RefreshSessionRecord | None, user: User | UserRecord, now: float) -> bool:
    return bool(
        record is not None and record.user_id == user.id and user.is_active
        and record.revoked_at is None and record.expires_at > now
        and record.last_used_at + settings.session_idle_minutes * 60 > now
        and (user.auth_invalid_before is None or record.created_at > user.auth_invalid_before)
    )


def access_session_is_active(session_id: str, user: User) -> bool:
    with database_session() as session:
        record = session.scalar(select(RefreshSessionRecord).where(RefreshSessionRecord.token_hash == session_id))
        return _session_is_active(record, user, time.time())


def _session_access(user: User, raw_hash: str, last_activity: float, session_scope: Literal["public", "private-admin"]) -> str:
    return create_token(user.id, user.role, auth_version=user.auth_version, session_scope=session_scope,
                        session_id=raw_hash, expires_in_minutes=settings.session_idle_minutes,
                        expires_at=last_activity + settings.session_idle_minutes * 60)


def renew_active_session(session_id: str, user: User, *, session_scope: Literal["public", "private-admin"]) -> str | None:
    """Explicit browser activity renews a live, revocable session without cookies.

    Polling and cookie restoration never touch last_used_at. Recheck the user
    under the same lock used by password reset and administrative revocation.
    """
    with user_auth_lock(user.id):
        with database_session() as session:
            current = _locked_user(session, user.id)
            if current is None or current.auth_version != user.auth_version:
                return None
            record = session.scalar(select(RefreshSessionRecord).where(
                RefreshSessionRecord.token_hash == session_id).with_for_update())
            now = time.time()
            if not _session_is_active(record, current, now):
                return None
            record.last_used_at = now
            return _session_access(_user_from_record(current), session_id, now, session_scope)


def revoke_access_session(session_id: str, user_id: str) -> None:
    with user_auth_lock(user_id):
        with database_session() as session:
            _locked_user(session, user_id)
            record = session.scalar(select(RefreshSessionRecord).where(
                RefreshSessionRecord.token_hash == session_id,
                RefreshSessionRecord.user_id == user_id).with_for_update())
            if record is not None and record.revoked_at is None:
                record.revoked_at = time.time()


def adopt_legacy_session(user: User, *, days: int, session_scope: Literal["public", "private-admin"]) -> tuple[str, str] | None:
    """Upgrade an unexpired, already authenticated pre-idle JWT on real input."""
    with user_auth_lock(user.id):
        with database_session() as session:
            current = _locked_user(session, user.id)
            if (current is None or not current.is_active or current.auth_version != user.auth_version
                    or current.auth_invalid_before != user.auth_invalid_before):
                return None
            now = time.time()
            raw = _add_refresh_session(session, user_id=user.id, days=days, now=now, session_scope=session_scope)
            return raw, _session_access(_user_from_record(current), _hash_token(raw), now, session_scope)


def _canonical_email(email: str | None) -> str:
    if not email:
        return ""
    normalized = email.strip().casefold()
    local, separator, domain = normalized.rpartition("@")
    if not separator:
        return normalized
    return f"{local}@{domain.rstrip('.')}"


def _user_from_record(record: UserRecord) -> User:
    # Membership lives in course_enrollments; User carries no course_ids mirror.
    return User(
        id=record.id,
        username=record.username,
        email=record.email or "",
        role=record.role,  # type: ignore[arg-type]
        password_hash=record.password_hash,
        created_at=record.created_at,
        is_active=record.is_active,
        is_read_only=record.is_read_only,
        auth_invalid_before=record.auth_invalid_before,
        auth_version=record.auth_version,
    )


def create_invite(*, invited_by: str, email: str | None, role: str, course_id: str | None, expires_in_hours: int) -> InviteCodeRecord:
    now = time.time()
    code = secrets.token_urlsafe(9).upper()
    normalized_email = _canonical_email(email)
    record = InviteCodeRecord(code=code, email=normalized_email or None, role=role, course_id=course_id,
                              invited_by=invited_by, created_at=now, expires_at=now + expires_in_hours * 3600)
    with database_session() as session:
        session.add(record)
    return record


def identity_scope(role: str):
    # The historical teacher sign-in also handles the private admin redirect.
    return UserRecord.role == "student" if role == "student" else UserRecord.role != "student"


def _ensure_unique_identity(session, *, username: str, email: str, role: str = "teacher") -> None:
    normalized_email = _canonical_email(email)
    from backend.db.models import BlockedRegistrationEmailRecord
    if normalized_email and session.get(BlockedRegistrationEmailRecord, normalized_email) is not None:
        raise AuthRepositoryError("Registration unavailable")
    if session.scalar(select(UserRecord).where(identity_scope(role), UserRecord.username == username)) is not None:
        raise AuthRepositoryError("Username already exists")
    if normalized_email and session.scalar(
        select(UserRecord).where(identity_scope(role), func.lower(UserRecord.email) == normalized_email)
    ) is not None:
        raise AuthRepositoryError("Email already exists")


def _persist_user(*, session, username: str, email: str, password_hash: str,
                  role: str, now: float) -> User:
    normalized_email = _canonical_email(email)
    user = User(id=f"u_{uuid.uuid4().hex[:10]}", username=username, email=normalized_email,
                role=role, password_hash=password_hash, created_at=now)
    session.add(UserRecord(id=user.id, username=user.username, email=user.email or None,
                           role=user.role, password_hash=user.password_hash,
                           is_active=True, created_at=user.created_at, updated_at=now))
    session.flush()  # materialize the row so FK references in the same txn succeed on SQLite
    record_usage_event_in_session(
        session,
        event_name="account_created",
        user_id=user.id,
        role=user.role,
        occurred_at=now,
    )
    return user


def register_without_invite(*, username: str, email: str, password_hash: str,
                            role: str = "teacher") -> User:
    """Register a development account with a non-admin public role."""
    if role not in ("teacher", "student"):
        raise AuthRepositoryError("Invalid registration role")
    email = _canonical_email(email)
    now = time.time()
    with database_session() as session:
        _ensure_unique_identity(session, username=username, email=email, role=role)
        return _persist_user(session=session, username=username, email=email,
                             password_hash=password_hash, role=role, now=now)


def register_with_invite(*, username: str, email: str, role: str, password_hash: str, invite_code: str | None) -> User:
    email = _canonical_email(email)
    now = time.time()
    with database_session() as session:
        if not invite_code:
            raise AuthRepositoryError("Invitation code required")
        invite = session.scalar(select(InviteCodeRecord).where(InviteCodeRecord.code == invite_code).with_for_update())
        if invite is None or invite.used_at is not None or invite.expires_at <= now:
            raise AuthRepositoryError("Invalid or expired invite code")
        if invite.email and _canonical_email(invite.email) != email:
            raise AuthRepositoryError("Invite email does not match")
        effective_role = invite.role
        if effective_role not in ("teacher", "student", "admin"):
            raise AuthRepositoryError("Invalid invite role")
        _ensure_unique_identity(session, username=username, email=email, role=effective_role)
        user = _persist_user(session=session, username=username, email=email,
                             password_hash=password_hash, role=effective_role, now=now)
        # Flush the new user row before pointing the invite at it, so SQLite's
        # immediate foreign-key check on the subsequent UPDATE sees the parent.
        session.flush()
        invite.used_at = now
        invite.used_by = user.id
        # A student invite with a pre-bound course enrolls the new user on
        # registration. Done in THIS session (not via course_repository.enroll,
        # which opens a separate session that cannot see the uncommitted user
        # row) so the enrollment commits atomically with the user + invite use.
        if effective_role == "student" and invite.course_id:
            from backend.db.models import CourseEnrollmentRecord, CourseRecord
            course = session.get(CourseRecord, invite.course_id)
            if course is not None:
                existing = session.scalar(
                    select(CourseEnrollmentRecord).where(
                        CourseEnrollmentRecord.course_id == invite.course_id,
                        CourseEnrollmentRecord.student_id == user.id,
                    )
                )
                if existing is None:
                    session.add(CourseEnrollmentRecord(
                        course_id=invite.course_id, student_id=user.id, enrolled_at=now
                    ))
        return user


def _locked_user(session, user_id: str) -> UserRecord | None:
    return session.scalar(
        select(UserRecord).where(UserRecord.id == user_id).with_for_update()
    )


def _add_refresh_session(session, *, user_id: str, days: int, now: float, session_scope: Literal["public", "private-admin"] = "public") -> str:
    # Hash the entire namespaced credential: changing its scope cannot select
    # the same persisted row. No migration or new secret is required.
    raw = session_scope + "." + secrets.token_urlsafe(48)
    session.add(RefreshSessionRecord(
        id=uuid.uuid4().hex,
        user_id=user_id,
        token_hash=_hash_token(raw),
        created_at=now,
        last_used_at=now,
        expires_at=now + days * 86400,
    ))
    return raw


def create_refresh_session(user_id: str, days: int) -> str:
    """Create a refresh session while serialized with password invalidation."""
    with user_auth_lock(user_id):
        with database_session() as session:
            user = _locked_user(session, user_id)
            if user is None or not user.is_active:
                raise AuthRepositoryError("User unavailable")
            return _add_refresh_session(
                session,
                user_id=user_id,
                days=days,
                now=time.time(),
            )


def authenticate_and_create_session(
    username: str,
    password: str,
    days: int,
    *,
    account_type: str = "teacher",
    login_type: Literal["username", "email"] = "username",
    session_scope: Literal["public", "private-admin"] = "public",
) -> tuple[str, User, str] | None:
    """Verify credentials and issue both tokens under the user's auth lock.

    Creating the access token before releasing the row lock is intentional: a
    concurrent password reset can then only happen before verification (and the
    old password fails) or afterwards (and its invalidation marker revokes both
    tokens issued here).
    """
    # Import locally because registration also uses this repository. Reuse its
    # canonicalization, but never apply registration domain eligibility to login.
    if login_type == "email":
        from backend.services.email_registration import normalize_email

        try:
            identity = normalize_email(username)
        except ValueError:
            return None
        identity_filter = func.lower(func.trim(UserRecord.email)).in_((identity, f"{identity}."))
    elif login_type == "username":
        identity = username
        identity_filter = UserRecord.username == identity
    else:
        return None
    with database_session() as session:
        user_ids = session.scalars(select(UserRecord.id).where(identity_scope(account_type), identity_filter).limit(2)).all()
    # Historical noncanonical duplicates must never select an arbitrary account.
    if len(user_ids) != 1:
        return None
    user_id = user_ids[0]

    with user_auth_lock(user_id):
        with database_session() as session:
            user_record = _locked_user(session, user_id)
            if user_record is None:
                return None
            if login_type == "email":
                try:
                    current_identity = normalize_email(user_record.email or "")
                except ValueError:
                    return None
            else:
                current_identity = user_record.username
            if (
                (user_record.role == "student") != (account_type == "student")
                or current_identity != identity
                or not user_record.is_active
                or not verify_password(password, user_record.password_hash)
            ):
                return None
            now = time.time()
            refresh = _add_refresh_session(
                session,
                user_id=user_id,
                days=days,
                now=now,
                session_scope=session_scope,
            )
            user = _user_from_record(user_record)
            access = _session_access(user, _hash_token(refresh), now, session_scope)
            record_usage_event_in_session(
                session,
                event_name="login_success",
                user_id=user.id,
                role=user.role,
                occurred_at=now,
            )
            return refresh, user, access


def refresh_session_matches_scope(raw: str, session_scope: str) -> bool:
    return raw.startswith(session_scope + ".") or (session_scope == "public" and "." not in raw)


def rotate_refresh_session(raw: str, days: int, *, session_scope: Literal["public", "private-admin"] = "public") -> tuple[str, User, str] | None:
    if not refresh_session_matches_scope(raw, session_scope):
        return None
    token_hash = _hash_token(raw)
    # Resolve the lock key without retaining a transaction while waiting on the
    # process lock. The record is re-read and locked in the real transaction.
    with database_session() as session:
        user_id = session.scalar(
            select(RefreshSessionRecord.user_id).where(
                RefreshSessionRecord.token_hash == token_hash
            )
        )
    if user_id is None:
        return None

    with user_auth_lock(user_id):
        with database_session() as session:
            user_record = _locked_user(session, user_id)
            if user_record is None or not user_record.is_active:
                return None
            if "." not in raw and user_record.role != "teacher":
                return None
            record = session.scalar(
                select(RefreshSessionRecord)
                .where(RefreshSessionRecord.token_hash == token_hash)
                .with_for_update()
            )
            now = time.time()
            if not _session_is_active(record, user_record, now):
                return None
            record.revoked_at = now
            new_raw = _add_refresh_session(
                session,
                user_id=user_id,
                days=days,
                now=now,
                session_scope=session_scope,
            )
            # Restoring a tab or reacting to a polling 401 is not user activity.
            new_record = session.scalar(select(RefreshSessionRecord).where(
                RefreshSessionRecord.token_hash == _hash_token(new_raw)))
            new_record.last_used_at = record.last_used_at
            user = _user_from_record(user_record)
            access = _session_access(user, _hash_token(new_raw), record.last_used_at, session_scope)
            return new_raw, user, access


def revoke_refresh_session(raw: str | None) -> None:
    if not raw:
        return
    token_hash = _hash_token(raw)
    with database_session() as session:
        user_id = session.scalar(
            select(RefreshSessionRecord.user_id).where(
                RefreshSessionRecord.token_hash == token_hash
            )
        )
    if user_id is None:
        return
    with user_auth_lock(user_id):
        with database_session() as session:
            user_record = _locked_user(session, user_id)
            if user_record is None:
                return
            record = session.scalar(
                select(RefreshSessionRecord)
                .where(RefreshSessionRecord.token_hash == token_hash)
                .with_for_update()
            )
            if record is not None and record.revoked_at is None:
                record.revoked_at = time.time()


def revoke_all_refresh_sessions(session, user_id: str, *, now: float | None = None) -> None:
    """Revoke active sessions in a transaction holding the user's auth lock."""
    revoked_at = now if now is not None else time.time()
    session.query(RefreshSessionRecord).filter(
        RefreshSessionRecord.user_id == user_id,
        RefreshSessionRecord.revoked_at.is_(None),
    ).update({RefreshSessionRecord.revoked_at: revoked_at}, synchronize_session=False)
