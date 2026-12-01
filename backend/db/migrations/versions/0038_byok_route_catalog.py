"""Retain account catalog evidence for already bound model routes."""
from alembic import op
import sqlalchemy as sa


revision = "0038_byok_route_catalog"
down_revision = "0037_byok_catalog_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("provider_configs", sa.Column("byok_catalog_entry", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("provider_configs", "byok_catalog_entry")
