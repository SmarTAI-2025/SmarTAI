"""Add administered platform destinations, model tariffs and settlement snapshots."""
from alembic import op
import sqlalchemy as sa

revision = "0040_shared_connections"
down_revision = "0039_merge_byok_shared_keys"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("shared_connections",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("provider_type", sa.String(32), nullable=False),
        sa.Column("base_url", sa.String(512)),
        sa.Column("endpoint_identity", sa.String(512), nullable=False),
        sa.Column("wire_protocol", sa.String(32), nullable=False),
        sa.Column("cursor", sa.Integer, nullable=False))
    op.create_table("shared_models",
        sa.Column("id", sa.String(27), primary_key=True),
        sa.Column("connection_id", sa.String(32), sa.ForeignKey("shared_connections.id"), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("public_name", sa.String(200), nullable=False),
        sa.Column("reasoning_effort", sa.String(16)),
        sa.Column("tariff", sa.JSON, nullable=False))
    op.create_index("ix_shared_models_connection_id", "shared_models", ["connection_id"])
    # SQLite supports an inline nullable REFERENCES on ADD COLUMN. Rebuilding
    # shared_keys would cascade-delete outstanding closed-account holds.
    op.add_column("shared_keys", sa.Column("catalog_status", sa.String(24)))
    op.add_column("shared_keys", sa.Column("models", sa.JSON))
    op.add_column("shared_keys", sa.Column("offers", sa.JSON))
    op.execute("ALTER TABLE shared_keys ADD COLUMN connection_id VARCHAR(32) REFERENCES shared_connections(id)")
    # Every old credential could dispatch only via OpenAI's official Responses
    # endpoint. Retain IDs, ciphertext and balances, with no published offers.
    op.execute("""
        INSERT INTO shared_connections (id, label, provider_type, base_url, endpoint_identity, wire_protocol, cursor)
        SELECT 'legacy-official-openai', 'OpenAI 官方（原共享池）', 'openai',
               'https://api.openai.com/v1', 'https://api.openai.com/v1', 'openai_chat_completions', 0
        WHERE EXISTS (SELECT 1 FROM shared_keys)
    """)
    op.execute("UPDATE shared_keys SET connection_id = 'legacy-official-openai'")
    for table in ("closed_account_key_holds", "shared_model_charges"):
        op.add_column(table, sa.Column("tariff", sa.JSON))
        if op.get_bind().dialect.name != "sqlite":
            op.alter_column(table, "model", type_=sa.String(200))


def downgrade():
    # A downgrade must never turn an administered secret into a legacy OpenAI
    # credential or silently lose unsettled liability. Abort before any DDL.
    connection = op.get_bind()
    if any(connection.execute(sa.text(query)).first() for query in (
        "SELECT 1 FROM shared_connections WHERE id <> 'legacy-official-openai' LIMIT 1",
        "SELECT 1 FROM shared_models LIMIT 1",
        "SELECT 1 FROM shared_model_charges WHERE price_version = 'platform-contract-v1' LIMIT 1",
        "SELECT 1 FROM closed_account_key_holds WHERE length(model) > 64 OR CAST(tariff AS TEXT) <> 'null' LIMIT 1",
    )):
        raise RuntimeError("Restore the pre-upgrade backup to downgrade a used shared connection pool")
    for table in ("closed_account_key_holds", "shared_model_charges"):
        op.drop_column(table, "tariff")
        if connection.dialect.name != "sqlite":
            op.alter_column(table, "model", type_=sa.String(64))
    op.drop_column("shared_keys", "models")
    op.drop_column("shared_keys", "catalog_status")
    op.drop_column("shared_keys", "offers")
    op.drop_column("shared_keys", "connection_id")
    op.drop_table("shared_models")
    op.drop_table("shared_connections")
