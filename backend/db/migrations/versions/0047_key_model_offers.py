"""Copy explicitly configured models into independent per-Key contracts."""
from alembic import op
import sqlalchemy as sa

revision = "0047_key_model_offers"
down_revision = "0046_grading_execution_attempts"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("shared_key_pool", sa.Column("last_used_keys", sa.JSON))
    offers = op.create_table(
        "shared_key_model_offers",
        sa.Column("id", sa.String(27), primary_key=True),
        sa.Column("key_id", sa.String(64), sa.ForeignKey("shared_keys.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("public_name", sa.String(200), nullable=False),
        sa.Column("tariff", sa.JSON, nullable=False),
        sa.Column("reasoning_effort", sa.String(16)),
        sa.Column("allow_user_effort", sa.Boolean, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
    )
    op.create_index("ix_shared_key_model_offers_key_id", offers.name, ["key_id"])
    if op.get_bind().dialect.name == "sqlite":
        offer_id = "'sm_' || lower(hex(randomblob(12)))"
        saved_offers = "json_each(k.offers)"
        enabled = "saved.type = 'true'"
    else:
        offer_id = "'sm_' || substr(md5(k.id || ':' || m.id), 1, 24)"
        saved_offers = "json_each(CASE WHEN json_typeof(k.offers) = 'object' THEN k.offers ELSE '{}'::json END)"
        enabled = "CAST(saved.value AS TEXT) = 'true'"
    op.execute(f"""
        INSERT INTO shared_key_model_offers
            (id, key_id, model, public_name, reasoning_effort, allow_user_effort, tariff, enabled)
        SELECT {offer_id}, k.id, m.model, m.public_name, m.reasoning_effort, false, m.tariff, {enabled}
        FROM shared_keys k
        CROSS JOIN {saved_offers} AS saved
        JOIN shared_models m ON m.id = saved.key AND m.connection_id = k.connection_id
    """)


def downgrade():
    # The former schema cannot represent independent prices on one connection.
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM shared_key_model_offers UNION ALL SELECT 1 FROM shared_models LIMIT 1"
    )).first():
        raise RuntimeError("Restore the pre-upgrade backup to downgrade a configured shared model pool")
    op.drop_table("shared_key_model_offers")
    op.drop_column("shared_key_pool", "last_used_keys")
