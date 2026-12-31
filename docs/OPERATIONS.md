# Operations Guide

Monitoring, backup, and audit procedures for Tippy on Base.

## Monitoring

### Prometheus Metrics

Endpoint: `GET /metrics`

Authentication:
- Set `METRICS_TOKEN` env var for Bearer token auth
- Or set `METRICS_ALLOW_LOOPBACK=1` for a header-free scrape from this host
  (no auth). Only direct loopback connections qualify: a request that arrives
  through cloudflared also has a 127.0.0.1 peer, so it carries proxy headers
  (`CF-Connecting-IP`, `X-Forwarded-For`, …) and still needs the token.

Available metrics:
- `tipbot_liabilities_usdc` — Total user liabilities (gauge)
- `tipbot_reserves_usdc` — On-chain reserves (gauge)
- `tipbot_solvent` — Solvency status (1=solvent, 0=insolvent)
- `tipbot_users_total` — Registered users (gauge)
- `tipbot_markets_open` — Open prediction markets (gauge)
- `tipbot_volume_usdc` — Total volume (counter)

Example Prometheus config (Prometheus is not part of the stack: the compose
files publish no ports, so scrape it from a Prometheus attached to the compose
network, where the app answers on its service name and `WEB_PORT`):
```yaml
scrape_configs:
  - job_name: 'tipbot'
    scrape_interval: 30s
    metrics_path: '/metrics'
    authorization:
      credentials: <METRICS_TOKEN>
    static_configs:
      - targets: ['app:8000']
```

### Health Check

Endpoint: `GET /api/health`

Returns:
```json
{
  "status": "ok",
  "hot_wallet": "0x...",
  "chain_head": 12345678,
  "last_scanned_block": 12345670,
  "deposit_lag": 8,
  "db": "ok"
}
```

Status values:
- `ok` — All systems operational
- `degraded` — Database or RPC issues

### Alerting Recommendations

Set up alerts for:
1. **Solvency**: `tipbot_solvent == 0` for 5 minutes → CRITICAL
2. **Deposit lag**: `deposit_lag > 100` blocks → WARNING
3. **Database down**: `db == "down"` → CRITICAL
4. **High error rate**: 5xx responses > 1% → WARNING

### Synthetic check from CI

The `Prod Health Check & Validation` workflow runs only on manual dispatch.
Push and scheduled triggers are disabled in `.github/workflows/prod-health-check.yml`.
The default `expect_down=true` skips all live requests and records the skip in
the run summary. A successful skipped run gives no evidence of availability.

Set `expect_down=false` to probe `https://tippy-egi.pages.dev`. The workflow
requires HTTP 200 from `/` and `/api/health`, rejects demo responses and checks
that health returns JSON with both `status` and `db` equal to `ok`. It then runs
`tests/test_production_health.py` and `tests/test_production_design.py`.
The separate [public preview](https://tippy-on-base.pages.dev/) serves static
sample data and cannot establish backend health.

## x402 payment reconciliation during the 020 upgrade

Stop older workers before migration. Revision 020 records each sweep against
the payment hashes that were visible to its worker. An invoice that received
several payments under an older release goes back into the queue for one
balance check. Verify the key and the destination before resuming the worker.
A delayed sweep may trigger a treasury shortfall warning. Check the invoice
addresses and the receive pool on chain, then reconcile the treasury before
resuming withdrawals. Do not add an unswept credit to user balances again.

## Deposit reconciliation during the 019 upgrade

1. Pause deposits and withdrawals, stop the old bot and web workers, and
   verify a backup before upgrading. Old workers do not check the new flags.
2. Run `alembic upgrade head` with the intended database URL. Revision 019
   retains balances and the journal. It holds old open deposits and rewinds
   the scanner to revisit the earliest known open block.
3. Start the new scanner with the same network, token and receiving address.
   Check scan lag and compare open liabilities with reserves before resuming
   payments. Use this read-only query for a count and amount in micro-USDC.

```sql
SELECT CASE
         WHEN orphaned THEN 'replaced block'
         WHEN ambiguous THEN 'multiple senders'
         WHEN block IS NULL OR block <= 0 THEN 'missing block'
         WHEN verified THEN 'verified, awaiting claim'
         ELSE 'awaiting confirmed observation'
       END AS state,
       COUNT(*) AS transfers, SUM(amount_micro) AS micro_usdc, MIN(block) AS oldest_block
FROM pending_deposits WHERE claimed = 0
GROUP BY 1 ORDER BY 1;
```

A missing transfer stays in liabilities until the scanner confirms that
its recorded block was replaced. A missing transfer, a change in the total or
a switch between single and multiple senders for the same block hash stops
the scan. The original liability stays on hold. Compare the receipt on another RPC
for the configured network, then retry with a consistent provider. A later
observation of the transaction can restore it at the new block.

For a missing block or multiple senders, reconcile the receipt, each Transfer
index, the linked wallets, x402 records and deposit journal before deciding
how to settle. Do not mark a row verified by hand, pay the first sender the
combined amount, or issue a second payment against the same hash. Keep the
amount reserved until reconciliation. A downgrade to 018 is blocked while
unverified open records exist. If a previously credited transfer disappears
in a deep reorganization, pause payouts and reconcile the reserve deficit
before resuming. The scanner cannot unwind a spent balance.

## Backup

Two scripts produce the same `tipbot_YYYYMMDD_HHMMSS.sql.gz` archives, and they
are not interchangeable — the retention differs, so say which one cron runs:

| Script | Retention | Also does |
|---|---|---|
| `bash ./scripts/backup_db.sh [dir]` | last **7** archives | nothing else; the plain manual backup |
| `bash ./scripts/backup_and_monitor.sh [--compose] [dir]` | last **14** archives, max **30** days | Reports dump and verification failures to `ALERT_WEBHOOK`, syncs to `BACKUP_REMOTE` and counts `users` rows |

Both pass `--clean --if-exists --no-owner --no-privileges --schema=public` and
both verify the archive by **payload, not size** through `scripts/pg_env.sh`:
`pg_archive_is_real` gunzips the first 20 lines and requires the
`PostgreSQL database dump` banner, because a `pg_dump` that dies mid-pipe leaves
a valid, non-empty gzip of nothing — 20 bytes that every size check accepted and
that restores "successfully" having restored no rows. A dump that fails or
carries no dump is deleted, not left in `backups/` looking like a backup.

`scripts/pg_env.sh` also holds `pg_path_probe`, which finds `pg_dump` / `psql`
when the PostgreSQL service install is not on `PATH` (true on a Windows host
with the service layout, and the reason a recovery died on "command not found"
at the moment it was needed).

### Manual Backup

Choose an execution mode. The default Compose stack has no exposed database port.
From the directory containing `docker-compose.yml`, use the database container's
own PostgreSQL client. The compressed file is written on the host.

```bash
bash ./scripts/backup_and_monitor.sh --compose ./backups
```

A native PostgreSQL installation can use either backup script. Set
`DATABASE_URL` to an address reachable by the native client.

```bash
bash ./scripts/backup_db.sh ./backups
```

Native mode reads missing settings from the project's `.env` with Python 3
and the application's `python-dotenv` dependency. Explicit environment settings
win, including empty values that disable alerts and remote sync. Compose mode
reads the optional `ALERT_WEBHOOK` and `BACKUP_REMOTE` only from the calling
environment. Use a dedicated remote directory because rsync uses `--delete`.

### Automated Backup (cron)

This job runs every six hours. Omit `--compose` for native PostgreSQL.
Run the job under the same Compose project name as the running stack.

```bash
0 */6 * * * bash /path/to/scripts/backup_and_monitor.sh --compose /path/to/backups >> /var/log/tippy-backup.log 2>&1
```

### Restore

**Restore overwrites data.** Stop writers first. Verify the chosen archive in
a separate database before accepting the prompt on the real destination.
Only restore trusted archives. The script checks for a valid gzip and a dump
header before asking for confirmation. It invokes `psql` with
`--single-transaction --variable=ON_ERROR_STOP=1` so a SQL error rolls back
the restore.

### Backup Verification

Set `BACKUP_FILE` to a specific archive. This Compose drill creates a new
database and stops if that name already exists. Confirm only the drill target.

```bash
(
  set -euo pipefail
  : "${BACKUP_FILE:?Select a trusted dump first}"
  drill="tippy_verify_$(date +%Y%m%d_%H%M%S)"
  docker compose exec -T db createdb -U tippy "$drill"
  bash ./scripts/restore_db.sh --compose "$drill" "$BACKUP_FILE"
  docker compose exec -T db psql -X -U tippy -v ON_ERROR_STOP=1 \
    -c "SELECT current_database(), version_num FROM alembic_version" \
    -c "SELECT count(*) FROM users" "$drill"
)
```

For a native instance, set `PGHOST`, `PGPORT`, `PGUSER` and authentication
for an isolated drill server. This subshell pins every step to the same target
and leaves the caller's original connection unchanged.

```bash
(
  set -euo pipefail
  : "${BACKUP_FILE:?Select a trusted dump first}"
  : "${PGHOST:?Choose the drill host}" "${PGPORT:?Set its port}" "${PGUSER:?Set its role}"
  drill="tippy_verify_$(date +%Y%m%d_%H%M%S)"
  createdb "$drill"
  export DATABASE_URL="postgresql:///$drill"
  bash ./scripts/restore_db.sh "$BACKUP_FILE"
  psql -X -v ON_ERROR_STOP=1 \
    -c "SELECT current_database(), version_num FROM alembic_version" \
    -c "SELECT count(*) FROM users" "$DATABASE_URL"
)
```

Compare the printed database name, revision, user count and ledger totals with
the backup record. Remove the disposable database after review. For an actual
recovery, use `bash ./scripts/restore_db.sh --compose tippy "$BACKUP_FILE"` or
a native shell with the intended `DATABASE_URL` explicitly exported. Apply
pending migrations on that destination and reconcile outstanding transfers
before restarting writers.

## Audit Logs

### Schema

Table: `audit_logs`

| Column | Type | Description |
|--------|------|-------------|
| id | BIGSERIAL | Primary key |
| created_at | BIGINT | Unix timestamp |
| user_id | BIGINT | Telegram ID (nullable) |
| action | TEXT | Action type |
| resource | TEXT | Resource identifier |
| metadata | JSONB | Additional context |
| ip_address | TEXT | Client IP (nullable) |
| success | BOOLEAN | Whether action succeeded |

### Action Types

- `withdraw` — User withdrawal initiated
- `deposit` — Deposit credited
- `admin_freeze` — Account frozen by admin
- `admin_unfreeze` — Account unfrozen
- `market_create` — Prediction market created
- `market_resolve` — Market resolved

### Query Examples

```sql
-- Failed actions in last hour
SELECT * FROM audit_logs
WHERE success = false
  AND created_at > EXTRACT(EPOCH FROM NOW()) - 3600;

-- User activity
SELECT action, count(*)
FROM audit_logs
WHERE user_id = 123456789
GROUP BY action;
```

### Withdrawal reconciliation

Use `tx_log` to follow payouts. An audit entry records an action and a hash
identifies a signed transaction. Neither proves that the recipient was paid.

```sql
-- Last 10 withdrawal requests, including terminal outcomes
SELECT id, created_at, tg_id, amount, status, tx_hash
FROM tx_log
WHERE kind = 'withdraw'
ORDER BY id DESC LIMIT 10;

-- All outstanding payouts, including legacy rows awaiting reconciliation
SELECT id, created_at, counterparty, amount, status, tx_hash
FROM tx_log
WHERE kind = 'withdraw'
  AND (status IS NULL OR status IN ('queued', 'pending'))
ORDER BY id;
```

Amounts are in millionths of a USDC. Keep account and address data private.

- `queued` means the amount and fee have been debited and the payout awaits a worker.
- `pending` without a hash means a worker has claimed the row. The watcher refunds
  an unsent request after `WITHDRAW_STUCK_TIMEOUT_SECONDS`.
- `pending` with a hash requires a receipt. If it is missing after the timeout,
  check the configured network and RPC availability, then investigate the hash.
  Keep the request pending and avoid manual refunds or duplicate payouts.
- For a direct payment, verify the token contract, sender, recipient and amount
  in the USDC `Transfer` event. For a vault batch, match each row to its
  `Distributed` or `DistributeSkipped` event from the configured vault.
  A successful batch receipt can include skipped payments.
- A verified payout becomes `done`. A reverted transaction or skipped payment
  becomes `refunded`, restoring both principal and the original fee.

## Incident Response

### Insolvency Alert

The canary runs inside the bot process every 60 s (`bot/solvency.py`) and speaks by
**verdict**, not by tick: `blind` (reserves unreadable), `insolvent`, `low_margin`
(under a 5 % buffer) or none. A verdict that is unchanged since the last message is
repeated at most every `_ALERT_REPEAT` (6 h), so a deficit that lasts a day is five
messages, not 288 — a channel cried on every five minutes is a channel that gets
muted. A change is sent immediately (floored by `_ALERT_COOLDOWN`, 5 min), recovery
included: `SOLVENCY RESTORED` names the verdict it replaced and the buffer it now
holds. A message Telegram refused leaves the verdict unrecorded, so the next pass
retries in a minute instead of waiting out the repeat window.

What the operator sees in the log rather than the chat: `solvency: reserves=… owed=…
solvent=…` on every measurable pass, and `solvency: blind, reserves unreadable` while
the RPC is down — that line is what tells a blind canary apart from a dead one.

1. Check `GET /api/solvency` for details
2. Verify on-chain reserves: `base.vault_balance()` or `base.hot_balance()`
3. Check for large unprocessed withdrawals
4. If reserves are correct, check for accounting bugs in `ledger.total_liabilities()`
5. If the alert was `SOLVENCY CHECK BLIND`, the deficit may be real and simply
   unreadable: check the RPC endpoint and `VAULT_ADDRESS` before trusting the verdict —
   `/api/solvency` answers `null` for `solvent`, `reserve_usdc` and `coverage_pct` when
   no reserve leg is readable, while `/metrics` answers `-1` for the same failure

### Deposit Scanner Lag

1. Check RPC node status: `base.w3.eth.block_number`
2. Verify RPC endpoint is responsive
3. Check the deposit watcher: `docker compose logs app | grep -i "deposit poll failed"`
   (the watcher logs its failures under the `tipbot` logger; a healthy scanner prints nothing)
4. Restart bot if lag persists > 100 blocks

### Database Failure

1. Check Postgres status: `systemctl status postgresql`
2. Check connection: `psql -X -c "SELECT 1;" "$DATABASE_URL"` or `docker compose exec -T db psql -X -U tippy -d tippy -c "SELECT 1;"`
3. Restore connectivity first. For confirmed data loss, stop writers and follow the [restore procedure](#restore).
4. Apply migrations: `alembic upgrade head`

## Security

### Secret Rotation

1. Rotate `HOT_WALLET_KEY`:
   - Generate new key: `python -c "from eth_account import Account; print(Account.create().key.hex())"`
   - Transfer funds from old to new wallet
   - Update `.env` and restart bot

2. Rotate `WALLET_ENC_KEY`:
   - Run: `python scripts/reencrypt_wallets.py`
   - Update `.env` and restart bot

3. Rotate `SECRET_KEY`:
   - Update `.env` and restart bot
   - **Note**: Invalidates all active sessions

### Audit Log Review

Weekly review checklist:
- [ ] Check for failed withdrawal attempts (possible attack)
- [ ] Verify no unauthorized admin actions
- [ ] Review the payouts the ledger flagged `large_withdraw` (at or above
      `WITHDRAW_LARGE_USDC_THRESHOLD`, 500 USDC by default)
- [ ] Check for unusual patterns (rapid withdrawals, new user activity)

### Withdrawal bounds the operator sets

- `WITHDRAW_LARGE_USDC_THRESHOLD` (500 USDC by default) is what the ledger compares a
  payout against: at or above it, `check_aml_withdraw` writes a `large_withdraw` row into
  `suspicious_activity` and, with `SOLVENCY_ALERT_CHAT_ID` set, the alert chat gets the
  line. It does not block the withdrawal — the flag is a review queue, not a refusal.
- That chat resolves as `SOLVENCY_ALERT_CHAT_ID`, then `ADMIN_TG_ID`, then `OWNER_ID`: with the
  first two left blank in `.env` — which is what this host carried — the watcher answered
  `no SOLVENCY_ALERT_CHAT_ID set, cannot send solvency alert` in `data/runtime/origin.err.log`
  and dropped the line, while `_notify_aml` dropped an AML flag without a word at all. Both
  reach the owner now when no narrower chat is set, and a flag with nowhere to go is logged.
  A resolved chat is not a delivered message: a chat the bot cannot write to fails the way a
  missing one did, so read the first alert rather than assuming it arrived.
- When a user who already completed three withdrawals in the last hour requests a fourth,
  `check_aml_withdraw` writes a `rapid_withdraw` flag the same way. The count and the
  window are fixed in `bot/ledger/_withdraw.py`, so there is no knob to loosen here.
- `VAULT_RELAYER_DAILY_USDC` (5,000 USDC by default) is *not* a runtime limit: it is the
  value `scripts/deploy_vault.py` passes to `setDailyLimit` when it deploys the vault. A
  queue larger than that drains over more than one day, and editing this line afterwards
  changes the contract not at all — move the on-chain limit with `setDailyLimit` from the
  owner key, then restate the number here.

## Performance

### Database Optimization

```sql
-- Check table sizes
SELECT relname, pg_size_pretty(pg_total_relation_size(relid))
FROM pg_catalog.pg_statio_all_tables
WHERE schemaname = 'public'
ORDER BY pg_total_relation_size(relid) DESC;

-- Analyze slow queries
EXPLAIN ANALYZE SELECT * FROM tx_log WHERE tg_id = 123456;

-- Vacuum after large deletes
VACUUM ANALYZE audit_logs;
```

### Rate Limiting

Environment variables:
- `WEB_RATE_LIMIT` — Max requests per window (default: 60)
- `WEB_RATE_WINDOW` — Window size in seconds (default: 60)
- `WEB_RATE_MAX_CLIENTS` — Max tracked clients (default: 10000)

Adjust based on traffic patterns. Monitor 429 responses in metrics.
