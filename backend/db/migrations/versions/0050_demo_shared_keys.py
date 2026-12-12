"""Separate Demo credentials from the formal shared pool."""
from alembic import op
import sqlalchemy as sa

revision = "0050_demo_shared_keys"
down_revision = "0049_linked_question_material"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("shared_connections", sa.Column("pool_id", sa.String(16), nullable=False, server_default="platform"))
    op.add_column("shared_key_pool", sa.Column("demo_managed", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    # The prior schema would expose Demo credentials in the formal inventory.
    connection = op.get_bind()
    if any(connection.execute(sa.text(query)).first() for query in (
        "SELECT 1 FROM shared_connections WHERE pool_id = 'demo' LIMIT 1",
        "SELECT 1 FROM shared_key_pool WHERE id = 'demo' AND demo_managed LIMIT 1",
    )):
        raise RuntimeError("Restore the pre-upgrade backup to downgrade a configured Demo pool")
    op.execute("DELETE FROM shared_key_pool WHERE id = 'demo'")
    op.drop_column("shared_key_pool", "demo_managed")
    op.drop_column("shared_connections", "pool_id")
