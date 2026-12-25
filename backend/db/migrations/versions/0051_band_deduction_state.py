"""Store band-deduction base score and per-batch snapshots on workflows."""
from alembic import op
import sqlalchemy as sa

revision = "0051_band_deduction_state"
down_revision = "0050_demo_shared_keys"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("assignment_workflows", sa.Column("band_deduction_state", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("assignment_workflows", "band_deduction_state")
