"""Add managed shared keys. A missing pool preserves the deployment credential."""
from alembic import op
import sqlalchemy as sa

revision = "0036_shared_keys"
down_revision = "0035_shared_weekly_budget"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("shared_key_pool",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("cursor", sa.Integer(), nullable=False),
        sa.CheckConstraint("mode IN ('sequential','round_robin')", name="ck_shared_key_mode"))
    op.create_table("shared_keys",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("label", sa.String(80), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("upstream_exhausted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("ciphertext", sa.Text()),
        sa.Column("nonce", sa.String(64)),
        sa.Column("limit_cents", sa.BigInteger()),
        sa.Column("spent_nano_usd", sa.BigInteger(), nullable=False),
        sa.Column("held_nano_usd", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("spent_nano_usd >= 0 AND held_nano_usd >= 0 AND (limit_cents IS NULL OR limit_cents >= 0)", name="ck_shared_key_balances"))
    op.create_table("closed_account_key_holds",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("key_id", sa.String(64), sa.ForeignKey("shared_keys.id", ondelete="CASCADE"), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("reserved_nano_usd", sa.BigInteger(), nullable=False))
    # Independent identities preserve historical attribution when an admin removes a key.
    op.add_column("shared_model_charges", sa.Column("shared_key_id", sa.String(64)))
    op.create_index("ix_shared_charge_key_state", "shared_model_charges", ["shared_key_id", "state"])


def downgrade():
    op.drop_index("ix_shared_charge_key_state", table_name="shared_model_charges")
    op.drop_column("shared_model_charges", "shared_key_id")
    op.drop_table("closed_account_key_holds")
    op.drop_table("shared_keys")
    op.drop_table("shared_key_pool")
