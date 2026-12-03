"""Persist active processing time across grading lease recovery."""
from alembic import op
import sqlalchemy as sa

revision = "0043_grading_active_seconds"
down_revision = "0042_teacher_model_presets"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("grading_runs", sa.Column("active_seconds", sa.Float(), nullable=True))


def downgrade():
    op.drop_column("grading_runs", "active_seconds")
