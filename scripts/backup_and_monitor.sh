#!/usr/bin/env bash
# Backup with verification + offsite sync + alerting
# Usage: bash scripts/backup_and_monitor.sh [--compose] [backup_dir]
# Cron: 0 */6 * * * bash /path/to/scripts/backup_and_monitor.sh --compose >> /var/log/tippy-backup.log 2>&1
#
# DATABASE_URL for native pg_dump. Optional env: BACKUP_REMOTE, ALERT_WEBHOOK.

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

# shellcheck source=./pg_env.sh
source "$SCRIPT_DIR/pg_env.sh"

if [[ "${1:-}" == --compose ]]; then
    shift
    # The stack exposes no host port. Run the matching client inside db.
    dump=(docker compose --project-directory "$PROJECT_ROOT" exec -T db pg_dump -U tippy -d tippy)
else
    pg_default DATABASE_URL
    pg_default BACKUP_REMOTE
    pg_default ALERT_WEBHOOK
    if [ -z "${DATABASE_URL:-}" ]; then
        echo "ERROR: DATABASE_URL not set" >&2
        exit 1
    fi
    dump=(pg_dump -d "$DATABASE_URL")
fi

BACKUP_DIR="${1:-$PROJECT_ROOT/backups}"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_FILE="$BACKUP_DIR/tipbot_${TIMESTAMP}.sql.gz"
RETENTION_DAYS=30
RETENTION_COUNT=14

mkdir -p "$BACKUP_DIR"

alert() {
    local msg="$1"
    echo "ALERT: $msg"
    if [ -n "${ALERT_WEBHOOK:-}" ]; then
        curl -sf -X POST "$ALERT_WEBHOOK" \
            -H "Content-Type: application/json" \
            -d "{\"text\":\"[tippy-backup] $msg\"}" || true
    fi
}

echo "[$(date -Iseconds)] Starting backup to $BACKUP_FILE..."

if [[ "${dump[0]}" == pg_dump ]] && ! pg_path_probe pg_dump; then
    alert "pg_dump is not on PATH and no PostgreSQL install was found"
    exit 1
fi

if ! "${dump[@]}" \
    --clean --if-exists --no-owner --no-privileges --schema=public \
    | gzip > "$BACKUP_FILE"; then
    rm -f "$BACKUP_FILE"
    alert "Backup failed: pg_dump exited non-zero and no archive was kept"
    exit 1
fi

BACKUP_SIZE=$(du -h "$BACKUP_FILE" | cut -f1)
echo "[$(date -Iseconds)] Backup created: $BACKUP_SIZE"

# The payload is what is verified, never the byte count or the gzip header: a
# `pg_dump` that dies mid-pipe leaves a valid, non-empty gzip of nothing, which
# restores "successfully" having restored no rows.
if ! pg_archive_is_real "$BACKUP_FILE"; then
    rm -f "$BACKUP_FILE"
    alert "Backup failed: $BACKUP_FILE holds no PostgreSQL dump"
    exit 1
fi

# Plain pg_dump uses one COPY header for the whole table, even when empty.
if ! USER_DATA_LINES=$(gunzip -c "$BACKUP_FILE" | awk '
    { sub(/\r$/, "") }
    copying && $0 == "\\." { copying = 0; next }
    copying { if (users) rows++; next }
    /^COPY / { copying = 1; users = ($2 == "public.users"); next }
    /^INSERT INTO public\.users / { rows++ }
    END { if (copying) exit 1; print rows + 0 }
'); then
    rm -f "$BACKUP_FILE"
    alert "Backup failed: could not read table data from $BACKUP_FILE"
    exit 1
fi
echo "[$(date -Iseconds)] Verification passed. users rows in the dump: $USER_DATA_LINES"

if [ -n "${BACKUP_REMOTE:-}" ]; then
    echo "[$(date -Iseconds)] Syncing to remote: $BACKUP_REMOTE"
    rsync -az --delete "$BACKUP_DIR/" "$BACKUP_REMOTE" || alert "Remote sync failed"
fi

echo "[$(date -Iseconds)] Cleaning old backups (keep $RETENTION_COUNT files, max $RETENTION_DAYS days)..."
find "$BACKUP_DIR" -name "tipbot_*.sql.gz" -mtime +"$RETENTION_DAYS" -delete 2>/dev/null || true
cd "$BACKUP_DIR"
ls -t tipbot_*.sql.gz 2>/dev/null | tail -n +$((RETENTION_COUNT + 1)) | xargs -r rm -- 2>/dev/null || true

echo "[$(date -Iseconds)] Backup complete: $BACKUP_FILE ($BACKUP_SIZE)"
