"""Control who may initiate grading, independently of question visibility."""
from alembic import op
import sqlalchemy as sa

revision = "0054_collection_grading_mode"
down_revision = "0053_personal_runs"
branch_labels = depends_on = None


def upgrade():
    op.add_column("task_collections", sa.Column("allow_student_grading", sa.Boolean(),
                                               nullable=False, server_default=sa.false()))
    # Codes already issued under the original policy retain that policy.
    op.execute("UPDATE task_collections SET allow_student_grading = true")
    op.add_column("collection_members", sa.Column("confirmed_revision", sa.Integer()))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM task_collections WHERE NOT allow_student_grading")).first():
        raise RuntimeError("Cannot drop the grading restriction on published assignments")
    op.drop_column("collection_members", "confirmed_revision")
    op.drop_column("task_collections", "allow_student_grading")
