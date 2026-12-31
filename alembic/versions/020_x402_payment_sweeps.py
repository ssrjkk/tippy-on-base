"""Track consolidation by settlement transaction, not by reusable invoice."""

from alembic import op

revision: str = "020"
down_revision: str = "019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE x402_payments ADD COLUMN swept_at BIGINT;
        CREATE INDEX idx_x402_pending_by_address ON x402_payments (lower(pay_to))
            WHERE swept_at IS NULL AND left(tx_hash, 5) <> 'auth:';

        -- The old invoice timestamp proves payment-level completion only
        -- for a single settlement. Recheck ambiguous addresses once.
        UPDATE x402_payments p SET swept_at = i.swept_at
          FROM x402_invoices i
         WHERE lower(p.pay_to) = i.pay_addr AND left(p.tx_hash, 5) <> 'auth:'
           AND i.swept_at IS NOT NULL
           AND NOT EXISTS (
               SELECT 1 FROM x402_payments other
                WHERE lower(other.pay_to) = i.pay_addr
                  AND left(other.tx_hash, 5) <> 'auth:' AND other.tx_hash <> p.tx_hash
           );
        UPDATE x402_invoices i SET credited = true, swept_at = NULL
         WHERE EXISTS (
             SELECT 1 FROM x402_payments p
              WHERE lower(p.pay_to) = i.pay_addr AND left(p.tx_hash, 5) <> 'auth:'
                AND p.swept_at IS NULL
         );
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX idx_x402_pending_by_address;
        ALTER TABLE x402_payments DROP COLUMN swept_at;
    """)
