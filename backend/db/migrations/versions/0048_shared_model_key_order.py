"""Save independent Key priorities for each public model."""

from alembic import op
import sqlalchemy as sa


revision = "0048_shared_model_key_order"
down_revision = "0047_key_model_offers"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("shared_key_pool", sa.Column("model_key_orders", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("shared_key_pool", "model_key_orders")
