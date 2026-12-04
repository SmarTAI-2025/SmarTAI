"""Retire historical upstream credit failures without changing administrator limits."""
from alembic import op

revision = "0045_clear_key_exhaustion"
down_revision = "0044_retire_image_evidence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("UPDATE shared_keys SET upstream_exhausted = false WHERE upstream_exhausted")


def downgrade():
    pass
