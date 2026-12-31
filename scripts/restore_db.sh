#!/usr/bin/env bash
# Database restore script for Tippy on Base
# Usage: bash scripts/restore_db.sh [--compose database] <backup_file>
# Requires a native client and DATABASE_URL, or the running Compose db service.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# shellcheck source=./pg_env.sh
source "$SCRIPT_DIR/pg_env.sh"

compose_db=""
if [[ "${1:-}" == --compose ]]; then
    compose_db="${2:-}"
    if [[ ! "$compose_db" =~ ^[A-Za-z_][A-Za-z_0-9]{0,62}$ ]]; then
        echo "ERROR: --compose requires a database name" >&2
        exit 1
    fi
    shift 2
else
    pg_default DATABASE_URL
fi

BACKUP_FILE="${1:-}"

if [ "$#" -ne 1 ] || [ -z "$BACKUP_FILE" ]; then
    echo "Usage: $0 [--compose database] <backup_file>"
    echo ""
    echo "Available backups:"
    ls -lh "$PROJECT_ROOT/backups"/tipbot_*.sql.gz 2>/dev/null || echo "  No backups found"
    exit 1
fi

if [ ! -f "$BACKUP_FILE" ]; then
    echo "ERROR: Backup file not found: $BACKUP_FILE"
    exit 1
fi

# Validate DATABASE_URL
if [[ -z "$compose_db" && -z "${DATABASE_URL:-}" ]]; then
    echo "ERROR: DATABASE_URL not set"
    exit 1
fi

# An archive is only worth restoring if it contains a dump. A `pg_dump` that died
# mid-pipe leaves a valid gzip of nothing, and piping that into psql answers
# "Restore completed successfully" having restored no rows. This is checked before
# anything is asked of the operator and before a client binary has to be found.
if ! pg_archive_is_real "$BACKUP_FILE"; then
    echo "ERROR: $BACKUP_FILE holds no PostgreSQL dump: nothing would be restored" >&2
    exit 1
fi

# psql is nowhere on PATH on a Windows host with a service install of PostgreSQL,
# which the backup script knew and this one did not: the recovery command died on
# "command not found" only when an operator actually needed it.
if [[ -n "$compose_db" ]]; then
    client=(docker compose --project-directory "$PROJECT_ROOT" exec -T db psql -U tippy)
    target="$compose_db"
    "${client[@]}" --version >/dev/null
    echo "Compose database: $target"
else
    if ! pg_path_probe psql; then
        echo "ERROR: psql is not on PATH and no PostgreSQL install was found" >&2
        exit 1
    fi
    client=(psql)
    target="$DATABASE_URL"
fi

echo "WARNING: This will overwrite the current database!"
echo "Backup file: $BACKUP_FILE"
read -p "Continue? (yes/no): " CONFIRM

if [ "$CONFIRM" != "yes" ]; then
    echo "Aborted"
    exit 1
fi

echo "Restoring database from $BACKUP_FILE..."

# Explicit stdin file for single-transaction mode. Some clients stop parsing
# options as soon as they see the positional database name.
gunzip -c "$BACKUP_FILE" | "${client[@]}" -X \
    --single-transaction \
    --variable=ON_ERROR_STOP=1 \
    --file=- "$target"

echo "Restore completed successfully"
echo "Verify the restored database and its migration revision before resuming writes."
