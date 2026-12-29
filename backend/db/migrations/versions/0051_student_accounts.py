"""Keep student identities independent of teacher identities."""
from alembic import op
import sqlalchemy as sa

revision = "0051_student_accounts"
down_revision = "0050_demo_shared_keys"
branch_labels = depends_on = None


def _reindex(scoped):
    for name in ("username", "email"):
        op.drop_index("ix_users_" + name, table_name="users")
        op.create_index("ix_users_" + name, "users", ["role", name] if scoped else [name], unique=True)


def upgrade():
    _reindex(True)
    op.add_column("users", sa.Column("real_name", sa.String(128)))
    op.add_column("users", sa.Column("student_number", sa.String(128)))
    op.add_column("email_verification_requests", sa.Column(
        "account_type", sa.String(16), nullable=False, server_default="teacher"))


def downgrade():
    db = op.get_bind()
    if (db.execute(sa.text("SELECT 1 FROM users WHERE real_name IS NOT NULL OR student_number IS NOT NULL")).first()
            or db.execute(sa.text("SELECT 1 FROM email_verification_requests WHERE account_type <> 'teacher'")).first()
            or any(db.execute(sa.text(f"SELECT 1 FROM users WHERE {name} IS NOT NULL GROUP BY {name} HAVING count(*) > 1")).first()
                   for name in ("email", "username"))):
        raise RuntimeError("Restore the pre-upgrade backup to avoid losing student identities")
    _reindex(False)
    op.drop_column("email_verification_requests", "account_type")
    op.drop_column("users", "student_number")
    op.drop_column("users", "real_name")
