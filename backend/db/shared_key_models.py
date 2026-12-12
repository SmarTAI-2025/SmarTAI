"""Private platform credential inventory and durable per-key spend."""
from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey, Integer, JSON, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.base import Base


class SharedKeyPool(Base):
    __tablename__ = "shared_key_pool"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="sequential")
    cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_used_keys: Mapped[dict | None] = mapped_column(JSON)
    model_key_orders: Mapped[dict[str, list[str]] | None] = mapped_column(JSON)
    demo_managed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    __table_args__ = (CheckConstraint("mode IN ('sequential','round_robin')", name="ck_shared_key_mode"),)


class SharedConnection(Base):
    """A destination stays immutable for the lifetime of its credentials."""
    __tablename__ = "shared_connections"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    pool_id: Mapped[str] = mapped_column(String(16), nullable=False, server_default="platform")
    label: Mapped[str] = mapped_column(String(80))
    provider_type: Mapped[str] = mapped_column(String(32))
    base_url: Mapped[str | None] = mapped_column(String(512))
    endpoint_identity: Mapped[str] = mapped_column(String(512))
    wire_protocol: Mapped[str] = mapped_column(String(32))
    cursor: Mapped[int] = mapped_column(Integer, default=0)


class SharedModel(Base):
    """Legacy model IDs and destinations for previously saved selections."""
    __tablename__ = "shared_models"
    id: Mapped[str] = mapped_column(String(27), primary_key=True)
    connection_id: Mapped[str] = mapped_column(ForeignKey("shared_connections.id"), index=True)
    model: Mapped[str] = mapped_column(String(200))
    public_name: Mapped[str] = mapped_column(String(200))
    reasoning_effort: Mapped[str | None] = mapped_column(String(16))
    tariff: Mapped[dict] = mapped_column(JSON)


class SharedKey(Base):
    __tablename__ = "shared_keys"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    connection_id: Mapped[str | None] = mapped_column(ForeignKey("shared_connections.id"))
    catalog_status: Mapped[str | None] = mapped_column(String(24))
    models: Mapped[list | None] = mapped_column(JSON)
    offers: Mapped[dict | None] = mapped_column(JSON)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    upstream_exhausted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    ciphertext: Mapped[str | None] = mapped_column(Text)
    nonce: Mapped[str | None] = mapped_column(String(64))
    limit_cents: Mapped[int | None] = mapped_column(BigInteger)
    spent_nano_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    held_nano_usd: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    __table_args__ = (CheckConstraint("spent_nano_usd >= 0 AND held_nano_usd >= 0 AND (limit_cents IS NULL OR limit_cents >= 0)", name="ck_shared_key_balances"),)


class SharedKeyModelOffer(Base):
    """The upstream model and billing contract belong to exactly one Key."""
    __tablename__ = "shared_key_model_offers"
    id: Mapped[str] = mapped_column(String(27), primary_key=True)
    key_id: Mapped[str] = mapped_column(ForeignKey("shared_keys.id", ondelete="CASCADE"), index=True)
    model: Mapped[str] = mapped_column(String(200))
    public_name: Mapped[str] = mapped_column(String(200))
    tariff: Mapped[dict] = mapped_column(JSON)
    reasoning_effort: Mapped[str | None] = mapped_column(String(16))
    allow_user_effort: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)


class ClosedAccountKeyHold(Base):
    """Only outstanding platform liability survives deletion of the personal ledger."""
    __tablename__ = "closed_account_key_holds"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key_id: Mapped[str] = mapped_column(ForeignKey("shared_keys.id", ondelete="CASCADE"), nullable=False)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    tariff: Mapped[dict | None] = mapped_column(JSON)
    reserved_nano_usd: Mapped[int] = mapped_column(BigInteger, nullable=False)
