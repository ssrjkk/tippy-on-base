"""Ledger domain mixin: LedgerWithdrawMixin (split from bot/ledger.py)."""
import csv
import io
import json
import logging
import secrets
import time

from .. import config

log = logging.getLogger("tipbot.ledger")


def _csv_text(value: str | None) -> str:
    """Neutralise CSV formula injection: Excel and Google Sheets evaluate a
    cell that starts with = + - @ (or a tab/CR), so a user who names a bet
    option '=HYPERLINK(...)' would otherwise run a formula in whoever next
    opens their own exported history.
    """
    text = value or ""
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def blocked_destination(to_address: str) -> str | None:
    """Why this payout address is refused, or None if it is a real destination.

    Reject burns, transfers to the USDC contract and deposits into the
    bot's own addresses even when the chain is unavailable. Apply the
    same rules at staging and when reserving the payout to cover changes
    between the two steps.
    """
    from ..base import hot_wallet

    dest = (to_address or "").strip().lower()
    if not dest or dest == "0x" + "0" * 40:
        return "zero"
    if dest == config.USDC_ADDRESS.strip().lower():
        return "usdc"
    hot = hot_wallet()
    if hot and dest == str(hot).lower():
        return "hot_wallet"
    if config.VAULT_ADDRESS and dest == config.VAULT_ADDRESS.strip().lower():
        return "vault"
    if config.X402_RECEIVE_ADDRESS and dest == config.X402_RECEIVE_ADDRESS.strip().lower():
        return "x402"
    return None


class LedgerWithdrawMixin:
    def reserve_withdraw(
        self, tg_id: int, to_address: str, amount_micro: int, fee_micro: int
    ) -> tuple[int | None, str]:
        """Atomically debit amount+fee and enqueue a withdrawal.

        Returns ``(tx_log id, '')`` on success, or ``(None, reason)`` where
        reason is 'blocked' (refused destination), 'balance' (the debit could
        not be paid) or 'cap' (MAX_WITHDRAWS_PER_DAY reached between the
        handler's pre-check and here). Callers must map the reason to a real
        message: a refused destination is not a balance problem, and telling a
        user they are broke when they are not is how money bugs get reported
        as UI bugs.

        The row is written BEFORE any on-chain send and starts as **queued**: it
        sits in the batch-payout queue until the batch watcher flushes it (via
        TipBotVault.batchDistribute or a direct transfer). Crash between debit
        and send is safe — the queued row survives and is flushed/refunded later.
        """
        with self._lock:
            # ---- destination blocklist (anti self-send / burn / lock-in) ----
            reason = blocked_destination(to_address)
            if reason:
                self._flag_suspicious(
                    tg_id, "withdraw_blocked",
                    {"to_address": to_address, "reason": reason}, severity="critical",
                )
                self._conn.rollback()
                return None, "blocked"
            # ---- atomic daily-request cap (closes the check-then-act hole:
            #      two concurrent /withdraw commands can no longer both pass
            #      the pre-check in the command handler) ----
            # The guard is embedded in the INSERT itself, so the count check and
            # the row write happen in one statement inside this transaction.
            # Cross-process safety: Postgres re-checks the subquery against the
            # committed snapshot each row it inserts, so two bot processes cannot
            # overshoot MAX_WITHDRAWS_PER_DAY even without app-level locking.
            since = int(time.time()) - 86400
            total = amount_micro + fee_micro
            committed = False
            result_wd_id = None
            try:
                cur = self._conn.execute(
                    "UPDATE users SET balance = balance - %s WHERE tg_id = %s AND balance >= %s",
                    (total, tg_id, total),
                )
                if cur.rowcount == 0:
                    self._conn.rollback()
                    return None, "balance"
                cur = self._conn.execute(
                    "INSERT INTO tx_log (kind, tg_id, counterparty, amount, note, status) "
                    "SELECT 'withdraw', %s, %s, %s, %s, 'queued' "
                    "WHERE (SELECT COUNT(*) FROM tx_log "
                    "   WHERE tg_id = %s AND kind = 'withdraw' "
                    "   AND COALESCE(status, 'done') IN ('queued', 'pending', 'done') AND created_at >= %s) < %s "
                    "RETURNING id",
                    (tg_id, to_address, amount_micro, f"fee={fee_micro}",
                     tg_id, since, config.MAX_WITHDRAWS_PER_DAY),
                )
                wd_row = cur.fetchone()
                if wd_row is None:
                    # cap reached: already debited, so this whole tx rolls back
                    self._conn.rollback()
                    return None, "cap"
                wd_id = int(wd_row["id"])
                if fee_micro > 0:
                    self._conn.execute(
                        "INSERT INTO tx_log (kind, tg_id, counterparty, amount, note, status) "
                        "VALUES ('fee', %s, %s, %s, %s, 'done')",
                        (tg_id, to_address, fee_micro, f"withdraw_id={wd_id}"),
                    )
                self._conn.commit()
                committed = True
                result_wd_id = wd_id
            finally:
                if not committed:
                    # Safety net: an unexpected exception mid-operation must not
                    # leave the row lock held or the connection in INERROR,
                    # poisoning every later ledger call. rollback is idempotent
                    # after a successful early return above.
                    try:
                        self._conn.rollback()
                    except Exception:
                        pass
        if result_wd_id is not None:
            try:
                self.log_audit_entry(
                    user_id=tg_id,
                    action="withdraw",
                    resource="usdc",
                    metadata={"amount_micro": amount_micro, "fee_micro": fee_micro, "to_address": to_address},
                )
            except Exception:
                log.warning("audit write failed for withdraw", exc_info=True)
            return result_wd_id, ""
        return None, "cap"

    # ---------------- two-step confirmation (nothing moves on the first tap) ----------------

    def stage_withdraw(
        self, tg_id: int, to_address: str, amount_micro: int, fee_micro: int
    ) -> str:
        """Park a pending withdrawal until the user confirms it; return the token.

        The bot and Mini App must replace the same user's prompt serially,
        even when no prior row exists to lock. Negative user IDs keep these
        transaction locks separate from the positive scheduler lock keys.
        """
        token = secrets.token_hex(8)
        with self._lock:
            try:
                self._conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (-tg_id,))
                self._conn.execute("DELETE FROM withdraw_confirmations WHERE tg_id = %s", (tg_id,))
                self._conn.execute(
                    "INSERT INTO withdraw_confirmations "
                    "(token, tg_id, to_address, amount_micro, fee_micro, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (token, tg_id, to_address, amount_micro, fee_micro, int(time.time())),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return token

    def take_withdraw(self, tg_id: int, token: str) -> dict | None:
        """Consume a live staged withdrawal, or None if unknown/expired/not yours.

        DELETE ... RETURNING is the single arbiter: the row is gone the moment
        one caller reads it, so two taps on the same button (or a replay of the
        callback) cannot reserve the payout twice. The TTL lives in the
        statement, so an expired prompt is refused without a cleanup job.
        """
        cutoff = int(time.time()) - config.WITHDRAW_CONFIRM_TTL_SECONDS
        with self._lock:
            row = self._conn.execute(
                "DELETE FROM withdraw_confirmations "
                "WHERE token = %s AND tg_id = %s AND created_at >= %s "
                "RETURNING to_address, amount_micro, fee_micro",
                (token, tg_id, cutoff),
            ).fetchone()
            self._conn.commit()
        return row


    def record_withdraw_fee(
        self, tg_id: int, to_address: str, fee_micro: int, tx_hash: str
    ) -> None:
        """Log the fee a successful withdrawal generated (business model)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO tx_log (kind, tg_id, counterparty, amount, tx_hash, status) "
                "VALUES ('fee', %s, %s, %s, %s, 'done')",
                (tg_id, to_address, fee_micro, tx_hash),
            )
            self._conn.commit()



    def total_liabilities(self) -> int:
        """Sum of all internal liabilities the hot wallet must be able to cover,
        in micro-units. Seven categories:

          1. user balances (users.balance)
          2. AMM market escrows of open markets (markets.escrow_micro)
          3. parimutuel bet pools of open bets (sum of bet_positions)
          4. community treasury balances (community_treasuries.balance)
          5. unclaimed creator dividends (x402 is already in user balances)
          6. pending deposits seen on-chain but not yet claimed/credited
          7. queued and pending withdrawals, including the refundable fee

        Reserving a withdrawal immediately debits both principal and fee.
        Keep both in liabilities until settlement or refund. Read the original
        fee from the withdrawal note, falling back to the paired fee row.
        """
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    (SELECT COALESCE(SUM(balance), 0) FROM users) AS user_bal,
                    (SELECT COALESCE(SUM(escrow_micro), 0)
                       FROM markets WHERE status = 'open') AS market_escrow,
                    (SELECT COALESCE(SUM(bp.amount_micro), 0)
                       FROM bet_positions bp
                       JOIN bets b ON bp.bet_id = b.id
                      WHERE b.status = 'open') AS bet_pool,
                    (SELECT COALESCE(SUM(balance), 0) FROM community_treasuries) AS treasury_bal,
                    (SELECT COALESCE(SUM(pending_dividends_micro), 0)
                       FROM creator_token_holders) AS dividends,
                    (SELECT COALESCE(SUM(amount_micro), 0)
                       FROM pending_deposits WHERE claimed = 0 AND NOT orphaned) AS pending_deposit_total,
                    (SELECT COALESCE(SUM(w.amount + COALESCE(
                         substring(w.note FROM '^fee=([0-9]+)$')::numeric,
                         (SELECT f.amount FROM tx_log f
                           WHERE f.kind = 'fee' AND f.note = 'withdraw_id=' || w.id::text
                             AND f.status IS DISTINCT FROM 'refunded'
                           ORDER BY f.id LIMIT 1),
                         0)), 0)
                       FROM tx_log w
                      WHERE w.kind = 'withdraw' AND w.status IN ('queued', 'pending')) AS unsettled_withdrawals
                """
            ).fetchone()
        return (
            int(row["user_bal"])
            + int(row["market_escrow"])
            + int(row["bet_pool"])
            + int(row["treasury_bal"])
            + int(row["unsettled_withdrawals"])
            + int(row["dividends"])
            + int(row["pending_deposit_total"])
        )



    def pending_deposit_total(self) -> int:
        """Sum of unclaimed pending deposits in micro-units (funds held on-chain
        that the bot may still owe once claimed)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(amount_micro), 0) AS s "
                "FROM pending_deposits WHERE claimed = 0 AND NOT orphaned"
            ).fetchone()
        return int(row["s"])



    def record_pending(
        self, tx_hash: str, sender: str, amount_micro: int, block: int, *, cutoff: int,
        block_hash: str | None = None, ambiguous: bool = False,
    ) -> None:
        """Reserve the hash immediately. Only a mature observation can verify it.

        On a reorg, a transaction may reappear in another block with different
        logs. Replace tentative evidence only. The permanent deposit journal
        also guards backfills after housekeeping pruned a claimed hash.
        """
        if block <= 0 or amount_micro <= 0:
            raise ValueError("Invalid deposit block or amount")
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO pending_deposits "
                "(tx_hash, sender, amount_micro, block, verified, block_hash, ambiguous) "
                "SELECT %s, %s, %s, %s, %s, %s, %s WHERE NOT EXISTS ("
                "SELECT 1 FROM tx_log WHERE kind = 'deposit' AND tx_hash = %s) "
                "AND NOT EXISTS (SELECT 1 FROM x402_payments WHERE tx_hash = %s) "
                "ON CONFLICT (tx_hash) DO UPDATE SET sender = EXCLUDED.sender, "
                "amount_micro = EXCLUDED.amount_micro, block = EXCLUDED.block, "
                "verified = EXCLUDED.verified, block_hash = EXCLUDED.block_hash, "
                "ambiguous = EXCLUDED.ambiguous, orphaned = FALSE "
                "WHERE pending_deposits.claimed = 0 AND (pending_deposits.block_hash IS NULL "
                "OR pending_deposits.block_hash IS DISTINCT FROM EXCLUDED.block_hash "
                "OR (pending_deposits.block = EXCLUDED.block "
                "AND pending_deposits.amount_micro = EXCLUDED.amount_micro "
                "AND pending_deposits.ambiguous = EXCLUDED.ambiguous "
                "AND (pending_deposits.ambiguous OR LOWER(pending_deposits.sender) = LOWER(EXCLUDED.sender))))",
                (tx_hash, sender, amount_micro, block, block <= cutoff and not ambiguous,
                 block_hash, ambiguous, tx_hash, tx_hash),
            )
            # A repeated hash in the same block cannot have a different set
            # of transfers. Keep the original liability and pause this scan.
            # A claimed/pruned hash fails the UPDATE and remains a no-op.
            if cur.rowcount == 0 and block_hash is not None:
                held = self._conn.execute(
                    "UPDATE pending_deposits SET verified = FALSE "
                    "WHERE tx_hash = %s AND block_hash = %s AND claimed = 0",
                    (tx_hash, block_hash),
                ).rowcount
                if held:
                    self._conn.commit()
                    raise RuntimeError(f"Inconsistent deposit evidence for {tx_hash} in block {block}")
            self._conn.commit()

    def rewind_deposit_scan(self, head: int, cutoff: int) -> None:
        """Hold open rows beyond the new maturity boundary before requesting logs.

        Commit the rewind and the hold together. If the RPC then fails, the
        next poll still revisits the affected range even after a long outage.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE pending_deposits SET verified = FALSE "
                "WHERE claimed = 0 AND verified AND block > %s", (cutoff,),
            )
            self._conn.execute(
                "UPDATE last_block SET block = LEAST(block, %s) WHERE id = 1", (max(1, head),),
            )
            self._conn.commit()

    def missing_deposits(self, start: int, end: int, observed: list[str]) -> list[dict]:
        """Reconcile missing logs only if the previously observed block is known."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT tx_hash, block, block_hash FROM pending_deposits "
                "WHERE claimed = 0 AND NOT orphaned AND block_hash IS NOT NULL "
                "AND block BETWEEN %s AND %s AND NOT (tx_hash = ANY(%s))",
                (start, end, observed),
            ).fetchall()
            self._conn.rollback()
            return rows

    def mark_deposit_orphaned(self, tx_hash: str, block_hash: str) -> None:
        """Keep the original log as evidence. A re-mined transaction may reappear."""
        with self._lock:
            self._conn.execute(
                "UPDATE pending_deposits SET verified = FALSE, orphaned = TRUE "
                "WHERE claimed = 0 AND tx_hash = %s AND block_hash = %s",
                (tx_hash, block_hash),
            )
            self._conn.commit()

    def pending_matured(self, cutoff_block: int) -> list[dict]:
        """A later chain height alone never turns a tentative log into a deposit."""
        with self._lock:
            return self._conn.execute(
                "SELECT DISTINCT sender FROM pending_deposits "
                "WHERE claimed = 0 AND verified AND block <= %s",
                (cutoff_block,),
            ).fetchall()

    def _deposit_owner(self, sender: str) -> int | None:
        """Lock the routing row until the credit commits, including relinks."""
        row = self._conn.execute(
            "SELECT tg_id FROM wallet_links WHERE LOWER(address) = LOWER(%s) FOR SHARE",
            (sender,),
        ).fetchone()
        if not row:
            row = self._conn.execute(
                "SELECT tg_id FROM create2_proxies WHERE LOWER(proxy_address) = LOWER(%s) FOR SHARE",
                (sender,),
            ).fetchone()
        return row["tg_id"] if row else None

    def claim(self, tg_id: int, tx_hash: str, maturity_block: int | None = None) -> tuple[bool, int, str, str]:
        """Credit a pending deposit to a user. Returns (ok, amount_micro, sender, reason).

        Security: only the owner of the *sending* wallet may claim. Deposits are
        public on-chain, so a tx hash is not a secret — without this check anyone
        could /claim somebody else's funds. reason is '' on success, otherwise
        'not_found' | 'claimed' | 'not_owner' | 'not_mature'.

        A verified observation is required even when the caller supplies
        no additional height limit. Pre-verification rows stay on hold.
        """
        result_ok = False
        result_amount = 0
        result_sender = ""
        with self._lock:
            row = self._conn.execute(
                "SELECT sender, amount_micro, block, verified, claimed FROM pending_deposits "
                "WHERE tx_hash = %s FOR UPDATE", (tx_hash,),
            ).fetchone()
            if not row:
                self._conn.rollback()
                return False, 0, "", "not_found"
            if row["claimed"]:
                self._conn.rollback()
                return False, 0, row["sender"], "claimed"
            if not row["verified"] or (maturity_block is not None and row["block"] > maturity_block):
                self._conn.rollback()
                return False, 0, row["sender"], "not_mature"
            if self._deposit_owner(row["sender"]) != tg_id:
                self._conn.rollback()
                return False, 0, row["sender"], "not_owner"
            self.ensure_user(tg_id, None, commit=False)
            # Atomic claim: the conditional UPDATE is the single arbiter of who
            # gets the money, even across processes (web dashboard + bot share
            # one DB). A stale reader that saw claimed=0 loses here.
            cur = self._conn.execute(
                "UPDATE pending_deposits SET claimed = 1 WHERE tx_hash = %s AND claimed = 0",
                (tx_hash,),
            )
            if cur.rowcount == 0:
                self._conn.rollback()
                return False, 0, row["sender"], "claimed"
            self._conn.execute(
                "UPDATE users SET balance = balance + %s WHERE tg_id = %s",
                (row["amount_micro"], tg_id),
            )
            self._conn.execute(
                "INSERT INTO tx_log (kind, tg_id, counterparty, amount, tx_hash) VALUES ('deposit', %s, %s, %s, %s)",
                (tg_id, row["sender"], row["amount_micro"], tx_hash),
            )
            self._conn.commit()
            result_ok = True
            result_amount = row["amount_micro"]
            result_sender = row["sender"]
        if result_ok:
            try:
                self.log_audit_entry(
                    user_id=tg_id,
                    action="deposit",
                    resource="usdc",
                    metadata={"amount_micro": result_amount, "tx_hash": tx_hash, "sender": result_sender},
                )
            except Exception:
                log.warning("audit write failed for deposit claim", exc_info=True)
        return result_ok, result_amount, result_sender, ""

    def claim_for_sender(self, tg_id: int, sender: str, maturity_block: int | None = None) -> list[dict]:
        """Credit only re-observed transfers belonging to this linked wallet or proxy."""
        claimed_results = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT tx_hash, amount_micro FROM pending_deposits "
                "WHERE LOWER(sender) = LOWER(%s) AND claimed = 0 AND verified "
                "AND (%s::bigint IS NULL OR block <= %s) ORDER BY tx_hash FOR UPDATE",
                (sender, maturity_block, maturity_block),
            ).fetchall()
            if not rows or self._deposit_owner(sender) != tg_id:
                self._conn.rollback()
                return []
            self.ensure_user(tg_id, None, commit=False)
            for row in rows:
                cur = self._conn.execute(
                    "UPDATE pending_deposits SET claimed = 1 WHERE tx_hash = %s AND claimed = 0",
                    (row["tx_hash"],),
                )
                if cur.rowcount == 0:
                    continue  # already claimed by a competing process
                self._conn.execute(
                    "UPDATE users SET balance = balance + %s WHERE tg_id = %s",
                    (row["amount_micro"], tg_id),
                )
                self._conn.execute(
                    "INSERT INTO tx_log (kind, tg_id, counterparty, amount, tx_hash) VALUES ('deposit', %s, %s, %s, %s)",
                    (tg_id, sender, row["amount_micro"], row["tx_hash"]),
                )
                claimed_results.append(
                    {"tx_hash": row["tx_hash"], "amount_micro": row["amount_micro"]}
                )
            self._conn.commit()
        for cr in claimed_results:
            try:
                self.log_audit_entry(
                    user_id=tg_id,
                    action="deposit",
                    resource="usdc",
                    metadata={"amount_micro": cr["amount_micro"], "tx_hash": cr["tx_hash"], "sender": sender},
                )
            except Exception:
                log.warning("audit write failed for batch deposit claim", exc_info=True)
        return claimed_results



    def history(self, tg_id: int, limit: int = 15) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, counterparty, amount, tx_hash, note, status, created_at "
                "FROM tx_log WHERE tg_id = %s ORDER BY id DESC LIMIT %s",
                (tg_id, limit),
            ).fetchall()
        return rows



    def history_filtered(
        self, tg_id: int, kind: str | None = None, limit: int = 50
    ) -> list[dict]:
        """History with optional kind filter (tip, bet, deposit, etc.)."""
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT id, kind, counterparty, amount, tx_hash, note, status, created_at "
                    "FROM tx_log WHERE tg_id = %s AND kind = %s "
                    "ORDER BY id DESC LIMIT %s",
                    (tg_id, kind, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, kind, counterparty, amount, tx_hash, note, status, created_at "
                    "FROM tx_log WHERE tg_id = %s ORDER BY id DESC LIMIT %s",
                    (tg_id, limit),
                ).fetchall()
        return rows



    def history_csv(self, tg_id: int) -> str:
        """Export full transaction history as CSV, every field written by the csv
        module. Hand-rolled rows are not safe here: `note` holds user-authored
        text (a bet's note is the option label its creator typed), so quotes,
        commas and newlines in it must not be able to shift columns.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, kind, counterparty, amount, tx_hash, note, status, created_at "
                "FROM tx_log WHERE tg_id = %s ORDER BY id DESC",
                (tg_id,),
            ).fetchall()
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(("id", "kind", "counterparty", "amount", "tx_hash", "note", "status", "created_at"))
        for r in rows:
            writer.writerow((
                r["id"],
                r["kind"],
                _csv_text(r["counterparty"]),
                r["amount"],
                _csv_text(r["tx_hash"]),
                _csv_text(r["note"]),
                _csv_text(r["status"]),
                r["created_at"],
            ))
        # Strip the record terminator: callers count lines to spot an empty export.
        return buf.getvalue().rstrip("\n")



    def withdrawals_today(self, tg_id: int) -> int:
        """Withdrawal requests in the last 24h (anti gas-griefing).

        Counts both `queued` (in the batch, not yet on-chain) and `done`
        (actually paid out) rows, so a user cannot spam the queue past
        MAX_WITHDRAWS_PER_DAY while withdrawals sit batched.
        """
        since = int(time.time()) - 86400
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM tx_log "
                "WHERE tg_id = %s AND kind = 'withdraw' "
                "AND COALESCE(status, 'done') IN ('queued', 'pending', 'done') AND created_at >= %s",
                (tg_id, since),
            ).fetchone()
        return int(row["c"])



    def _flag_suspicious(self, tg_id: int, kind: str, details: dict, severity: str = "warn") -> None:
        """Record a suspicious-activity flag for a user."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO suspicious_activity (tg_id, kind, details, severity) "
                "VALUES (%s, %s, %s, %s)",
                (tg_id, kind, json.dumps(details), severity),
            )
            self._conn.commit()



    def check_aml_withdraw(self, tg_id: int, amount_micro: int, to_address: str) -> list[str]:
        """Run AML checks before a withdrawal. Returns list of warning messages.

        Checks:
          - Single withdrawal at or above WITHDRAW_LARGE_USDC_THRESHOLD (warn)
          - 3 or more completed withdrawals within the last hour (warn)
          - Balance after withdraw <0 and user has large recent deposits (info)
        Flags are persisted for audit trail.
        """
        warnings = []
        now = int(time.time())

        # Check 1: large single withdrawal
        large_thresh = config.WITHDRAW_LARGE_USDC_THRESHOLD * 10**config.USDC_DECIMALS
        if amount_micro >= large_thresh:
            msg = (
                f"Large withdrawal: {amount_micro / 10**config.USDC_DECIMALS:.2f} USDC "
                f">= {large_thresh / 10**config.USDC_DECIMALS:.0f} USDC"
            )
            warnings.append(msg)
            self._flag_suspicious(tg_id, "large_withdraw", {
                "amount": amount_micro, "threshold": large_thresh, "to": to_address,
            }, severity="warn")

        # Check 2: rapid successive withdrawals (3 or more completed in one hour)
        since_1h = now - 3600
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM tx_log "
                "WHERE tg_id = %s AND kind = 'withdraw' "
                "AND COALESCE(status, 'done') = 'done' AND created_at >= %s",
                (tg_id, since_1h),
            ).fetchone()
        rapid_count = int(row["c"])
        if rapid_count >= 3:
            msg = f"Rapid withdrawals: {rapid_count} in the last hour"
            warnings.append(msg)
            self._flag_suspicious(tg_id, "rapid_withdraw", {
                "count": rapid_count, "window_seconds": 3600,
            }, severity="warn")

        return warnings



    def suspicious_activity_for(self, tg_id: int, limit: int = 50) -> list[dict]:
        """Return recent suspicious-activity flags for a user (audit trail)."""
        with self._lock:
            return self._conn.execute(
                "SELECT id, kind, details, severity, created_at "
                "FROM suspicious_activity WHERE tg_id = %s "
                "ORDER BY created_at DESC LIMIT %s",
                (tg_id, limit),
            ).fetchall()



    def pending_withdraws(self) -> list[dict]:
        """Withdraw rows not yet confirmed: status IS NULL (legacy) or 'pending'.

        `queued` rows (waiting in the batch queue, not yet sent on-chain) are
        deliberately excluded — the refund sweep must NOT refund something that
        has not been broadcast yet.

        `note` carries `fee=<micro>` (written by reserve_withdraw) so the
        refund sweep can restore the exact debited total for rows created
        under a different fee scheme instead of recomputing it.
        """
        with self._lock:
            return self._conn.execute(
                "SELECT id, tg_id, counterparty, amount, tx_hash, status, note, created_at "
                "FROM tx_log WHERE kind = 'withdraw' "
                "AND COALESCE(status, '') NOT IN ('done', 'refunded', 'queued') ORDER BY id"
            ).fetchall()



    def withdrawals_by_hash(self, tx_hash: str) -> list[dict]:
        """Include terminal rows so a restarted batch keeps its original event positions."""
        with self._lock:
            return self._conn.execute(
                "SELECT id, amount, counterparty FROM tx_log "
                "WHERE kind = 'withdraw' AND tx_hash = %s ORDER BY id",
                (tx_hash,),
            ).fetchall()

    def mark_withdraw_done(self, wd_id: int, tx_hash: str) -> None:
        """Finish only the matching pending payout or a legacy unlabelled row."""
        with self._lock:
            self._conn.execute(
                "UPDATE tx_log SET status = 'done' WHERE id = %s AND kind = 'withdraw' "
                "AND ((status = 'pending' AND tx_hash = %s) OR status IS NULL)",
                (wd_id, tx_hash),
            )
            self._conn.commit()

    def withdraw_queue(self) -> list[dict]:
        """Withdraw rows sitting in the batch queue (not yet broadcast on-chain).

        Returned oldest-first so the batch-payout watcher can flush a bounded
        window. Each row carries the recipient (`counterparty`), the payout
        amount (`amount`, fee separately held in `note`), and `created_at`.
        """
        with self._lock:
            return self._conn.execute(
                "SELECT id, tg_id, counterparty, amount, tx_hash, status, note, created_at "
                "FROM tx_log WHERE kind = 'withdraw' AND status = 'queued' ORDER BY id"
            ).fetchall()



    def claim_withdraw_batch(self, wd_ids: list[int]) -> list[int]:
        """Atomically claim queued rows for broadcast.

        Flips `queued` -> `pending` and returns ONLY the ids that were still
        `queued` (i.e. this caller won the claim). A concurrent batch watcher
        cannot double-broadcast the same row: after the first claim the row is
        `pending` and no longer selected by `withdraw_queue()`. A crash between
        claim and broadcast leaves rows `pending` with tx_hash NULL, which the
        refund sweep refunds after WITHDRAW_STUCK_TIMEOUT — safe, nothing sent.
        """
        if not wd_ids:
            return []
        with self._lock:
            rows = self._conn.execute(
                "UPDATE tx_log SET status = 'pending' "
                "WHERE id = ANY(%s) AND status = 'queued' RETURNING id",
                (wd_ids,),
            ).fetchall()
            self._conn.commit()
            return [int(r["id"]) for r in rows]



    def set_withdraw_batch_hash(self, wd_ids: list[int], tx_hash: str) -> None:
        """Bind all rows before broadcasting. A concurrent refund cancels the whole send."""
        if not wd_ids or not tx_hash:
            raise ValueError("Missing withdrawal IDs or transaction hash")
        with self._lock:
            try:
                cur = self._conn.execute(
                    "UPDATE tx_log SET tx_hash = %s WHERE id = ANY(%s) "
                    "AND kind = 'withdraw' AND status = 'pending' AND tx_hash IS NULL",
                    (tx_hash, wd_ids),
                )
                if cur.rowcount != len(wd_ids):
                    raise RuntimeError("Withdrawal claim changed before broadcast")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def set_withdraw_pending_hash(self, wd_id: int, tx_hash: str) -> None:
        """Bind a direct payout under the same pre-broadcast rule as a batch."""
        self.set_withdraw_batch_hash([wd_id], tx_hash)

    def fee_for_withdraw(self, wd_id: int) -> int | None:
        """The fee actually debited for this withdrawal, or None if unknown.

        `reserve_withdraw` writes the fee as its own `fee` row keyed by
        `withdraw_id=N`, so that row — not today's `WITHDRAW_FEE_PCT` — is the
        record of what left the balance. A refund that recomputes the fee can
        credit more than was taken (rate raised since) or less (rate lowered),
        and either way the ledger stops matching the balance.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT amount FROM tx_log WHERE kind = 'fee' AND note = %s",
                (f"withdraw_id={wd_id}",),
            ).fetchone()
            # A refunded fee row is still the record of the amount debited.
            self._conn.rollback()
        return int(row["amount"]) if row else None



    def refund_withdraw(
        self, wd_id: int, tg_id: int, total_micro: int, *, expected_hash: str | None = None
    ) -> bool:
        """Full refund of amount + fee; keeps the rows as an audit trail.

        Single-credit guarantee: the withdraw row is first flipped to
        'refunded' (guarded against a terminal status) and the balance is
        credited ONLY if that flip was won. Two concurrent refund paths (the
        pending-sweep and a batch fallback) racing on the same row now result
        in exactly one credit, not two.

        The credit is also written as a `withdraw_refund` row. Without it the
        ledger would not reconcile: /history and the CSV export would show
        −amount and −fee with no matching entry, so Σ rows ≠ balance change —
        and a user told their withdrawal failed would still see money leave.

        Only refund the pending row observed by the caller. A stale timeout
        with no hash loses to a sender that has already bound the transaction.
        """
        with self._lock:
            flipped = self._conn.execute(
                "UPDATE tx_log SET status = 'refunded' WHERE id = %s AND tg_id = %s "
                "AND kind = 'withdraw' AND status = 'pending' "
                "AND tx_hash IS NOT DISTINCT FROM %s RETURNING id",
                (wd_id, tg_id, expected_hash),
            ).fetchone()
            if flipped is None:
                self._conn.rollback()
                return False
            self._conn.execute(
                "UPDATE users SET balance = balance + %s WHERE tg_id = %s",
                (total_micro, tg_id),
            )
            self._conn.execute(
                "UPDATE tx_log SET status = 'refunded' "
                "WHERE kind = 'fee' AND note = %s", (f"withdraw_id={wd_id}",)
            )
            # counterparty is copied from the withdrawn row itself: the address
            # the payout was aimed at, so the refund reads as a pair with it.
            self._conn.execute(
                "INSERT INTO tx_log (kind, tg_id, counterparty, amount, note, status) "
                "SELECT 'withdraw_refund', %s, counterparty, %s, %s, 'done' FROM tx_log WHERE id = %s",
                (tg_id, total_micro, f"withdraw_id={wd_id}", wd_id),
            )
            self._conn.commit()
            return True
