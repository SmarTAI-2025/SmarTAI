"""Normalized education domain ORM records.

Single source of truth for the course → assignment → submission → grading →
review → release workflow. The legacy ``tasks`` / ``grading_jobs`` JSON-payload
aggregates and the ``users.course_ids`` compatibility mirror are intentionally
absent: membership is read only from ``course_enrollments`` and every editable
record carries an optimistic-lock ``version`` column so concurrent writes are
rejected at the database predicate rather than by application memory.

JSON is used only for bounded leaf data (test cases, score steps, expert
traces, progress counters, reference answers, parsed metadata). Question
collections, student collections, and whole grading results are never embedded
as JSON aggregates — each is its own normalized row.
"""
from __future__ import annotations

import time
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.base import Base


# ─── Identity (retained, LLM-independent) ─────────────────────────────────────


class UserRecord(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    real_name: Mapped[str | None] = mapped_column(String(128))
    student_number: Mapped[str | None] = mapped_column(String(128))
    # teacher | student | admin. Checked in SQL so a buggy insert cannot store
    # an unknown role even if the application layer skips validation.
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="teacher")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        default=True, server_default=text("true"), nullable=False
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )
    is_read_only: Mapped[bool] = mapped_column(default=False, server_default=text("false"), nullable=False)
    auth_invalid_before: Mapped[float | None] = mapped_column(Float, nullable=True)
    auth_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))

    __table_args__ = (
        Index("ix_users_username", "role", "username", unique=True),
        Index("ix_users_email", "role", "email", unique=True),
        CheckConstraint(
            "role IN ('teacher', 'student', 'admin')", name="ck_users_role"
        ),
    )


class InviteCodeRecord(Base):
    __tablename__ = "invite_codes"

    code: Mapped[str] = mapped_column(String(128), primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="teacher")
    # Optional course pre-binding for student invites: registration auto-enrolls.
    course_id: Mapped[str | None] = mapped_column(
        ForeignKey("courses.id", ondelete="SET NULL"), nullable=True, index=True
    )
    invited_by: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    used_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    used_by: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "role IN ('teacher', 'student', 'admin')", name="ck_invite_codes_role"
        ),
    )


class RefreshSessionRecord(Base):
    __tablename__ = "refresh_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    last_used_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    revoked_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class RegistrationInviteRecord(Base):
    """Single-use admission only; independent of roles, quotas and legacy invites."""

    __tablename__ = "registration_invites"

    code_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    used_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class EmailVerificationRequestRecord(Base):
    """One-time email verification state for public teacher registration."""

    __tablename__ = "email_verification_requests"
    __table_args__ = (
        Index("ix_email_verification_requests_email", "normalized_email"),
        Index("ix_email_verification_requests_created_at", "created_at"),
        CheckConstraint(
            "delivery_status IN ('pending', 'sent', 'failed')",
            name="ck_email_verification_delivery_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_type: Mapped[str] = mapped_column(String(16), nullable=False, default="teacher", server_default="teacher")
    normalized_username: Mapped[str] = mapped_column(String(128), nullable=False)
    normalized_email: Mapped[str] = mapped_column(String(320), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    resend_available_at: Mapped[float] = mapped_column(Float, nullable=False)
    superseded_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    verified_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    delivery_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    last_delivery_error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    registration_invite_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)


class PasswordResetRequestRecord(Base):
    """One-time password reset state for an existing account."""

    __tablename__ = "password_reset_requests"
    __table_args__ = (
        Index("ix_password_reset_requests_created_at", "created_at"),
        CheckConstraint(
            "delivery_status IN ('pending', 'sent', 'failed')",
            name="ck_password_reset_delivery_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    resend_available_at: Mapped[float] = mapped_column(Float, nullable=False)
    superseded_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    consumed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    delivery_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default="pending"
    )
    last_delivery_error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)


class PasswordResetRateEventRecord(Base):
    """Enumeration-safe hourly counters without plaintext identity data."""

    __tablename__ = "password_reset_rate_events"
    __table_args__ = (
        Index("ix_password_reset_rate_events_email_created", "email_digest", "created_at"),
        Index("ix_password_reset_rate_events_ip_created", "source_ip_digest", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    source_ip_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, index=True
    )


class AdminAuditLogRecord(Base):
    """Durable, non-sensitive audit trail for private administrator actions.

    The record deliberately stores state summaries rather than passwords,
    reset tokens, prompts, or provider credentials.  ``idempotency_key`` and
    ``request_hash`` make status/session operations safe to replay from a
    flaky admin client without duplicating the side effect.
    """

    __tablename__ = "admin_audit_logs"
    __table_args__ = (
        UniqueConstraint(
            "actor_id", "idempotency_key", name="uq_admin_audit_actor_idempotency"
        ),
        Index("ix_admin_audit_logs_created_at", "created_at"),
        Index("ix_admin_audit_logs_target_created", "target_user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(80), nullable=False)
    note: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    before_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    after_state: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[str] = mapped_column(String(32), nullable=False, default="success")
    response_body: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class AdminUsageEventRecord(Base):
    """Append-only product usage facts used by the private metrics API.

    The event row intentionally has no foreign key to ``users``: metrics must
    remain useful after an account is removed, and historical events must not
    be cascaded away with identity data.  Dimensions contain bounded,
    non-sensitive labels only (never prompts, tokens, or credentials).
    """

    __tablename__ = "admin_usage_events"
    __table_args__ = (
        Index("ix_admin_usage_events_occurred_at", "occurred_at"),
        Index("ix_admin_usage_events_name_occurred", "event_name", "occurred_at"),
        Index("ix_admin_usage_events_user_occurred", "user_id", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    occurred_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    provider: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    dimensions: Mapped[dict | None] = mapped_column(JSON, nullable=True)


# ─── LLM provider config (retained) ───────────────────────────────────────────


class ByokConnectionRecord(Base):
    __tablename__ = "byok_connections"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(1024))
    endpoint_identity: Mapped[str] = mapped_column(String(1024), nullable=False)
    wire_protocol: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255))
    encrypted_api_key: Mapped[str] = mapped_column(Text, nullable=False)
    nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    key_version: Mapped[int] = mapped_column(Integer, nullable=False)
    credential_provider_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    rpm: Mapped[int] = mapped_column(Integer, nullable=False)
    models: Mapped[list[dict]] = mapped_column(JSON, nullable=False)
    catalog_status: Mapped[str] = mapped_column(String(32), nullable=False)
    catalog_revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    adaptive_limits: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class ByokModelLimit(Base):
    __tablename__ = "byok_model_limits"
    __table_args__ = (UniqueConstraint("connection_id", "model", name="uq_byok_limit_model"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    connection_id: Mapped[str] = mapped_column(ForeignKey("byok_connections.id", ondelete="CASCADE"), nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    rpm: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    concurrency_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    adaptive_limits: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class ProviderConfigRecord(Base):
    __tablename__ = "provider_configs"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "provider_type", "wire_protocol", "endpoint_identity", "model", "route_variant",
            name="uq_provider_configs_route_variant",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    base_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    endpoint_identity: Mapped[str] = mapped_column(String(1024), nullable=False)
    wire_protocol: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    byok_connection_id: Mapped[str | None] = mapped_column(
        ForeignKey("byok_connections.id", name="fk_provider_configs_byok_connection", ondelete="CASCADE"),
        index=True,
    )
    reasoning_effort: Mapped[str | None] = mapped_column(String(16))
    byok_catalog_entry: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    byok_saved_preset: Mapped[bool] = mapped_column(default=True, server_default=text("true"), nullable=False)
    route_variant: Mapped[str] = mapped_column(String(96), nullable=False, server_default="legacy")
    encrypted_api_key: Mapped[str | None] = mapped_column(Text)
    nonce: Mapped[str | None] = mapped_column(String(128))
    key_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    enabled: Mapped[bool] = mapped_column(
        default=True, server_default=text("true"), nullable=False
    )
    max_concurrent: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    rpm: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    adaptive_limits: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unverified"
    )
    last_checked_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    verification_error_code: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    image_capability_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unverified", server_default="unverified")
    image_checked_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    image_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


class SharedProviderAdmissionRecord(Base):
    __tablename__ = "shared_provider_admission"
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    adaptive_limits: Mapped[dict] = mapped_column(JSON, nullable=False)


class SharedProviderImageRecord(Base):
    """Per-user evidence only. Never stores a shared API key or endpoint override."""
    __tablename__ = "shared_provider_image_evidence"
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    provider_type: Mapped[str] = mapped_column(String(32), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="unverified")
    checked_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


class ProviderPreferenceRecord(Base):
    """Owner-scoped model preference used by single-model product flows."""

    __tablename__ = "provider_preferences"

    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    default_provider_id: Mapped[str | None] = mapped_column(
        ForeignKey("provider_configs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


# ─── Course → enrollment ──────────────────────────────────────────────────────


# Specialized OCR credentials are deliberately not LLM provider configs.
class OCRProviderCredentialRecord(Base):
    """Encrypted credentials for a specialized, owner-only OCR provider.

    This table is intentionally separate from ``provider_configs``: OCR
    ingestion is not an LLM expert and these records must never enter the
    shared expert pool or its default selector.
    """

    __tablename__ = "ocr_provider_credentials"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "provider_type",
            name="uq_ocr_provider_credentials_owner_provider",
        ),
        CheckConstraint(
            "provider_type = 'baidu_unlimited_ocr'",
            name="ck_ocr_provider_credentials_provider_type",
        ),
        CheckConstraint(
            "verification_status IN "
            "('unverified', 'credentials_verified', 'failed')",
            name="ck_ocr_provider_credentials_verification_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_type: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_api_key: Mapped[str] = mapped_column(Text, nullable=False)
    api_key_nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    encrypted_secret_key: Mapped[str] = mapped_column(Text, nullable=False)
    secret_key_nonce: Mapped[str] = mapped_column(String(128), nullable=False)
    secret_key_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="unverified"
    )
    last_checked_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    verification_error_code: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


# Course and enrollment records follow the provider-specific credential table.
class CourseRecord(Base):
    __tablename__ = "courses"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    code: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    teacher_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


class CourseEnrollmentRecord(Base):
    __tablename__ = "course_enrollments"
    __table_args__ = (
        # Membership has exactly one row per (course, student); a student cannot
        # be enrolled twice and the table is the authorization source for every
        # student-facing assignment/submission read.
        UniqueConstraint("course_id", "student_id", name="uq_course_enrollments_course_student"),
    )

    course_id: Mapped[str] = mapped_column(
        ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True
    )
    student_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    enrolled_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


# ─── Assignment → questions + knowledge selection ─────────────────────────────


class AssignmentRecord(Base):
    __tablename__ = "assignments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    course_id: Mapped[str] = mapped_column(
        ForeignKey("courses.id", ondelete="CASCADE"), nullable=False, index=True
    )
    teacher_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # draft -> ready -> published -> closed -> archived (CheckConstraint below).
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft", index=True)
    due_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )
    published_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    # A delete request is immediately hidden from product reads, while the
    # durable task-delete worker retains the parent until every physical
    # object has been confirmed absent.
    deletion_requested_at: Mapped[float | None] = mapped_column(
        Float, nullable=True, index=True
    )
    # Optimistic-lock version: every editable update must match the expected
    # value in its WHERE clause and bump it, so a stale client write is a 409
    # rather than a silent last-writer-wins overwrite.
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'ready', 'published', 'closed', 'archived')",
            name="ck_assignments_status",
        ),
    )


class TaskCollection(Base):
    __tablename__ = "task_collections"
    assignment_id: Mapped[str] = mapped_column(ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True)
    soft_due: Mapped[int | None] = mapped_column(BigInteger)
    hard_due: Mapped[int | None] = mapped_column(BigInteger)
    late_factor: Mapped[float] = mapped_column(Float)
    grading_basis: Mapped[str | None] = mapped_column(String(64))
    show_prepared_rubric: Mapped[bool] = mapped_column(Boolean, default=False)
    show_rubric: Mapped[bool] = mapped_column(Boolean, default=False)
    allow_student_grading: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    has_roster: Mapped[bool] = mapped_column(Boolean)
    published_at: Mapped[float] = mapped_column(Float, default=time.time)


class CollectionEvidence(Base):
    __tablename__ = "collection_evidence"
    assignment_id: Mapped[str] = mapped_column(ForeignKey("task_collections.assignment_id", ondelete="CASCADE"), primary_key=True)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    data: Mapped[dict | list] = mapped_column(JSON)


class CollectionMember(Base):
    """One membership per task. Answers, scores and originals stay in their existing tables."""
    __tablename__ = "collection_members"
    assignment_id: Mapped[str] = mapped_column(ForeignKey("task_collections.assignment_id", ondelete="CASCADE"), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), primary_key=True)
    # Matches the task's submission and grading IDs even after login removal.
    student_id: Mapped[str | None] = mapped_column(String(64), index=True)
    review_until: Mapped[int | None] = mapped_column(BigInteger)
    confirmed_revision: Mapped[int | None] = mapped_column(Integer)
    on_roster: Mapped[bool] = mapped_column(Boolean, default=False)
    joined_at: Mapped[float | None] = mapped_column(Float)
    uploaded_at: Mapped[float | None] = mapped_column(Float)
    submitted_at: Mapped[float | None] = mapped_column(Float)
    recognition_id: Mapped[str | None] = mapped_column(String(64))
    original_id: Mapped[str | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("grading_runs.id", ondelete="SET NULL"))
    revision: Mapped[int] = mapped_column(Integer, default=0)
    __table_args__ = (UniqueConstraint("assignment_id", "student_id", name="uq_collection_member"),)


class AssignmentQuestionRecord(Base):
    __tablename__ = "assignment_questions"
    __table_args__ = (
        # A revision of a question keeps the same q_id but is a new row; the
        # (assignment, q_id, version) triple is unique so historical grading
        # results still point at the exact question text they were graded on.
        UniqueConstraint(
            "assignment_id", "q_id", "version",
            name="uq_assignment_questions_assignment_qid_version",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    q_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Stable display order independent of insertion order; reordering updates
    # this column without rewriting question identity.
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    number: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    stem: Mapped[str] = mapped_column(Text, nullable=False, default="")
    criterion: Mapped[str] = mapped_column(Text, nullable=False, default="")
    max_score: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    # Bounded leaf JSON: a teacher/LLM reference answer, sandbox test cases,
    # and parsed source metadata. Never a collection of sibling questions.
    reference_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    test_cases: Mapped[list | None] = mapped_column(JSON, nullable=True)
    source: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


class AssignmentKnowledgeDocumentRecord(Base):
    """Teacher's selection of up to three ready personal documents per assignment.

    Selection is assignment-scoped (replaces the legacy task-scoped
    task_knowledge_documents) and owner-scoped through the assignment's teacher.
    """

    __tablename__ = "assignment_knowledge_documents"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "document_id",
            name="uq_assignment_knowledge_documents_assignment_doc",
        ),
    )

    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True
    )
    document_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), primary_key=True
    )
    # Presentation provenance required by the Figma grading-setup surface.
    # Content still lives only in KnowledgeDocumentRecord; this records how the
    # document was attached and whether it is backed by Course Library metadata.
    source_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, default="upload"
    )
    library_material_id: Mapped[str | None] = mapped_column(
        ForeignKey("course_materials.id", ondelete="SET NULL"), nullable=True
    )
    selected_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


# ─── Submission → immutable revisions → answers ──────────────────────────────


class SubmissionRecord(Base):
    __tablename__ = "submissions"
    __table_args__ = (
        # One current submission per (assignment, student). Resubmission creates
        # a new immutable revision and repoints current_revision_id; it never
        # inserts a second submission row.
        UniqueConstraint("assignment_id", "student_id", name="uq_submissions_assignment_student"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Task-local identity; legacy online submissions may still use a user ID.
    # Ownership/lifecycle are enforced by the assignment and revision FKs.
    student_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    current_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("submission_revisions.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


class SubmissionRevisionRecord(Base):
    __tablename__ = "submission_revisions"
    __table_args__ = (
        # Immutable revision numbering: (submission, revision_number) cannot
        # collide, so a regrade or audit can always address a specific revision.
        UniqueConstraint(
            "submission_id", "revision_number",
            name="uq_submission_revisions_submission_number",
        ),
        CheckConstraint(
            "source IN ('online', 'teacher_import')",
            name="ck_submission_revisions_source",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    submission_id: Mapped[str] = mapped_column(
        ForeignKey("submissions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # "online" (student web form) | "teacher_import" (batch archive) — both flow
    # through the same revision pipeline so there is one data chain, not two.
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="online")
    file_name: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class SubmissionAnswerRecord(Base):
    __tablename__ = "submission_answers"
    __table_args__ = (
        # Review can temporarily assign two distinct answers to one question.
        UniqueConstraint(
            "revision_id", "answer_key",
            name="uq_submission_answers_revision_identity",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    answer_key: Mapped[str] = mapped_column(String(64), nullable=False, default=lambda: f"answer_{uuid.uuid4().hex}")
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("submission_revisions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    question_id: Mapped[str] = mapped_column(
        ForeignKey("assignment_questions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    q_id: Mapped[str] = mapped_column(String(64), nullable=False)
    number: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Recognition flags (handwriting/parse issues) carried from the extractor.
    flag: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


# ─── GradingRun → frozen revisions → results → reviews ───────────────────────


class GradingRunRecord(Base):
    __tablename__ = "grading_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    teacher_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Empty for ordinary class batches. Personal runs freeze just this student.
    collection_student: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    # queued -> running -> completed | partial_failed | failed | cancelled.
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    # Durable lease: only the worker that claimed the row may write terminal
    # results, and only while the lease has not expired. lease_owner is the
    # worker identity; lease_expiry is the absolute deadline; heartbeat updates
    # lease_expiry. A late worker whose lease lapsed is rejected by predicate.
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    lease_expiry: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    last_heartbeat_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_submissions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_submissions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_submissions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    started_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    execution_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    active_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    completed_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    # Teacher release timestamp. Null until the teacher explicitly releases the
    # run; students see results only after this is set, so a completed run is
    # not automatically visible. Decoupling "graded" from "released" matches the
    # design's "学生只能读取已发布结果" rule.
    released_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'partial_failed', "
            "'failed', 'cancelled')",
            name="ck_grading_runs_status",
        ),
        # Partial unique index: at most one *active* run per assignment. Active
        # = status in the non-terminal set. The dialect-specific migration
        # materializes this with a WHERE clause; the ORM metadata declares the
        # named unique index so the constraint is visible to tooling and tests.
        Index(
            "ux_grading_runs_active_per_assignment",
            "assignment_id", "collection_student",
            unique=True,
            sqlite_where=text(
                "status IN ('queued', 'running')"
            ),
            postgresql_where=text(
                "status IN ('queued', 'running')"
            ),
        ),
    )


class GradingRunSubmissionRecord(Base):
    """Frozen (run, submission_revision) pair graded by a run.

    The revision snapshot is captured at run creation so a regrade of a later
    revision cannot retroactively change what a prior run graded.
    """

    __tablename__ = "grading_run_submissions"
    __table_args__ = (
        UniqueConstraint(
            "grading_run_id", "submission_revision_id",
            name="uq_grading_run_submissions_run_revision",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    grading_run_id: Mapped[str] = mapped_column(
        ForeignKey("grading_runs.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    submission_revision_id: Mapped[str] = mapped_column(
        ForeignKey("submission_revisions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # Task-local identity; legacy online submissions may still use a user ID.
    # Ownership/lifecycle are enforced by the assignment and revision FKs.
    student_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class GradingRunEventRecord(Base):
    """Persisted progress event for a grading run.

    Frontend recovers run progress by polling these rows; the in-process
    reporter is an optimization, not the source of truth.
    """

    __tablename__ = "grading_run_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    grading_run_id: Mapped[str] = mapped_column(
        ForeignKey("grading_runs.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="info")
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Bounded progress counter payload (phase, totals, completed units).
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class GradeResultRecord(Base):
    """One graded (run, revision, question) triple.

    ``ai_*`` columns are immutable once written — a teacher review never
    overwrites them; the display value comes from the latest TeacherReview.
    Failure states (``failed`` / ``needs_review``) are explicit and never
    masquerade as a real zero score.
    """

    __tablename__ = "grade_results"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    grading_run_id: Mapped[str] = mapped_column(
        ForeignKey("grading_runs.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    submission_revision_id: Mapped[str] = mapped_column(
        ForeignKey("submission_revisions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    question_id: Mapped[str] = mapped_column(
        ForeignKey("assignment_questions.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    # Task-local identity; legacy online submissions may still use a user ID.
    # Ownership/lifecycle are enforced by the assignment and revision FKs.
    student_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    q_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # ai_* are the immutable original LLM outputs.
    ai_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    ai_max_score: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    ai_comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ai_steps: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    ai_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    ai_expert_results: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    ai_synthesis_method: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requires_review: Mapped[bool] = mapped_column(
        default=False, server_default=text("false"), nullable=False
    )
    review_reasons: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Immutable audit facts captured when the AI result is first persisted.
    # Teacher decisions may resolve ``requires_review``/``review_reasons`` but
    # must never erase why the result originally entered the review queue.
    initial_requires_review: Mapped[bool] = mapped_column(
        default=False, server_default=text("false"), nullable=False
    )
    initial_review_reasons: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list
    )
    # graded | failed | needs_review. Only ``failed`` has no usable score and
    # blocks release. A scored ``needs_review`` row remains in the review queue
    # while its AI value is used by default unless the teacher overrides it.
    result_status: Mapped[str] = mapped_column(String(32), nullable=False, default="graded")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )

    __table_args__ = (
        UniqueConstraint(
            "grading_run_id", "submission_revision_id", "question_id",
            name="uq_grade_results_run_revision_question",
        ),
        CheckConstraint(
            "result_status IN ('graded', 'failed', 'needs_review')",
            name="ck_grade_results_status",
        ),
    )


class TeacherReviewRecord(Base):
    """Teacher adjustment of a GradeResult.

    The latest effective review for a result supplies the display score/comment;
    the AI original (GradeResult.ai_*) is preserved for audit. Students see
    reviewed values only after the run is released.
    """

    __tablename__ = "teacher_reviews"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    grade_result_id: Mapped[str] = mapped_column(
        ForeignKey("grade_results.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    teacher_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    previous_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    previous_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_score: Mapped[float] = mapped_column(Float, nullable=False)
    new_comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    comment: Mapped[str] = mapped_column(Text, nullable=False, default="")
    confirmed: Mapped[bool] = mapped_column(
        default=False, server_default=text("false"), nullable=False
    )
    # Monotonic within one grade result. This is the primary ordering key;
    # wall-clock timestamps are audit metadata and may move backwards.
    review_sequence: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)

    __table_args__ = (
        UniqueConstraint(
            "grade_result_id", "review_sequence",
            name="uq_teacher_reviews_result_sequence",
        ),
    )


# ─── Stored files ─────────────────────────────────────────────────────────────


class StoredFileRecord(Base):
    """File metadata linked to an assignment, a submission revision, or a
    knowledge document via explicit nullable FK columns (replaces task_id)."""

    __tablename__ = "stored_files"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    original_name: Mapped[str] = mapped_column(String(512), nullable=False)
    storage_backend: Mapped[str] = mapped_column(String(64), nullable=False, default="local")
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    # Raw task originals use a quota owner distinct from the access-control
    # owner. A student-owned legacy submission, for example, is charged to the
    # teacher who owns its assignment. Derived artifacts and knowledge files
    # keep this null and source_quota_bytes=0.
    source_quota_owner_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    source_quota_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    availability_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="available",
        server_default="available", index=True,
    )
    availability_reason: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    lifecycle_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cleanup_operation_id: Mapped[str | None] = mapped_column(
        ForeignKey("workflow_operations.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    cleanup_final_result_version: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    cleanup_requested_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    cleanup_last_attempt_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    cleanup_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cleanup_claim_token: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    cleanup_claimed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    replacement_claim_group_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    replacement_claim_expires_at: Mapped[float | None] = mapped_column(
        Float, nullable=True
    )
    # New originals retain the quota-credit group that admitted them until a
    # workflow generation atomically adopts (or abandons) that group.
    replacement_group_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    unavailable_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Explicit resource links instead of a generic task_id. Exactly one of the
    # business FKs is expected to be set per file (enforced in application code;
    # kept nullable here so a knowledge-only upload that predates a document row
    # can still be recorded).
    assignment_id: Mapped[str | None] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), nullable=True, index=True
    )
    submission_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("submission_revisions.id", ondelete="CASCADE"),
        nullable=True, index=True,
    )
    knowledge_document_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)

    __table_args__ = (
        CheckConstraint(
            "source_quota_bytes >= 0",
            name="ck_stored_files_source_quota_bytes_nonnegative",
        ),
        CheckConstraint(
            "lifecycle_revision >= 0 AND cleanup_attempt_count >= 0",
            name="ck_stored_files_source_lifecycle_counters_nonnegative",
        ),
        CheckConstraint(
            "availability_status IN ('available', 'cleanup_pending', 'unavailable')",
            name="ck_stored_files_availability_status",
        ),
        CheckConstraint(
            "availability_reason IS NULL OR availability_reason IN "
            "('task_finalized', 'task_deleted', 'replaced', 'missing', "
            "'storage_delete_failed')",
            name="ck_stored_files_availability_reason",
        ),
        CheckConstraint(
            "(replacement_claim_group_id IS NULL AND "
            "replacement_claim_expires_at IS NULL) OR "
            "(replacement_claim_group_id IS NOT NULL AND "
            "replacement_claim_expires_at IS NOT NULL)",
            name="ck_stored_files_replacement_claim_consistency",
        ),
        CheckConstraint(
            "(source_quota_owner_id IS NULL AND source_quota_bytes = 0) OR "
            "(source_quota_owner_id IS NOT NULL AND source_quota_bytes >= 0)",
            name="ck_stored_files_source_quota_owner_consistency",
        ),
        Index(
            "ix_stored_files_source_quota_status",
            "source_quota_owner_id", "availability_status",
        ),
        Index(
            "ix_stored_files_assignment_source_status",
            "assignment_id", "availability_status", "kind",
        ),
    )


class SourceStorageReservationRecord(Base):
    """Durable quota charge before a raw object becomes a StoredFile row.

    A reservation remains charged if a write outcome or orphan deletion cannot
    be confirmed. Its paired delayed workflow operation is the restart-safe
    garbage collector for that exact UUID storage key.
    """

    __tablename__ = "source_storage_reservations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation_id: Mapped[str] = mapped_column(
        ForeignKey("workflow_operations.id", ondelete="RESTRICT"),
        nullable=False, unique=True, index=True,
    )
    file_owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    quota_owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    submission_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey("submission_revisions.id", ondelete="RESTRICT"),
        nullable=True, index=True,
    )
    source_lifecycle_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    original_name: Mapped[str] = mapped_column(String(512), nullable=False)
    storage_backend: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requested_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    replacement_group_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    replacement_credit_bytes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    purpose: Mapped[str] = mapped_column(
        String(32), nullable=False, default="upload", server_default="upload"
    )
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="reserved", server_default="reserved"
    )
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cleanup_claim_token: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    cleanup_claimed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)

    __table_args__ = (
        CheckConstraint(
            "requested_bytes >= 0 AND replacement_credit_bytes >= 0 "
            "AND retry_count >= 0 "
            "AND source_lifecycle_epoch >= 0",
            name="ck_source_storage_reservations_counters_nonnegative",
        ),
        CheckConstraint(
            "purpose IN ('upload', 'orphan_cleanup', 'artifact_write')",
            name="ck_source_storage_reservations_purpose",
        ),
        CheckConstraint(
            "state IN ('reserved', 'object_written', 'cleanup_pending')",
            name="ck_source_storage_reservations_state",
        ),
        CheckConstraint(
            "length(kind) BETWEEN 1 AND 64",
            name="ck_source_storage_reservations_kind",
        ),
        CheckConstraint(
            "(kind = 'submission' AND submission_revision_id IS NOT NULL) OR "
            "(kind <> 'submission' AND submission_revision_id IS NULL) OR "
            "(purpose = 'artifact_write' AND submission_revision_id IS NOT NULL)",
            name="ck_source_storage_reservations_revision_link",
        ),
        Index(
            "ix_source_storage_reservations_owner_expiry",
            "quota_owner_id", "expires_at",
        ),
    )


# ─── Knowledge documents & chunks (retained) ──────────────────────────────────


class KnowledgeDocumentRecord(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint("owner_id", "sha256", name="uq_knowledge_documents_owner_sha256"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stored_file_id: Mapped[str | None] = mapped_column(
        ForeignKey("stored_files.id", ondelete="SET NULL"), nullable=True, unique=True
    )
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    original_name: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="processing", index=True)
    parser_version: Mapped[str] = mapped_column(String(64), nullable=False, default="v1")
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ingestion_summary: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


class KnowledgeChunkRecord(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "content_version", "chunk_index", name="uq_knowledge_chunks_version_index"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content_version: Mapped[str] = mapped_column(String(64), nullable=False, default="legacy", server_default="legacy")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_metadata: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class KnowledgeIngestionRecord(Base):
    __tablename__ = "knowledge_ingestions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    configuration: Mapped[dict] = mapped_column(JSON, default=dict)
    total_pages: Mapped[int] = mapped_column(Integer, default=0)
    extra_reserved: Mapped[int] = mapped_column(Integer, default=0)
    next_chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[float] = mapped_column(Float, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, default=time.time, index=True)


class KnowledgePageRecord(Base):
    __tablename__ = "knowledge_pages"
    __table_args__ = (UniqueConstraint("ingestion_id", "page_number", name="uq_knowledge_page"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ingestion_id: Mapped[str] = mapped_column(ForeignKey("knowledge_ingestions.id", ondelete="CASCADE"), index=True)
    page_number: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(32), default="unprocessed", index=True)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    operation: Mapped[dict] = mapped_column(JSON, default=dict)
    extra_allowed: Mapped[bool] = mapped_column(Boolean, default=False)
    extra_reserved: Mapped[bool] = mapped_column(Boolean, default=False)


class KnowledgeEvidenceRecord(Base):
    __tablename__ = "knowledge_evidence"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("knowledge_documents.id", ondelete="CASCADE"), index=True)
    page_id: Mapped[str] = mapped_column(ForeignKey("knowledge_pages.id", ondelete="CASCADE"), index=True)
    identity_key: Mapped[str] = mapped_column(String(64), index=True)
    # Compressed, bounded per-page evidence shares the document's transactional
    # deletion fence. It cannot leave untracked objects after a late write.
    content: Mapped[bytes] = mapped_column(LargeBinary)
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)


class KnowledgeStorageRecord(Base):
    """Durable quota/lifecycle ledger for one canonical knowledge object.

    The row exists before object I/O and normal lifecycle code deletes it only
    after exact-key deletion succeeds (or the backend proves the key absent).
    An administrative User CASCADE is the exceptional account-removal path and
    must first run storage cleanup; the separately pre-created, non-FK orphan
    guard still survives that cascade and reconciles any late PUT.
    """

    __tablename__ = "knowledge_storage_records"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="SET NULL"),
        nullable=True, unique=True, index=True,
    )
    stored_file_id: Mapped[str | None] = mapped_column(
        ForeignKey("stored_files.id", ondelete="SET NULL"),
        nullable=True, unique=True, index=True,
    )
    origin_assignment_id: Mapped[str | None] = mapped_column(
        ForeignKey("assignments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    retention_policy: Mapped[str] = mapped_column(
        String(32), nullable=False, default="retained", server_default="retained", index=True
    )
    state: Mapped[str] = mapped_column(
        String(32), nullable=False, default="reserved", server_default="reserved", index=True
    )
    original_name: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_backend: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    cleanup_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    cleanup_operation_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    reservation_expires_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    unattached_expires_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    available_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    cleanup_requested_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    cleanup_last_attempt_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    cleanup_retry_at: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    cleanup_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    cleanup_claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cleanup_claimed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    writer_claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    writer_claimed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    writer_heartbeat_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    writer_lease_expires_at: Mapped[float | None] = mapped_column(
        Float, nullable=True, index=True
    )
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )

    __table_args__ = (
        UniqueConstraint(
            "owner_id", "sha256", name="uq_knowledge_storage_owner_sha256"
        ),
        CheckConstraint(
            "retention_policy IN ('retained', 'task_only')",
            name="ck_knowledge_storage_retention_policy",
        ),
        CheckConstraint(
            "state IN ('reserved', 'available', 'cleanup_pending')",
            name="ck_knowledge_storage_state",
        ),
        CheckConstraint(
            "size_bytes >= 0 AND cleanup_attempt_count >= 0",
            name="ck_knowledge_storage_counters_nonnegative",
        ),
        CheckConstraint(
            "cleanup_reason IS NULL OR cleanup_reason IN "
            "('explicit_delete', 'task_unreferenced', 'task_deleted', "
            "'task_attach_failed', 'upload_abandoned', 'upload_write_failed', "
            "'upload_integrity_failed', 'storage_delete_failed')",
            name="ck_knowledge_storage_cleanup_reason",
        ),
        CheckConstraint(
            "(cleanup_claim_token IS NULL AND cleanup_claimed_at IS NULL) OR "
            "(cleanup_claim_token IS NOT NULL AND cleanup_claimed_at IS NOT NULL)",
            name="ck_knowledge_storage_claim_consistency",
        ),
        CheckConstraint(
            "(writer_claim_token IS NULL AND writer_claimed_at IS NULL AND "
            "writer_heartbeat_at IS NULL AND writer_lease_expires_at IS NULL) OR "
            "(writer_claim_token IS NOT NULL AND writer_claimed_at IS NOT NULL AND "
            "writer_heartbeat_at IS NOT NULL AND writer_lease_expires_at IS NOT NULL)",
            name="ck_knowledge_storage_writer_claim_consistency",
        ),
        CheckConstraint(
            "(state = 'cleanup_pending' AND cleanup_operation_id IS NOT NULL) OR "
            "(state <> 'cleanup_pending' AND cleanup_operation_id IS NULL)",
            name="ck_knowledge_storage_operation_consistency",
        ),
        Index(
            "ix_knowledge_storage_owner_state",
            "owner_id", "state",
        ),
        Index(
            "ix_knowledge_storage_cleanup_scan",
            "state", "cleanup_retry_at", "cleanup_claimed_at",
        ),
    )


class KnowledgeStorageOrphanGuardRecord(Base):
    """Permanent exact-key reconciliation for an expired upload writer.

    ``owner_id`` intentionally has no user FK: deleting an account must not
    erase the only durable guard against a late object-store PUT. Keys are
    opaque and contain no original filename.
    """

    __tablename__ = "knowledge_storage_orphan_guards"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    storage_backend: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    writer_claim_token: Mapped[str] = mapped_column(String(64), nullable=False)
    next_check_at: Mapped[float] = mapped_column(Float, nullable=False, index=True)
    last_attempt_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)

    __table_args__ = (
        CheckConstraint(
            "attempt_count >= 0",
            name="ck_knowledge_orphan_guards_attempt_nonnegative",
        ),
        CheckConstraint(
            "(claim_token IS NULL AND claimed_at IS NULL) OR "
            "(claim_token IS NOT NULL AND claimed_at IS NOT NULL)",
            name="ck_knowledge_orphan_guards_claim_consistency",
        ),
        Index(
            "ix_knowledge_orphan_guards_scan",
            "next_check_at", "claimed_at",
        ),
    )


# ─── Course library metadata (document/file content stays canonical) ─────────────


class CourseMaterialGroupRecord(Base):
    """Owner-scoped folder metadata for Course Library materials."""

    __tablename__ = "course_material_groups"
    __table_args__ = (
        UniqueConstraint(
            "owner_id", "normalized_name",
            name="uq_course_material_groups_owner_normalized_name",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    course_id: Mapped[str | None] = mapped_column(
        ForeignKey("courses.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


class CourseMaterialRecord(Base):
    """Presentation/classification metadata for a canonical knowledge document.

    Bytes, hashes, parse state, and extracted chunks remain owned by
    ``StoredFileRecord`` / ``KnowledgeDocumentRecord``.  Renaming a library
    item therefore changes only ``display_name`` and never rewrites the stored
    object's immutable original filename.
    """

    __tablename__ = "course_materials"
    __table_args__ = (
        CheckConstraint(
            "category IN ('textbook', 'answer', 'lecture', 'rubric', 'other')",
            name="ck_course_materials_category",
        ),
        UniqueConstraint("document_id", name="uq_course_materials_document_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    course_id: Mapped[str | None] = mapped_column(
        ForeignKey("courses.id", ondelete="SET NULL"), nullable=True, index=True
    )
    group_id: Mapped[str | None] = mapped_column(
        ForeignKey("course_material_groups.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    display_name: Mapped[str] = mapped_column(String(512), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="other")
    # Bounded presentation leaf: the API enforces <=20 unique labels and <=60
    # characters per item. Tags used for task history are normalized rows below.
    labels: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


# ─── Assignment tags ──────────────────────────────────────────────────────


class TagRecord(Base):
    __tablename__ = "tags"
    __table_args__ = (
        CheckConstraint(
            "color IN ('slate', 'blue', 'teal', 'green', 'amber', 'rose', 'violet')",
            name="ck_tags_color",
        ),
        UniqueConstraint(
            "owner_id", "normalized_name", name="uq_tags_owner_normalized_name"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(40), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(80), nullable=False)
    color: Mapped[str] = mapped_column(String(16), nullable=False, default="slate")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)
    updated_at: Mapped[float] = mapped_column(
        Float, nullable=False, default=time.time, onupdate=time.time
    )


class AssignmentTagRecord(Base):
    """Normalized many-to-many assignment/tag membership."""

    __tablename__ = "assignment_tags"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "tag_id", name="uq_assignment_tags_assignment_tag"
        ),
    )

    assignment_id: Mapped[str] = mapped_column(
        ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True
    )
    tag_id: Mapped[str] = mapped_column(
        ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    assigned_at: Mapped[float] = mapped_column(Float, nullable=False, default=time.time)


class AccountClosureRecord(Base):
    """A durable, restart-safe request; retain user until storage cleanup finishes."""
    __tablename__ = "account_closures"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
    completed_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)


class BlockedRegistrationEmailRecord(Base):
    __tablename__ = "blocked_registration_emails"
    normalized_email: Mapped[str] = mapped_column(String(320), primary_key=True)
    created_at: Mapped[float] = mapped_column(Float, nullable=False)
