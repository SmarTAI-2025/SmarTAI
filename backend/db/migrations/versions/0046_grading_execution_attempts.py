"""Bound automatic grading claims across process restarts."""
from alembic import op
import sqlalchemy as sa

revision = "0046_grading_execution_attempts"
down_revision = "0045_clear_key_exhaustion"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("grading_runs", sa.Column("execution_attempts", sa.Integer(), nullable=False,
                                            server_default=sa.text("0")))


def downgrade():
    op.drop_column("grading_runs", "execution_attempts")
