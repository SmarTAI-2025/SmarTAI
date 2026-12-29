"""Publish prepared tasks without duplicating questions or originals."""
from alembic import op
import sqlalchemy as sa

revision = "0052_task_collection"
down_revision = "0051_student_accounts"
branch_labels = depends_on = None


def upgrade():
    op.create_table("task_collections",
        sa.Column("assignment_id", sa.String(64), sa.ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("code", sa.String(16), nullable=False, unique=True),
        sa.Column("soft_due", sa.BigInteger()),
        sa.Column("hard_due", sa.BigInteger()),
        sa.Column("late_factor", sa.Float(), nullable=False),
        sa.Column("show_prepared_rubric", sa.Boolean(), nullable=False),
        sa.Column("show_rubric", sa.Boolean(), nullable=False),
        sa.Column("has_roster", sa.Boolean(), nullable=False),
        sa.Column("published_at", sa.Float(), nullable=False))
    op.create_table("collection_members",
        sa.Column("assignment_id", sa.String(64), sa.ForeignKey("task_collections.assignment_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("email", sa.String(320), primary_key=True),
        sa.Column("student_id", sa.String(64), sa.ForeignKey("users.id", ondelete="SET NULL"), index=True),
        sa.Column("review_until", sa.BigInteger()),
        sa.Column("on_roster", sa.Boolean(), nullable=False),
        sa.Column("joined_at", sa.Float()),
        sa.Column("uploaded_at", sa.Float()),
        sa.Column("submitted_at", sa.Float()),
        sa.Column("original_id", sa.String(64), sa.ForeignKey("stored_files.id", ondelete="SET NULL")),
        sa.Column("run_id", sa.String(64), sa.ForeignKey("grading_runs.id", ondelete="SET NULL")),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.UniqueConstraint("assignment_id", "student_id", name="uq_collection_member"))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM task_collections")).first():
        raise RuntimeError("Restore a pre-publication backup to preserve student access restrictions")
    op.drop_table("collection_members")
    op.drop_table("task_collections")
