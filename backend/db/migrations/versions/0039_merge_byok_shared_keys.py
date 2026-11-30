"""Join the BYOK route catalog and managed shared key migration histories."""

revision = "0039_merge_byok_shared_keys"
down_revision = ("0038_byok_route_catalog", "0036_shared_keys")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
