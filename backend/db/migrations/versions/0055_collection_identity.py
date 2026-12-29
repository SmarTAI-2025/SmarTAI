"""Retain the task-local submission identity when its login is removed."""
from alembic import op
import sqlalchemy as sa

revision = "0055_collection_identity"
down_revision = "0054_collection_grading_mode"
branch_labels = depends_on = None

_TABLE = "collection_members"
_STUDENT_FK = "collection_members_student_id_fkey"


def upgrade():
    # Match 0027: give SQLite's unnamed FK its PostgreSQL name.
    with op.batch_alter_table(_TABLE, naming_convention={"fk": "%(table_name)s_%(column_0_name)s_fkey"}) as batch:
        batch.drop_constraint(_STUDENT_FK, type_="foreignkey")


def downgrade():
    if not op.get_context().as_sql and op.get_bind().execute(sa.text(
        "SELECT 1 FROM collection_members m WHERE m.student_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.id = m.student_id) LIMIT 1"
    )).first():
        raise RuntimeError("Cannot restore student FK after account closure without losing task history")
    with op.batch_alter_table(_TABLE) as batch:
        batch.create_foreign_key(_STUDENT_FK, "users", ["student_id"], ["id"], ondelete="SET NULL")
