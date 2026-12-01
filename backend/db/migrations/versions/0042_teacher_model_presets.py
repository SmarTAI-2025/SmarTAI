"""Store per-model limits and distinguish presets from task-local selections."""
import sqlalchemy as sa
from alembic import op

revision = "0042_teacher_model_presets"
down_revision = "0041_retire_old_shared_pool"
branch_labels = None
depends_on = None


def upgrade():
    # Only add owner-scoped references. Existing personal ciphertext, nonce,
    # provider ID, verification and default selection stay in the original row.
    op.add_column("byok_connections", sa.Column("credential_provider_id", sa.String(64)))
    op.create_index("uq_byok_source_provider", "byok_connections", ["credential_provider_id"], unique=True)
    op.add_column("provider_configs", sa.Column("byok_saved_preset", sa.Boolean(), nullable=False,
                                               server_default=sa.true()))
    op.create_table("byok_model_limits",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("connection_id", sa.String(64), sa.ForeignKey("byok_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model", sa.String(255), nullable=False),
        sa.Column("rpm", sa.Integer(), nullable=False),
        sa.Column("concurrency_limit", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("adaptive_limits", sa.JSON()),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.UniqueConstraint("connection_id", "model", name="uq_byok_limit_model"))
    identity = "lower(hex(randomblob(16)))" if op.get_bind().dialect.name == "sqlite" else "replace(gen_random_uuid()::text, '-', '')"
    op.execute(f"""
        INSERT INTO byok_connections
            (id, owner_id, provider_type, base_url, endpoint_identity, wire_protocol, display_name,
             encrypted_api_key, nonce, key_version, rpm, models, catalog_status, created_at, updated_at, credential_provider_id)
        SELECT {identity}, owner_id, provider_type, base_url, endpoint_identity, wire_protocol, display_name,
               '', '', 1, 0, '[]', 'unavailable', created_at, updated_at, id
        FROM provider_configs WHERE byok_connection_id IS NULL AND encrypted_api_key IS NOT NULL
    """)
    op.execute("""
        INSERT INTO byok_model_limits (id, owner_id, connection_id, model, rpm, concurrency_limit, updated_at)
        SELECT MIN(p.id), p.owner_id, k.id, p.model, MIN(p.rpm), 0, MAX(p.updated_at)
        FROM provider_configs p JOIN byok_connections k ON k.owner_id=p.owner_id
            AND (k.id=p.byok_connection_id OR k.credential_provider_id=p.id)
        GROUP BY p.owner_id, k.id, p.model
    """)


def downgrade():
    # Referenced credentials remain usable via their original records. A
    # downgrade after adding new routes to such a key requires a backup.
    if not op.get_context().as_sql and op.get_bind().execute(sa.text("""
        SELECT 1 FROM provider_configs p JOIN byok_connections k ON k.id=p.byok_connection_id
        WHERE k.credential_provider_id IS NOT NULL LIMIT 1
    """)).first():
        raise RuntimeError("Restore the pre-upgrade backup to downgrade keys with new model presets.")
    op.execute("DELETE FROM byok_connections WHERE credential_provider_id IS NOT NULL")
    op.drop_index("uq_byok_source_provider", table_name="byok_connections")
    op.drop_column("byok_connections", "credential_provider_id")
    op.drop_table("byok_model_limits")
    op.drop_column("provider_configs", "byok_saved_preset")
