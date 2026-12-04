"""Clear historical image capability observations, retaining text probe results."""
from alembic import op

revision = "0044_retire_image_evidence"
down_revision = "0043_grading_active_seconds"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE provider_configs
        SET image_capability_status = 'unverified', image_checked_at = NULL, image_reason = NULL
        WHERE image_capability_status <> 'unverified' OR image_checked_at IS NOT NULL OR image_reason IS NOT NULL
    """)
    op.execute("DELETE FROM shared_provider_image_evidence WHERE provider_type NOT LIKE 'text:%'")


def downgrade():
    # Historical observations cannot be reconstructed; the schema is unchanged.
    pass
