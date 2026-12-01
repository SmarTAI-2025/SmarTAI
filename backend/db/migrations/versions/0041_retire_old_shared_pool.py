"""Erase retired credentials and grants while retaining outstanding balances."""
from alembic import op


revision = "0041_retire_old_shared_pool"
down_revision = "0040_shared_connections"
branch_labels = None
depends_on = None


def upgrade():
    # Include installations that evaluated the original 0040 release candidate.
    # Only that candidate created this reserved ID. New connections use UUIDs.
    op.execute("""
        UPDATE shared_keys SET ciphertext=NULL, nonce=NULL, connection_id=NULL,
            enabled=false, upstream_exhausted=false, label='Retired', limit_cents=NULL,
            models=NULL, offers=NULL, catalog_status=NULL
        WHERE connection_id IS NULL OR connection_id='legacy-official-openai'
    """)
    op.execute("""
        DELETE FROM shared_keys WHERE connection_id IS NULL AND spent_nano_usd=0 AND held_nano_usd=0
            AND NOT EXISTS (SELECT 1 FROM closed_account_key_holds h WHERE h.key_id=shared_keys.id)
    """)
    op.execute("""
        DELETE FROM shared_provider_image_evidence WHERE
            provider_type IN ('openai', 'text:openai') OR provider_type LIKE 'openai:%'
            OR provider_type LIKE 'text:openai:%'
            OR provider_type IN (SELECT id FROM shared_models WHERE connection_id='legacy-official-openai')
            OR provider_type IN (SELECT 'text:' || id FROM shared_models WHERE connection_id='legacy-official-openai')
    """)
    op.execute("DELETE FROM shared_models WHERE connection_id='legacy-official-openai'")
    op.execute("DELETE FROM shared_connections WHERE id='legacy-official-openai'")
    op.execute("""
        UPDATE shared_key_pool SET id='platform', mode='sequential', cursor=0, version=version+1
        WHERE id='openai' AND NOT EXISTS (SELECT 1 FROM shared_key_pool WHERE id='platform')
    """)
    op.execute("DELETE FROM shared_key_pool WHERE id='openai'")


def downgrade():
    # Credential erasure and revocation are irreversible.
    pass
