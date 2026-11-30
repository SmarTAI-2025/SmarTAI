"""Fence overlapping BYOK catalog refreshes separately from credential rotation."""
import sqlalchemy as sa
from alembic import op

revision = "0037_byok_catalog_revision"
down_revision = "0036_byok_connections"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("byok_connections", sa.Column("catalog_revision", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    op.drop_column("byok_connections", "catalog_revision")
