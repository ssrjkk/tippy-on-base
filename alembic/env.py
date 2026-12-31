"""Alembic environment for Tippy ledger migrations.

Reads DATABASE_URL from the environment (same as bot.config).  The
``env.py`` is intentionally minimal — Alembic is used only for schema
versioning and migration tracking.  The chain in ``versions/`` is the only
writer of this database's schema: 018 closed the gap that let a second,
hand-maintained DDL string exist beside it.
"""

import os
import sys
from logging.config import fileConfig
from urllib.parse import urlsplit

from sqlalchemy import engine_from_config, pool

from alembic import context

config = context.config

if config.config_file_name is not None:
    # Alembic's template defaults to disable_existing_loggers=True, which would
    # silence every logger already created at import time (agent.caps, agent.pnl,
    # bot.*) for the rest of the process — the migration runs inside the bot/agent
    # process, so the app would go quiet mid-flight.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Which database to migrate. A programmatic caller (Ledger._run_alembic) hands
# alembic the exact DSN it is about to use through Config.attributes;
# $DATABASE_URL is the fallback for a plain `alembic upgrade head`. Honoring the
# caller is not cosmetic: the test suite points every Ledger at a throwaway
# schema, and inheriting DATABASE_URL made those runs ALTER the developer's
# live database instead.
db_url = config.attributes.get("tippy.database_url") or os.environ.get("DATABASE_URL")
if not db_url:
    # No DATABASE_URL: fail loudly instead of silently migrating the stale
    # alembic.ini fallback database (wrong host = wrong schema, silent drift).
    raise SystemExit(
        "alembic: DATABASE_URL is not set; refusing to fall back to alembic.ini's "
        "sqlalchemy.url (it may point at a different server than the app uses)"
    )

# The project's driver is psycopg v3 (psycopg[binary]); SQLAlchemy defaults
# postgresql:// to psycopg2, which is not installed. Pin the driver so
# `alembic upgrade head` works everywhere (Docker and bare-metal alike).
if db_url.startswith("postgresql://"):
    db_url = "postgresql+psycopg://" + db_url.split("://", 1)[1]
# ConfigParser interpolates percent signs, even inside URL-encoded passwords.
config.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))

# Never log credentials or query parameters (which may contain secrets).
_target = urlsplit(db_url)
print(f"[alembic] migrating host={_target.hostname!r} port={_target.port} db={_target.path!r}", file=sys.stderr)

# Alembic serializes concurrent `upgrade head` runs with a session-level
# advisory lock. When a second process/thread starts migrations at the same
# time (e.g. the combined bot+web runner creating two Ledger() instances, or a
# web process racing the entrypoint), the second one would otherwise block on
# that lock forever and hang the process. lock_timeout makes the loser raise
# `lock_not_available` instead; the caller (Ledger._run_alembic) counts that as
# contention, backs off and retries, and refuses to start if it never clears.
# statement_timeout guards against pathological long-held locks.
def _milliseconds(name: str, default: str) -> str:
    """A `SET` takes no bind parameter, so these two knobs are written into SQL as
    text: a value that is not a whole number is SQL arriving from the environment,
    and it is refused before a connection opens. An empty value means the same as
    an absent one — `NAME=` in a template would reach the driver as `SET x = `."""
    raw = os.environ.get(name, default) or default
    if not (raw.isascii() and raw.isdigit()):
        raise SystemExit(f"alembic: {name} must be a whole number of milliseconds, got {raw!r}")
    return raw


LOCK_TIMEOUT_MS = _milliseconds("ALEMBIC_LOCK_TIMEOUT_MS", "15000")
STATEMENT_TIMEOUT_MS = _milliseconds("ALEMBIC_STATEMENT_TIMEOUT_MS", "60000")


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (emit SQL to stdout)."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=None,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live database."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        connection.exec_driver_sql(f"SET lock_timeout = {LOCK_TIMEOUT_MS}")
        connection.exec_driver_sql(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()
        # SQLAlchemy 2.0 "commit as you go": the Connection context manager
        # ROLLS BACK whatever the with-block left open on close. Depending on
        # driver/version interplay alembic's internal commit is not always the
        # one that lands — an explicit commit here is idempotent and guarantees
        # the migrated schema actually persists (verified: without it a fresh
        # database ends up empty while alembic still exits 0).
        connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
