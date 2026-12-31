"""Recheck open deposits recorded by scanners that trusted block height alone.

Resume from the oldest known open block. The scan overlaps its checkpoint
by the confirmation window. Rows with no block wait for reconciliation.
"""
from alembic import op

revision: str = "019"
down_revision: str = "018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE pending_deposits
            ADD COLUMN verified BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN block_hash TEXT,
            ADD COLUMN orphaned BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN ambiguous BOOLEAN NOT NULL DEFAULT FALSE,
            ADD CONSTRAINT chk_verified_deposit_block
                CHECK (NOT verified OR
                       (block IS NOT NULL AND block > 0 AND NOT orphaned AND NOT ambiguous));
        CREATE INDEX idx_deposit_unclaimed_block ON pending_deposits(block)
            WHERE claimed = 0;
        INSERT INTO last_block (id, block)
        SELECT 1, MIN(block) FROM pending_deposits
        WHERE claimed = 0 AND block > 0 HAVING MIN(block) IS NOT NULL
        ON CONFLICT (id) DO UPDATE SET block = LEAST(
            NULLIF(last_block.block, 0), EXCLUDED.block
        );
    """)


def downgrade() -> None:
    # An older reader could credit an unverified observation by height alone.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pending_deposits WHERE claimed = 0 AND NOT verified) THEN
                RAISE EXCEPTION 'Reconcile unverified deposits before downgrading';
            END IF;
        END $$;
        DROP INDEX idx_deposit_unclaimed_block;
        ALTER TABLE pending_deposits DROP COLUMN verified, DROP COLUMN block_hash,
            DROP COLUMN orphaned, DROP COLUMN ambiguous;
    """)
