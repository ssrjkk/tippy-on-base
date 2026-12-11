"""Add the optional stable X association for existing wallet profiles."""

from alembic import op

revision = "019"
down_revision = "018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN x_identity TEXT, ADD COLUMN x_wallet TEXT")
    op.execute("CREATE UNIQUE INDEX uq_users_x_identity ON users(x_identity) WHERE x_identity IS NOT NULL")


def downgrade() -> None:
    op.execute("DROP INDEX uq_users_x_identity")
    op.execute("ALTER TABLE users DROP COLUMN x_wallet, DROP COLUMN x_identity")
