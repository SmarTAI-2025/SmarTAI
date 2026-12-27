"""Per-submission queue slots, retaining the legacy batch uniqueness gate."""
from alembic import op
import sqlalchemy as sa

revision = "0053_personal_runs"
down_revision = "0052_task_collection"
branch_labels = depends_on = None


def _index(columns):
    active = sa.text("status IN ('queued', 'running')")
    op.drop_index("ux_grading_runs_active_per_assignment", table_name="grading_runs")
    op.create_index("ux_grading_runs_active_per_assignment", "grading_runs", columns, unique=True,
                    sqlite_where=active, postgresql_where=active)


def upgrade():
    op.add_column("task_collections", sa.Column("grading_basis", sa.String(64)))
    op.create_table("collection_evidence",
        sa.Column("assignment_id", sa.String(64), sa.ForeignKey("task_collections.assignment_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("data", sa.JSON(), nullable=False))
    op.add_column("collection_members", sa.Column("recognition_id", sa.String(64)))
    op.add_column("grading_runs", sa.Column("collection_student", sa.String(64), nullable=False, server_default=""))
    _index(["assignment_id", "collection_student"])


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM collection_members WHERE uploaded_at IS NOT NULL")).first():
        raise RuntimeError("Restore pre-upload data to downgrade student jobs")
    _index(["assignment_id"])
    op.drop_table("collection_evidence")
    op.drop_column("task_collections", "grading_basis")
    op.drop_column("grading_runs", "collection_student")
    op.drop_column("collection_members", "recognition_id")
