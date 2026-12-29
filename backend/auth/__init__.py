"""Auth utilities — JWT encode/decode + bcrypt hashing + FastAPI dependencies.

Token format: HS256 JWT containing {sub: user_id, role: ..., exp: ...}.

Two dependencies are exposed:
  - get_optional_user: returns User or None (used by legacy endpoints to gracefully
    accept anonymous calls when SMARTAI_REQUIRE_AUTH=false).
  - get_current_user: returns User or raises 401 (used by all new endpoints).

Demo tokens (prefix "demo-"): the frontend's "Demo login (no backend)" button sets
a synthetic token like "demo-teacher-alice". This module decodes them into a
synthetic User without needing a backend record. They are disabled by default and
must be explicitly enabled with SMARTAI_ALLOW_DEMO_TOKENS=true.
"""
from __future__ import annotations

import base64
import hashlib
import time
import uuid
from typing import Literal, Optional

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer

from backend.config import settings
from backend.models import User
from backend.state import get_user_store


# OAuth2 bearer scheme. auto_error=False so missing tokens don't 401 here;
# we let the dependency decide.
_oauth2 = OAuth2PasswordBearer(tokenUrl="/auth/login", auto_error=False)


# ─── Password hashing ─────────────────────────────────────────────────────────

_BCRYPT_SHA256_PREFIX = "$smartai-bcrypt-sha256$"


def _password_digest(password: str) -> bytes:
    """Return fixed-width bcrypt input for the documented 128-char contract.

    bcrypt only accepts 72 input bytes. UTF-8 passwords can cross that limit
    well before 72 characters, so new hashes use a SHA-256 pre-hash encoded as
    base64 (44 bytes). The scheme is explicitly tagged; legacy raw bcrypt
    hashes remain verifiable below.
    """
    return base64.b64encode(hashlib.sha256(password.encode("utf-8")).digest())


def hash_password(password: str) -> str:
    encoded = bcrypt.hashpw(_password_digest(password), bcrypt.gensalt()).decode("utf-8")
    return f"{_BCRYPT_SHA256_PREFIX}{encoded}"


def verify_password(password: str, hashed: str) -> bool:
    if not hashed:
        return False
    try:
        if hashed.startswith(_BCRYPT_SHA256_PREFIX):
            encoded_hash = hashed[len(_BCRYPT_SHA256_PREFIX):]
            return bcrypt.checkpw(_password_digest(password), encoded_hash.encode("utf-8"))
        # Backward compatibility for accounts created before the tagged
        # bcrypt-SHA256 scheme. bcrypt 5 rejects values longer than 72 bytes;
        # returning False is the safe legacy behavior for such a credential.
        raw_password = password.encode("utf-8")
        if len(raw_password) > 72:
            return False
        return bcrypt.checkpw(raw_password, hashed.encode("utf-8"))
    except Exception:
        return False


# ─── JWT encode / decode ──────────────────────────────────────────────────────

def create_token(user_id: str, role: str, expires_in_hours: Optional[int] = None, expires_in_minutes: Optional[int] = None, auth_version: int | None = None, session_scope: Literal["public", "private-admin"] = "public", session_id: str | None = None, expires_at: float | None = None) -> str:
    lifetime = expires_in_minutes * 60 if expires_in_minutes is not None else ((expires_in_hours * 3600) if expires_in_hours is not None else settings.jwt_expiry_minutes * 60)
    issued_at = time.time()
    exp = int(issued_at) + lifetime
    if expires_at is not None:
        exp = min(exp, int(expires_at))
    payload = {"sub": user_id, "role": role, "exp": exp, "iat": issued_at, "jti": str(uuid.uuid4())[:12], "session_scope": session_scope}
    if auth_version is not None:
        payload["auth_version"] = int(auth_version)
    if session_id is not None:
        payload["sid"] = session_id
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None


# ─── Demo token decoding ──────────────────────────────────────────────────────

def _decode_demo_token(token: str) -> Optional[User]:
    """Decode a frontend "demo-..." token into a synthetic User.

    Token format: "demo-<role>-<username>" or "demo-<username>" (defaults to teacher).
    """
    if not token.startswith("demo-"):
        return None
    rest = token[len("demo-"):]
    parts = rest.split("-", 1)
    if len(parts) == 2 and parts[0] in ("teacher", "student", "admin"):
        role, username = parts
    else:
        role, username = "teacher", rest
    return User(
        id=f"demo_{username}",
        username=username,
        email=f"{username}@demo.local",
        role=role,  # type: ignore
        password_hash="",
    )


# ─── FastAPI dependencies ─────────────────────────────────────────────────────

def request_session_scope(request: Request | None) -> Literal["public", "private-admin"]:
    return "private-admin" if request is not None and getattr(request.app.state, "private_admin", False) else "public"

def get_optional_user(
    token: Optional[str] = Depends(_oauth2),
    user_store: dict = Depends(get_user_store),
    request: Request = None,
) -> Optional[User]:
    """Return a User if the token is valid; else None.

    If SMARTAI_REQUIRE_AUTH=true and token is missing/invalid, raises 401 here so
    even legacy endpoints become protected.
    """
    if not token:
        if settings.require_auth:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Missing token")
        return None

    # Demo token shortcut — persist the synthetic user so FK-backed resources
    # work. Membership lives in course_enrollments (no course_ids mirror), so a
    # synthetic demo User carries nothing to clobber; we still merge with any
    # existing row to keep its persisted password_hash/created_at rather than
    # overwriting with the empty synthetic values.
    expected_scope = request_session_scope(request)
    demo = _decode_demo_token(token) if settings.allow_demo_tokens and expected_scope == "public" else None
    if demo is not None:
        try:
            existing = user_store.get(demo.id)
            if existing is None:
                user_store[demo.id] = demo
                return demo
            merged = existing.model_copy(
                update={"role": demo.role, "is_active": True}
            )
            user_store[demo.id] = merged
            return merged
        except Exception:
            pass  # Best-effort: if DB isn't ready, the bare synthetic User still works
        return demo

    payload = decode_token(token)
    if payload is None:
        if settings.require_auth:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")
        return None
    token_scope = payload.get("session_scope")
    if token_scope != expected_scope and not (expected_scope == "public" and token_scope is None):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Session belongs to a different service; sign in again")
    user_id = payload.get("sub")
    user = user_store.get(user_id) if user_id else None
    from backend.services.frontier_demo import is_frontier_user
    auth_scope = payload.get("scope", "user")
    if auth_scope not in {"user", "frontier_demo"}:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid token scope")
    if auth_scope == "frontier_demo":
        try:
            valid_demo = (settings.frontier_demo_enabled and expected_scope == "public"
                          and token_scope == "public" and payload.get("role") == "teacher"
                          and is_frontier_user(user) and user.role == "teacher"
                          and float(payload.get("session_exp", 0)) > time.time())
        except (TypeError, ValueError, OverflowError):
            valid_demo = False
        if not valid_demo:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail={"code": "frontier_demo_session_expired"})
    elif is_frontier_user(user):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Invalid token scope")
    # Only existing teacher sessions may retain the pre-scope public format.
    if token_scope is None and user is not None and user.role != "teacher":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Sign in again")
    if user is not None and not user.is_active:
        user = None
    issued_at = payload.get("iat")
    token_auth_version = payload.get("auth_version")
    if user is not None and token_auth_version is not None:
        try:
            if int(token_auth_version) != user.auth_version:
                user = None
        except (TypeError, ValueError):
            user = None
    if user is not None and user.auth_invalid_before is not None:
        try:
            if issued_at is None or float(issued_at) <= user.auth_invalid_before:
                user = None
        except (TypeError, ValueError):
            user = None
    if user is None and settings.require_auth:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if user is not None and payload.get("sid"):
        from backend.db.auth_repository import access_session_is_active
        if not access_session_is_active(payload["sid"], user):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Session expired or revoked")
    return user.model_copy(update={"auth_scope": auth_scope}) if user is not None else None


def get_current_user(request: Request, user: Optional[User] = Depends(get_optional_user)) -> User:
    """Required-auth dependency. Used by all new (auth/users/courses/assignments) endpoints."""
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if user.auth_scope != "user":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="User session required")
    return _check_request_user(request, user)


def _check_request_user(request: Request, user: User) -> User:
    if (user.is_read_only and request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.url.path not in {"/auth/logout", "/auth/activity", "/auth/password-change", "/api/auth/logout", "/api/auth/activity", "/api/auth/password-change"}):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail={"code": "account_read_only", "message": "账号当前为只读，可浏览历史批改任务，暂不能进行此操作。"})
    return user


def get_task_user(request: Request, user: Optional[User] = Depends(get_optional_user)) -> User:
    """The narrow task capability preserves normal account write restrictions."""
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return _check_request_user(request, user)


def get_frontier_cleanup_user(request: Request, token: Optional[str] = Depends(_oauth2)) -> User:
    """Only demo destruction can accept an expired access/session deadline."""
    from backend.services.frontier_demo import cleanup_user
    if request_session_scope(request) != "public":
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Not found")
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Missing demo token")
    return _check_request_user(request, cleanup_user(token))


def require_task_teacher(user: User = Depends(get_task_user)) -> User:
    if user.role != "teacher":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Teacher task access required")
    return user


def require_model_user(user: User = Depends(get_current_user)) -> User:
    if user.role not in {"teacher", "student"}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Personal account required")
    return user


def require_teacher(user: User = Depends(get_current_user)) -> User:
    if user.role != "teacher":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Teacher access required")
    return user


def require_student(user: User = Depends(get_current_user)) -> User:
    if user.role != "student":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Student access required")
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin" or user.is_read_only or user.id.startswith("demo_"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user
