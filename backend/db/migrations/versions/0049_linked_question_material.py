"""Link prepared questions and authorize their original files per task."""
from alembic import op
import sqlalchemy as sa

revision = "0049_linked_question_material"
down_revision = "0048_shared_model_key_order"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("prepared_question_groups", sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
                    sa.Column("locked", sa.Boolean(), nullable=False))
    op.add_column("assignment_workflows", sa.Column("question_group_id", sa.String(64)))
    op.create_index("ix_assignment_workflows_question_group_id", "assignment_workflows", ["question_group_id"])
    op.create_table(
        "question_original_links",
        sa.Column("assignment_id", sa.String(64), sa.ForeignKey("assignments.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("library_material_id", sa.String(64)),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("file_id", sa.String(64), sa.ForeignKey("stored_files.id", ondelete="SET NULL")),
        sa.Column("source_id", sa.String(64)),
        sa.Column("display_name", sa.String(512), nullable=False),
        sa.Column("unavailable_reason", sa.String(64)),
    )
    op.create_index("ix_question_original_links_file_id", "question_original_links", ["file_id"])


def downgrade():
    op.drop_table("prepared_question_groups")
    op.drop_table("question_original_links")
    op.drop_index("ix_assignment_workflows_question_group_id", table_name="assignment_workflows")
    op.drop_column("assignment_workflows", "question_group_id")
