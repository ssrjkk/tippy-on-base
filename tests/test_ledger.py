"""Ledger invariants: conservation of funds, fees, refunds, deadlines."""

import csv
import io
import json
import os
import re
import sys
import time
from decimal import ROUND_CEILING, Decimal

import psycopg
import pytest
from conftest import close_bet

from bot import config
from bot.ledger import Ledger

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://tipbot:tipbot@localhost:5432/tipbot_test"
)

ALICE, BOB, CAROL = 1001, 1002, 1003


def fund(ledger, tg_id, micro):
    ledger.credit(tg_id, micro, "deposit")


def total_balance(ledger):
    return sum(int(r["balance"]) for r in ledger._conn.execute("SELECT balance FROM users"))



def total_tx(ledger, kinds=()):
    rows = ledger._conn.execute("SELECT amount FROM tx_log").fetchall()
    if kinds:
        rows = [r for r in rows if r["kind"] in kinds]
    return sum(int(r["amount"]) for r in rows)


def test_deposit_credit_is_visible(ledger):
    fund(ledger, ALICE, 10_000_000)
    assert ledger.balance(ALICE) == Decimal("10.000000")
    assert ledger.user_exists(ALICE)
    assert not ledger.user_exists(424242)


def test_tip_conservation(ledger):
    fund(ledger, ALICE, 50_000_000)
    fund(ledger, BOB, 10_000_000)
    before = total_balance(ledger)
    assert ledger.transfer(ALICE, BOB, 12_500_000)
    assert ledger.balance(ALICE) == Decimal("37.500000")
    assert ledger.balance(BOB) == Decimal("22.500000")
    assert total_balance(ledger) == before


def test_debit_returns_false_when_short(ledger):
    fund(ledger, ALICE, 1_000_000)
    assert not ledger.debit(ALICE, 2_000_000)
    assert ledger.balance(ALICE) == Decimal("1.000000")


def test_resolve_bet_conservation_with_fee(ledger):
    fund(ledger, ALICE, 700_000_000)
    fund(ledger, BOB, 500_000_000)
    fund(ledger, CAROL, 100_000_000)
    before = total_balance(ledger)  # 1300 USDC, captured before bets
    bid = ledger.create_bet(ALICE, "Кто выиграет?", ["А", "Б"], close_at=None)
    # The creator backs the LOSING side: resolve_bet refuses a creator who holds
    # the outcome they declare, so this is the only shape this market can settle.
    assert ledger.place_bet(bid, ALICE, 1, 100_000_000) == "ok"
    assert ledger.place_bet(bid, BOB, 0, 400_000_000) == "ok"
    assert ledger.place_bet(bid, CAROL, 0, 100_000_000) == "ok"
    close_bet(ledger, bid)

    ok, msg = ledger.resolve_bet(bid, 0, ALICE)
    assert ok
    assert ledger.market_view(bid)["status"] == "resolved"

    # Option A pool = 500 USDC (400+100), option B = 100 USDC, pot = 600 USDC.
    # Winners share the pot pro-rata; 2% fee on net profit goes to creator.
    # BOB: payout 478.4 + fee 1.6 to ALICE; CAROL: 119.6 (fee 0.4); ALICE keeps
    # her losing 100 out and earns 2. Total = 1300. Exactly conserved.
    assert ledger.balance(BOB) == Decimal("578.400000")
    assert ledger.balance(CAROL) == Decimal("119.600000")
    assert ledger.balance(ALICE) == Decimal("602.000000")
    assert total_balance(ledger) == before


def test_resolve_refuses_the_bait_and_steal(ledger):
    """Parimutuel winners share the WHOLE pot pro-rata, so a 0.01 stake on the
    declared winner is grossed up by the entire pot. Without the conflict guard
    the creator bets a cent on «А», lets a victim put 10 into «Б», declares «А»
    and walks with the victim's 10."""
    fund(ledger, ALICE, 20_000_000)
    fund(ledger, BOB, 20_000_000)
    before = total_balance(ledger)
    bid = ledger.create_bet(ALICE, "Кто победит?", ["А", "Б"])
    assert ledger.place_bet(bid, ALICE, 0, 10_000) == "ok"
    assert ledger.place_bet(bid, BOB, 1, 10_000_000) == "ok"
    close_bet(ledger, bid)

    ok, msg = ledger.resolve_bet(bid, 0, ALICE)
    assert not ok and "нельзя" in msg
    assert ledger.get_bet(bid)["status"] == "open"
    assert ledger.balance(BOB) == Decimal("10.000000")

    # Declaring the outcome the creator does NOT hold pays the victim the pot:
    # gross 10.01, 2% on the 0.01 profit = 0.0002, so BOB nets 10.0098 and the
    # creator's own cent is what the platform took as fee + their loss.
    assert ledger.resolve_bet(bid, 1, ALICE)[0]
    assert ledger.balance(BOB) == Decimal("20.009800")
    assert total_balance(ledger) == before


def test_resolve_waits_for_the_deadline(ledger):
    fund(ledger, ALICE, 20_000_000)
    fund(ledger, BOB, 20_000_000)
    now = int(time.time())
    bid = ledger.create_bet(ALICE, "С дедлайном?", ["А", "Б"], close_at=now + 3600)
    assert ledger.place_bet(bid, BOB, 0, 5_000_000) == "ok"
    ok, msg = ledger.resolve_bet(bid, 0, ALICE)
    assert not ok and "не закрыты" in msg
    assert ledger.get_bet(bid)["status"] == "open"

    # Clock forward past the deadline: the same call settles the market.
    ledger._conn.execute("UPDATE bets SET close_at = %s WHERE id = %s", (now - 1, bid))
    ledger._conn.commit()
    assert ledger.resolve_bet(bid, 0, ALICE)[0]


def test_cancel_bet_refunds(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    before = total_balance(ledger)
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    assert ledger.place_bet(bid, BOB, 0, 30_000_000) == "ok"
    ok, _ = ledger.cancel_bet(bid, ALICE)
    assert ok
    assert ledger.balance(ALICE) == Decimal("100.000000")
    assert ledger.balance(BOB) == Decimal("100.000000")
    assert total_balance(ledger) == before


def test_deadline_rejects_after_close(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    bid = ledger.create_bet(ALICE, "Дедлайн?", ["Да", "Нет"], close_at=0)
    assert ledger.place_bet(bid, BOB, 0, 1_000_000) == "deadline"
    assert ledger.balance(BOB) == Decimal("100.000000")


def test_place_bet_checks_balance(ledger):
    fund(ledger, ALICE, 5_000_000)
    bid = ledger.create_bet(ALICE, "Доступно?", ["Да", "Нет"])
    assert ledger.place_bet(bid, ALICE, 0, 10_000_000) == "balance"
    assert ledger.place_bet(bid, ALICE, 0, 5_000_000) == "ok"


def test_wrong_option_rejected(ledger):
    fund(ledger, ALICE, 100_000_000)
    bid = ledger.create_bet(ALICE, "Варианты?", ["1", "2"])
    assert ledger.place_bet(bid, ALICE, 2, 1_000_000) == "badopt"
    assert ledger.place_bet(bid, ALICE, -1, 1_000_000) == "badopt"


def test_non_creator_cannot_resolve_or_cancel(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    bid = ledger.create_bet(ALICE, "Чужой?", ["Да", "Нет"])
    ok, msg = ledger.resolve_bet(bid, 0, BOB)
    assert not ok and "только" in msg
    ok, msg = ledger.cancel_bet(bid, BOB)
    assert not ok and "только" in msg


# ---------- users / wallet links ----------


def test_find_by_username_case_insensitive(ledger):
    ledger.ensure_user(ALICE, "Alice_Tip")
    assert ledger.find_by_username("alice_tip") == ALICE
    assert ledger.find_by_username("ALICE_TIP") == ALICE
    assert ledger.find_by_username("nobody") is None


def test_the_suite_never_connects_to_the_developer_database():
    """`bot.ledger` builds a `Ledger()` at import time and `Ledger.__init__`
    runs `alembic upgrade head`, so the database that variable points at gets
    migrated — and on a stale table list, truncated — by whatever imported it.

    conftest pins DATABASE_URL to the test database before anything imports
    `bot.*`; this assertion is the regression guard for the pin. Without it a
    dropped line silently sends every CI and local test run at the developer's
    database, which has already happened once in this repository.
    """
    assert config.DATABASE_URL == TEST_DB_URL, (
        f"tests are bound to {config.DATABASE_URL!r}, not the test database"
    )


def test_username_lookup_is_backed_by_an_usable_index(ledger):
    """`idx_users_username` indexes the raw column, so `LOWER(username) = …`
    could not use it and resolved every "/tip @name" with a Seq Scan over
    `users`. Migration 014 adds the expression index the query needs."""
    indexdefs = {
        r["indexdef"].lower()
        for r in ledger._conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE tablename = 'users'"
        ).fetchall()
    }
    assert any("lower(username)" in d or "lower((username)::text)" in d for d in indexdefs), sorted(indexdefs)


def test_set_username(ledger):
    ledger.ensure_user(ALICE, "old")
    ledger.set_username(ALICE, "new")
    assert ledger.username_of(ALICE) == "new"
    assert ledger.username_of(424242) is None


def test_usernames_bulk_answers_exactly_like_username_of(ledger):
    """The leaderboard and both history renderers read names through this now, so
    every id asked for has to be a key — with None for a user whose row has no
    username and for one that has no row at all. A missing key would raise
    KeyError deep inside a handler instead of showing `id123`."""
    ledger.ensure_user(ALICE, "alice")
    ledger.ensure_user(BOB, None)  # a row, but no username
    no_row = 9321887
    names = ledger.usernames_bulk([ALICE, BOB, no_row])
    assert names == {ALICE: "alice", BOB: None, no_row: None}
    for tg_id in (ALICE, BOB, no_row):
        assert names[tg_id] == ledger.username_of(tg_id)
    assert ledger.usernames_bulk([]) == {}
    assert ledger.usernames_bulk([ALICE, ALICE, ALICE]) == {ALICE: "alice"}


def test_leaderboard_reads_names_once_whatever_the_limit(ledger):
    """leaderboard() used to run a username query per row, so the web dashboard
    paid 11 round-trips on the lock for a top-10. The rendered rows are identical
    either way — only a statement count can pin this down."""

    def statements(limit):
        seen = []
        real = ledger._conn.execute
        ledger._conn.execute = lambda q, *a, **kw: (seen.append(q), real(q, *a, **kw))[1]
        try:
            rows = ledger.leaderboard(limit)
        finally:
            del ledger._conn.execute
        return rows, len(seen)

    for tg in (ALICE, BOB, CAROL):
        fund(ledger, tg, 100_000_000)
    ledger.ensure_user(ALICE, "alice")
    ledger.ensure_user(BOB, None)  # tipped a lot, has no username
    ledger.ensure_user(CAROL, "carol")
    ledger.transfer(ALICE, CAROL, 3_000_000)
    ledger.transfer(BOB, CAROL, 2_000_000)
    ledger.transfer(CAROL, ALICE, 1_000_000)

    small, n_small = statements(2)
    big, n_big = statements(10)
    assert [len(small), len(big)] == [2, 3]
    assert n_big == n_small, f"top-10 cost {n_big - n_small} more statements than top-2"
    # Parity with the row-by-row answer. `username` stays the Telegram username
    # or None, `display` is what a page shows when nothing resolves, and `tg_id`
    # travels along because a caller that has to fall back to a Basename needs it.
    assert big == [
        {
            "tg_id": int(r["tg_id"]),
            "username": ledger.username_of(r["tg_id"]),
            "total_micro": int(r["total"]),
        }
        for r in ledger.top_tippers(10)
    ]
    assert big == [
        {"tg_id": ALICE, "username": "alice", "total_micro": 3_000_000},
        {"tg_id": BOB, "username": None, "total_micro": 2_000_000},
        {"tg_id": CAROL, "username": "carol", "total_micro": 1_000_000},
    ]


def test_recent_tip_targets_are_newest_first_and_numeric_only(ledger):
    """The tip screen's recipient chips come from this. A tip resolved through a
    Basename is filed with a text counterparty, and that string is not a tg_id —
    handing it to a button would tip nobody or the wrong somebody."""
    fund(ledger, ALICE, 100_000_000)
    for tg, name in ((BOB, "bob"), (CAROL, "carol")):
        ledger.ensure_user(tg, name)
    ledger.transfer(ALICE, BOB, 1_000_000)
    ledger.transfer(ALICE, CAROL, 2_000_000)
    ledger.transfer(ALICE, BOB, 1_000_000)  # BOB again: he is the most recent
    assert ledger.recent_tip_targets(ALICE) == [BOB, CAROL]

    ledger._conn.execute(
        "INSERT INTO tx_log (kind, tg_id, counterparty, amount) "
        "VALUES ('tip', %s, 'someone.base.eth', 3)", (ALICE,)
    )
    ledger._conn.commit()
    assert ledger.recent_tip_targets(ALICE) == [BOB, CAROL]
    assert ledger.recent_tip_targets(ALICE, limit=1) == [BOB]
    # A self-tip is nothing the ledger forbids, and the demo data has one; a
    # «tip yourself» chip is a suggestion nobody asked for.
    ledger.transfer(ALICE, ALICE, 500_000)
    assert ledger.recent_tip_targets(ALICE) == [BOB, CAROL]
    assert ledger.recent_tip_targets(4242) == []


def test_addresses_for_batches_and_prefers_the_linked_wallet(ledger):
    """`display_names_for()` needs one address per visible user. Read row by row
    it was two statements per user (linked wallet, then custodial) before the
    first ENS call; this is two statements for the whole page, with the externally
    linked wallet winning over the active custodial one, exactly as the single-id
    path did."""
    linked = "0x" + "a1" * 20
    custodial = "0x" + "b2" * 20
    for tg, name in ((ALICE, "alice"), (BOB, "bob"), (CAROL, "carol")):
        ledger.ensure_user(tg, name)
    ledger._conn.execute("INSERT INTO user_wallets (tg_id, address, key_enc, seed_enc, slot) "
                         "VALUES (%s, %s, '', '', 1)", (ALICE, custodial))
    ledger._conn.execute("INSERT INTO wallet_links (tg_id, address) VALUES (%s, %s)", (ALICE, linked))
    ledger._conn.execute("INSERT INTO user_wallets (tg_id, address, key_enc, seed_enc, slot) "
                         "VALUES (%s, %s, '', '', 1)", (BOB, custodial.replace("b2", "c3")))
    ledger._conn.commit()

    seen = []
    real = ledger._conn.execute
    ledger._conn.execute = lambda q, *a, **kw: (seen.append(q), real(q, *a, **kw))[1]
    try:
        got = ledger.addresses_for([ALICE, BOB, CAROL, ALICE])
    finally:
        del ledger._conn.execute

    assert len(seen) == 2, f"one query per source, not per user: {seen}"
    assert list(got) == [ALICE, BOB, CAROL], "every id asked for, in the order asked"
    assert got[ALICE] == linked, "an externally linked wallet outranks the in-bot one"
    assert got[BOB] == custodial.replace("b2", "c3")
    assert got[CAROL] is None, "no wallet is an answer, not a missing key"
    assert ledger.addresses_for([]) == {}


def test_global_stats_is_one_statement_and_one_snapshot(ledger):
    """The counters used to be nine statements over tx_log, each its own snapshot:
    the ledger RLock only serializes this process, so the bot or the agent could
    book money between two of them and the landing page would add up a moment that
    never existed. One statement is one snapshot, one round trip, one pass."""
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    ledger.transfer(ALICE, BOB, 5_000_000)  # tip + tip_in
    ledger.credit(ALICE, 7_000_000, "deposit")

    seen = []
    real = ledger._conn.execute
    ledger._conn.execute = lambda q, *a, **kw: (seen.append(q), real(q, *a, **kw))[1]
    try:
        s = ledger.global_stats()
    finally:
        del ledger._conn.execute

    assert len(seen) == 1, f"global_stats costs {len(seen)} statements on the lock"
    assert seen[0].count("FROM tx_log") == 1, "tx_log is read once, not once per kind"

    def sum_for(kind: str) -> int:
        return int(real(
            "SELECT COALESCE(SUM(amount), 0) AS s FROM tx_log WHERE kind = %s", (kind,)
        ).fetchone()["s"])

    assert s["tips_micro"] == sum_for("tip")
    assert s["deposits_micro"] == sum_for("deposit")
    assert s["fees_micro"] == sum_for("fee")
    from bot.ledger._views import VOLUME_KINDS

    assert s["volume_micro"] == sum(sum_for(k) for k in VOLUME_KINDS)
    assert s["users"] >= 2
    assert s["transactions"] == int(real(
        "SELECT COUNT(*) AS c FROM tx_log WHERE NOT (kind = ANY(%s))",
        (["tip_in", "rain_in"],),
    ).fetchone()["c"]), "mirrored credit rows are not separate movements"


def test_link_nonce_and_confirm(ledger):
    nonce = ledger.new_link_nonce(ALICE, "0x" + "a" * 40)
    assert nonce and len(nonce) == 16
    # Wrong nonce rejected.
    assert not ledger.confirm_link(ALICE, "0x" + "a" * 40, "ffffffffffffffff")
    # Address mismatch rejected (nonce correct, address wrong).
    assert not ledger.confirm_link(ALICE, "0x" + "b" * 40, nonce)
    # Success.
    assert ledger.confirm_link(ALICE, "0x" + "A" * 40, nonce)  # checksum-insensitive
    assert ledger.linked_address(ALICE).lower() == "0x" + "a" * 40
    assert ledger.tg_id_of_address("0x" + "A" * 40) == ALICE  # case-insensitive
    assert ledger.tg_id_of_address("0x" + "c" * 40) is None


def test_confirm_link_unknown_nonce_rejected(ledger):
    assert not ledger.confirm_link(ALICE, "0x" + "a" * 40, "nope")


def test_confirm_link_ttl_expired(ledger, monkeypatch):
    nonce = ledger.new_link_nonce(ALICE, "0x" + "a" * 40)
    assert ledger.get_link_nonce(ALICE) is not None
    # Pin the nonce's age explicitly (the DB server clock may differ from
    # this machine's clock by a second or two).
    ledger._conn.execute(
        "UPDATE link_nonces SET created_at = %s WHERE tg_id = %s",
        (int(time.time()) - 3600, ALICE),
    )
    ledger._conn.commit()
    monkeypatch.setattr(config, "LINK_NONCE_TTL_SECONDS", 60)
    assert not ledger.confirm_link(ALICE, "0x" + "a" * 40, nonce)
    assert ledger.linked_address(ALICE) is None
    assert ledger.get_link_nonce(ALICE) is None  # expired nonce removed


# ---------- withdrawals / liabilities ----------


def test_reserve_withdraw_atomic(ledger):
    fund(ledger, ALICE, 10_000_000)
    wd_id, reason = ledger.reserve_withdraw(ALICE, "0x" + "b" * 40, 5_000_000, 50_000)
    assert wd_id is not None and reason == ""
    assert ledger.balance(ALICE) == Decimal("4.950000")  # amount + fee debited
    # Rows start queued (pending batch broadcast), not in the pending sweep.
    assert ledger.pending_withdraws() == []
    rows = ledger.withdraw_queue()
    assert len(rows) == 1
    assert rows[0]["id"] == wd_id
    assert rows[0]["status"] == "queued"
    assert rows[0]["amount"] == 5_000_000
    # Short balance -> nothing reserved, balance untouched.
    assert ledger.reserve_withdraw(ALICE, "0x" + "c" * 40, 100_000_000, 1) == (None, "balance")
    assert ledger.balance(ALICE) == Decimal("4.950000")


def test_record_withdraw_fee_logs(ledger):
    fund(ledger, ALICE, 10_000_000)
    wd_id, _ = ledger.reserve_withdraw(ALICE, "0x" + "b" * 40, 5_000_000, 50_000)
    assert ledger.claim_withdraw_batch([wd_id]) == [wd_id]
    ledger.set_withdraw_pending_hash(wd_id, "0x" + "f" * 64)
    ledger.mark_withdraw_done(wd_id, "0x" + "f" * 64)
    rows = ledger.history(ALICE, 10)
    kinds = [r["kind"] for r in rows]
    assert kinds == ["fee", "withdraw", "deposit"]


def test_place_bet_caps_at_max_bet(ledger):
    fund(ledger, ALICE, 1_000_000_000)
    bid = ledger.create_bet(ALICE, "Кап?", ["А", "Б"])
    # The ledger-level cap must hold for BOTH entry paths (text command AND
    # forged callback_data that never asks the config again).
    over = int(Decimal(config.MAX_BET_USDC) * 10**6) + 1
    assert ledger.place_bet(bid, ALICE, 0, over) == "cap"
    assert ledger.balance(ALICE) == Decimal("1000.000000")  # nothing debited
    ok = int(Decimal(config.MAX_BET_USDC) * 10**6)
    assert ledger.place_bet(bid, ALICE, 0, ok) == "ok"


def test_reserve_withdraw_blocked_destinations(ledger, monkeypatch):
    fund(ledger, ALICE, 10_000_000)
    from bot.base import hot_wallet
    monkeypatch.setattr(config, "VAULT_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setattr(config, "X402_RECEIVE_ADDRESS", "0x" + "c" * 40)
    for dest in (
        "0x" + "0" * 40,                    # burn / zero address
        config.USDC_ADDRESS.lower(),        # USDC token itself
        str(hot_wallet()).lower(),          # self-send to the hot wallet
        "0x" + "a" * 40,                    # vault contract
        "0x" + "c" * 40,                    # x402 receive pool
    ):
        assert ledger.reserve_withdraw(ALICE, dest, 1_000_000, 0) == (None, "blocked")
        assert ledger.balance(ALICE) == Decimal("10.000000")
    # Refusal is flagged for AML review, then a legit withdrawal still works.
    flag = ledger._conn.execute(
        "SELECT COUNT(*) AS c FROM suspicious_activity WHERE tg_id = %s AND kind = 'withdraw_blocked'",
        (ALICE,),
    ).fetchone()
    assert int(flag["c"]) == 5
    # The flag names WHY, so an operator reading the audit trail sees the same
    # reason the user was shown rather than a generic "blocked".
    reasons = [
        json.loads(r["details"])["reason"]
        for r in ledger._conn.execute(
            "SELECT details FROM suspicious_activity "
            "WHERE tg_id = %s AND kind = 'withdraw_blocked' ORDER BY id", (ALICE,)
        ).fetchall()
    ]
    assert reasons == ["zero", "usdc", "hot_wallet", "vault", "x402"]
    assert ledger.reserve_withdraw(ALICE, "0x" + "b" * 40, 1_000_000, 0)[1] == ""


def test_reserve_withdraw_daily_limit_atomic(ledger):
    fund(ledger, ALICE, 100_000_000)
    for _ in range(config.MAX_WITHDRAWS_PER_DAY):
        assert ledger.reserve_withdraw(ALICE, "0x" + "b" * 40, 1_000_000, 0)[0] is not None
    # The check lives INSIDE the reserved lock, so the reserve call itself is
    # the gate (a second concurrent /withdraw cannot double-cross it).
    assert ledger.reserve_withdraw(ALICE, "0x" + "b" * 40, 1_000_000, 0) == (None, "cap")
    assert ledger.balance(ALICE) == Decimal("95.000000")


def test_mark_withdraw_done_preserves_existing_hash(ledger):
    fund(ledger, ALICE, 10_000_000)
    wd_id, _ = ledger.reserve_withdraw(ALICE, "0x" + "b" * 40, 5_000_000, 50_000)
    assert ledger.claim_withdraw_batch([wd_id]) == [wd_id]
    ledger.set_withdraw_pending_hash(wd_id, "0x" + "f" * 64)
    ledger.mark_withdraw_done(wd_id, "0x" + "f" * 64)
    # An empty placeholder must never wipe the real on-chain hash.
    ledger.mark_withdraw_done(wd_id, "")
    row = ledger._conn.execute(
        "SELECT tx_hash FROM tx_log WHERE id = %s", (wd_id,),
    ).fetchone()
    assert row["tx_hash"] == "0x" + "f" * 64


# ---------- staged (two-step) withdrawals ----------


def test_stage_withdraw_moves_nothing(ledger):
    fund(ledger, ALICE, 10_000_000)
    token = ledger.stage_withdraw(ALICE, "0x" + "b" * 40, 5_000_000, 50_000)
    # Staging is a promise, not a payment.
    assert ledger.balance(ALICE) == Decimal("10.000000")
    assert ledger.withdraw_queue() == []
    staged = ledger.take_withdraw(ALICE, token)
    assert staged["to_address"] == "0x" + "b" * 40
    assert int(staged["amount_micro"]) == 5_000_000
    assert int(staged["fee_micro"]) == 50_000  # fee frozen at staging time
    assert ledger.balance(ALICE) == Decimal("10.000000")


def test_take_withdraw_is_single_use(ledger):
    """The DELETE ... RETURNING is the only gate: a replayed callback must lose."""
    token = ledger.stage_withdraw(ALICE, "0x" + "b" * 40, 1_000_000, 0)
    assert ledger.take_withdraw(ALICE, token) is not None
    assert ledger.take_withdraw(ALICE, token) is None


def test_stage_withdraw_replaces_previous(ledger):
    first = ledger.stage_withdraw(ALICE, "0x" + "b" * 40, 1_000_000, 0)
    second = ledger.stage_withdraw(ALICE, "0x" + "c" * 40, 2_000_000, 0)
    assert ledger.take_withdraw(ALICE, first) is None  # superseded, not confirmable
    row = ledger.take_withdraw(ALICE, second)
    assert row["to_address"] == "0x" + "c" * 40
    assert int(row["amount_micro"]) == 2_000_000
    assert ledger.take_withdraw(ALICE, first) is None


def test_failed_stage_preserves_previous_confirmation(ledger, monkeypatch):
    """A failed replacement must roll back both the deletion and the staging lock."""
    first = ledger.stage_withdraw(ALICE, RACE_ADDR, 1_000_000, 0)
    other = ledger.stage_withdraw(BOB, RACE_ADDR, 5_000_000, 0)
    with monkeypatch.context() as collision:
        collision.setattr("bot.ledger._withdraw.secrets.token_hex", lambda _: other)
        with pytest.raises(psycopg.errors.UniqueViolation):
            ledger.stage_withdraw(ALICE, RACE_ADDR, 2_000_000, 0)
    assert ledger.take_withdraw(ALICE, first)["amount_micro"] == 1_000_000
    assert ledger.take_withdraw(BOB, other)["amount_micro"] == 5_000_000


def test_take_withdraw_rejects_other_users_token(ledger):
    token = ledger.stage_withdraw(ALICE, "0x" + "b" * 40, 1_000_000, 0)
    # Bob guessing Alice's token must neither read nor consume her stage.
    assert ledger.take_withdraw(BOB, token) is None
    assert ledger.take_withdraw(ALICE, token) is not None


def test_take_withdraw_expires(ledger, monkeypatch):
    token = ledger.stage_withdraw(ALICE, "0x" + "b" * 40, 1_000_000, 0)
    ledger._conn.execute(
        "UPDATE withdraw_confirmations SET created_at = %s WHERE token = %s",
        (int(time.time()) - 3600, token),
    )
    ledger._conn.commit()
    monkeypatch.setattr(config, "WITHDRAW_CONFIRM_TTL_SECONDS", 60)
    assert ledger.take_withdraw(ALICE, token) is None
    assert ledger.take_withdraw(ALICE, token) is None  # expired row stays gone


def test_subsidy_release_restores_daily_cap(ledger):
    cap = int(Decimal(config.MARKET_SUBSIDY_DAILY_MAX_USDC) * 10**6)
    assert ledger.try_book_subsidy(100_000, cap) is True
    # Pushing past the cap is refused...
    assert ledger.try_book_subsidy(cap - 100_000 + 1, cap) is False
    # ...a reverted on-chain createMarket gives the daily budget back.
    ledger.release_subsidy(100_000)
    assert ledger.try_book_subsidy(cap - 100_000, cap) is True


def test_liabilities_and_pending_deposits(ledger):
    assert ledger.total_liabilities() == 0
    assert ledger.pending_deposit_total() == 0
    fund(ledger, ALICE, 12_000_000)
    fund(ledger, BOB, 3_000_000)
    ledger.record_pending("0x" + "5" * 64, "0xowner", 7_000_000, block=100, cutoff=490)
    assert ledger.total_liabilities() == 22_000_000
    assert ledger.pending_deposit_total() == 7_000_000
    # Once claimed, it moves from pending into a user balance.
    nonce = ledger.new_link_nonce(ALICE, "0xowner")
    assert ledger.confirm_link(ALICE, "0xowner", nonce)
    ledger.claim(ALICE, "0x" + "5" * 64)
    assert ledger.pending_deposit_total() == 0
    assert ledger.total_liabilities() == 22_000_000


# ---------- deposits / claim ----------


def test_record_pending_and_claim_flow(ledger):
    ledger.record_pending("0x" + "1" * 64, "0xsender", 5_000_000, block=100, cutoff=490)
    # Unknown tx.
    assert ledger.claim(ALICE, "0x" + "0" * 64) == (False, 0, "", "not_found")
    # Not linked yet -> cannot claim a deposit from an unowned wallet.
    assert ledger.claim(ALICE, "0x" + "1" * 64) == (False, 0, "0xsender", "not_owner")
    # Link the sender wallet, then claim succeeds.
    nonce = ledger.new_link_nonce(ALICE, "0xsender")
    assert ledger.confirm_link(ALICE, "0xsender", nonce)
    assert ledger.claim(ALICE, "0x" + "1" * 64) == (True, 5_000_000, "0xsender", "")
    assert ledger.balance(ALICE) == Decimal("5.000000")
    # Duplicate claim blocked.
    assert ledger.claim(ALICE, "0x" + "1" * 64) == (False, 0, "0xsender", "claimed")


def test_claim_theft_attempt_rejected(ledger):
    """The tx hash is public on-chain, so only the wallet owner may claim."""
    ledger.record_pending("0x" + "9" * 64, "0xvictim", 10_000_000, block=100, cutoff=490)
    # BOB knows the tx hash but owns neither wallet.
    assert ledger.claim(BOB, "0x" + "9" * 64) == (False, 0, "0xvictim", "not_owner")
    assert ledger.balance(BOB) == Decimal("0")
    # ALICE linked a *different* wallet -> still cannot claim.
    nonce = ledger.new_link_nonce(ALICE, "0xalice")
    assert ledger.confirm_link(ALICE, "0xalice", nonce)
    assert ledger.claim(ALICE, "0x" + "9" * 64) == (False, 0, "0xvictim", "not_owner")
    # The victim (after linking) gets their deposit.
    nonce = ledger.new_link_nonce(BOB, "0xvictim")
    assert ledger.confirm_link(BOB, "0xvictim", nonce)
    assert ledger.claim(BOB, "0x" + "9" * 64) == (True, 10_000_000, "0xvictim", "")


def test_claim_for_sender_autoclaims_all(ledger):
    ledger.record_pending("0x" + "2" * 64, "0xowner", 1_000_000, block=100, cutoff=490)
    ledger.record_pending("0x" + "3" * 64, "0xowner", 2_000_000, block=100, cutoff=490)
    ledger.record_pending("0x" + "4" * 64, "0xowner", 3_000_000, block=100, cutoff=490)
    # ALICE links 0xowner and manually claims one of the deposits.
    nonce = ledger.new_link_nonce(ALICE, "0xowner")
    assert ledger.confirm_link(ALICE, "0xowner", nonce)
    assert ledger.claim(ALICE, "0x" + "2" * 64) == (True, 1_000_000, "0xowner", "")

    assert ledger.claim_for_sender(BOB, "0xOWNER") == []  # stale routing decision
    claimed = ledger.claim_for_sender(ALICE, "0xOWNER")  # case-insensitive match
    assert len(claimed) == 2
    assert ledger.balance(BOB) == 0
    assert ledger.balance(ALICE) == Decimal("6.000000")
    assert ledger.claim_for_sender(ALICE, "0xowner") == []


def _audit_rows(ledger, action):
    return ledger._conn.execute(
        "SELECT user_id, resource, metadata FROM audit_logs WHERE action = %s ORDER BY id",
        (action,),
    ).fetchall()


def test_withdraw_writes_audit_entry(ledger):
    fund(ledger, ALICE, 10_000_000)
    dest = "0x" + "b" * 40
    wd_id, reason = ledger.reserve_withdraw(ALICE, dest, 5_000_000, 50_000)
    assert reason == "" and wd_id is not None
    rows = _audit_rows(ledger, "withdraw")
    assert len(rows) == 1
    assert rows[0]["user_id"] == ALICE
    assert rows[0]["metadata"] == {"amount_micro": 5_000_000, "fee_micro": 50_000, "to_address": dest}


def test_refused_withdraw_writes_no_audit_entry(ledger):
    assert ledger.reserve_withdraw(ALICE, "0x" + "c" * 40, 100_000_000, 1) == (None, "balance")
    assert _audit_rows(ledger, "withdraw") == []


def test_claim_for_sender_audits_only_claimed_rows(ledger):
    for h, amt in (("6", 1_000_000), ("7", 2_000_000), ("8", 3_000_000)):
        ledger.record_pending("0x" + h * 64, "0xowner", amt, block=100, cutoff=490)
    nonce = ledger.new_link_nonce(ALICE, "0xowner")
    assert ledger.confirm_link(ALICE, "0xowner", nonce)
    assert ledger.claim(ALICE, "0x" + "6" * 64)[0] is True

    assert ledger.claim_for_sender(BOB, "0xowner") == []
    assert len(_audit_rows(ledger, "deposit")) == 1
    claimed = ledger.claim_for_sender(ALICE, "0xowner")
    batch = _audit_rows(ledger, "deposit")[1:]
    assert all(r["user_id"] == ALICE for r in batch)
    assert sorted(r["metadata"]["tx_hash"] for r in batch) == sorted(c["tx_hash"] for c in claimed)
    assert len(batch) == 2


def test_audit_failure_does_not_break_withdraw(ledger, monkeypatch, caplog):
    fund(ledger, ALICE, 10_000_000)

    def boom(*a, **kw):
        raise RuntimeError("audit table gone")

    monkeypatch.setattr(ledger, "log_audit_entry", boom)
    with caplog.at_level("WARNING", logger="tipbot.ledger"):
        wd_id, reason = ledger.reserve_withdraw(ALICE, "0x" + "b" * 40, 5_000_000, 0)
    assert reason == "" and wd_id is not None
    assert ledger.balance(ALICE) == Decimal("5.000000")
    assert "audit write failed for withdraw" in caplog.text


def test_claim_for_sender_respects_maturity_block(ledger):
    """Deposits may only be credited once the confirming block has been reached.
    A too-recent deposit stays pending (visible to x402, never credited to the
    user) until a later sweep with a higher cutoff claims it."""
    ledger.record_pending("0x" + "6" * 64, "0xowner", 11_000_000, block=490, cutoff=490)
    ledger.record_pending("0x" + "7" * 64, "0xowner", 22_000_000, block=500, cutoff=490)
    legacy = "0x" + "8" * 64
    ledger._conn.execute(
        "INSERT INTO pending_deposits (tx_hash, sender, amount_micro) VALUES (%s, %s, %s)",
        (legacy, "0xowner", 33_000_000),
    )
    ledger._conn.commit()
    nonce = ledger.new_link_nonce(ALICE, "0xowner")
    assert ledger.confirm_link(ALICE, "0xowner", nonce)
    claimed = ledger.claim_for_sender(ALICE, "0xOWNER", maturity_block=490)
    assert {c["tx_hash"] for c in claimed} == {"0x" + "6" * 64}
    assert ledger.balance(ALICE) == Decimal("11.000000")
    assert ledger.claim(ALICE, legacy)[3] == "not_mature"
    # Advancing the head alone cannot prove a transfer survived a reorg.
    assert ledger.claim_for_sender(ALICE, "0xowner", maturity_block=500) == []
    assert ledger.claim(ALICE, "0x" + "7" * 64, maturity_block=500)[3] == "not_mature"
    ledger.record_pending("0x" + "7" * 64, "0xowner", 22_000_000, block=500, cutoff=500)
    assert ledger.claim_for_sender(ALICE, "0xowner", maturity_block=499) == []
    later = ledger.claim_for_sender(ALICE, "0xowner", maturity_block=500)
    assert {c["tx_hash"] for c in later} == {"0x" + "7" * 64}
    assert ledger.balance(ALICE) == Decimal("33.000000")


def test_history_records_kinds(ledger):
    fund(ledger, ALICE, 10_000_000)
    ledger.transfer(ALICE, BOB, 1_000_000)
    rows = ledger.history(ALICE)
    kinds = [r["kind"] for r in rows]
    assert kinds == ["tip", "deposit"]
    assert rows[0]["amount"] == 1_000_000


# ---------- /history export: CSV ----------


def _records(csv_text):
    """Parse the export the way a spreadsheet would: quote-aware, one record per
    row however many newlines a field contains."""
    return list(csv.reader(io.StringIO(csv_text)))


def test_public_transaction_counter_counts_movements_not_journal_lines(ledger):
    """The landing page labels this number "Транзакций". A tip is one movement
    written as two rows (the sender's debit and the receiver's copy), and a rain
    of N shares as 1+N, so counting journal lines would inflate what the visitor
    reads as activity."""
    fund(ledger, ALICE, 10_000_000)          # 1 row, 1 movement
    ledger.ensure_user(BOB, "bob")
    ledger.transfer(ALICE, BOB, 2_000_000)   # tip + tip_in: 2 rows, 1 movement
    assert ledger.global_stats()["transactions"] == 2

    ledger.record_message(-1000, BOB, BOB)
    ledger.record_message(-1000, CAROL, CAROL)
    ledger.ensure_user(CAROL, "carol")
    ok, _, chosen = ledger.rain(-1000, ALICE, 2_000_000, 2)  # tip + 2 rain_in
    assert ok and len(chosen) == 2
    rows = ledger._conn.execute("SELECT COUNT(*) AS c FROM tx_log").fetchone()["c"]
    assert rows == 6
    assert ledger.global_stats()["transactions"] == 3


def test_history_csv_header_only_when_no_rows(ledger):
    # stats.py detects an empty export with len(csv.split('\n')) <= 1, so the
    # header must be a single line with no trailing record terminator.
    text = ledger.history_csv(ALICE)
    assert text.split("\n") == ["id,kind,counterparty,amount,tx_hash,note,status,created_at"]
    assert len(text.split("\n")) == 1


def test_history_csv_rows_newest_first(ledger):
    fund(ledger, ALICE, 10_000_000)
    ledger.credit(ALICE, 3_000_000, "withdraw", tx_hash="0xabc", note="cash out")
    rows = _records(ledger.history_csv(ALICE))
    assert rows[0][0] == "id"
    assert [r[1] for r in rows[1:]] == ["withdraw", "deposit"]
    assert rows[1][3] == "3000000"
    assert rows[1][4] == "0xabc"
    assert rows[1][5] == "cash out"


def test_history_csv_neutralises_formula_fields(ledger):
    """A note is user-authored (a bet's note is the option label its creator
    typed), and Excel/Sheets evaluate a cell starting with = + - @ — so the
    apostrophe is what stops '=HYPERLINK(...)' running in the reader's sheet."""
    fund(ledger, ALICE, 10_000_000)
    for first in ("=", "+", "-", "@", "\t", "\r"):
        ledger.credit(ALICE, 1_000_000, "tip", note=f"{first}HYPERLINK(\"http://evil\")")
    rows = _records(ledger.history_csv(ALICE))
    notes = [r[5] for r in rows[1:] if r[5]]
    assert len(notes) == 6
    for note in notes:
        assert note.startswith("'"), note
        assert note[1:2] in ("=", "+", "-", "@", "\t", "\r")


def test_history_csv_leaves_safe_and_numeric_fields_alone(ledger):
    # A leading apostrophe on id/amount/created_at would make the numbers
    # unparseable, and a harmless label must not be mangled.
    fund(ledger, ALICE, 10_000_000)
    ledger.credit(ALICE, 2_000_000, "tip", counterparty="1002", note="1+1 apples")
    rows = _records(ledger.history_csv(ALICE))
    row = rows[1]
    assert row[0].isdigit()
    assert row[2] == "1002"
    assert row[3] == "2000000"
    assert row[5] == "1+1 apples"
    assert row[6] == ""  # a plain tip has no withdraw state to carry
    assert row[7].isdigit()


def test_history_csv_keeps_columns_through_hostile_note(ledger):
    """Quotes, commas and newlines in a note must not shift later columns."""
    fund(ledger, ALICE, 10_000_000)
    nasty = 'He said "hi",\nbye\tand, more'
    ledger.credit(ALICE, 4_000_000, "x402", tx_hash="0xdead", note=nasty)
    rows = _records(ledger.history_csv(ALICE))
    assert len(rows) == 3  # header + two records, even though a note spans lines
    hostile, deposit = rows[1], rows[2]  # newest first
    assert len(hostile) == 8 and len(deposit) == 8
    assert hostile[5] == nasty
    assert hostile[4] == "0xdead"
    assert hostile[3] == "4000000"


def test_history_filters_by_kind_and_limit(ledger):
    fund(ledger, ALICE, 10_000_000)
    ledger.transfer(ALICE, BOB, 1_000_000)
    ledger.credit(ALICE, 2_000_000, "fee")
    ledger.credit(ALICE, 2_000_000, "fee")

    all_rows = ledger.history_filtered(ALICE)
    assert [r["kind"] for r in all_rows] == ["fee", "fee", "tip", "deposit"]
    assert {r["kind"] for r in ledger.history_filtered(ALICE, kind="fee")} == {"fee"}
    assert ledger.history_filtered(ALICE, kind="withdraw") == []
    assert len(ledger.history_filtered(ALICE, limit=2)) == 2
    # The unfiltered path matches history() exactly.
    assert [r["id"] for r in ledger.history_filtered(ALICE)] == [r["id"] for r in ledger.history(ALICE)]


def test_history_filter_is_scoped_to_the_user(ledger):
    fund(ledger, ALICE, 10_000_000)
    fund(ledger, BOB, 5_000_000)
    assert [r["kind"] for r in ledger.history_filtered(BOB)] == ["deposit"]
    assert ledger.history_filtered(BOB, kind="deposit")[0]["amount"] == 5_000_000


def test_top_tippers_with_and_without_window(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    ledger.transfer(ALICE, BOB, 20_000_000)
    ledger.transfer(BOB, ALICE, 5_000_000)
    tippers = {r["tg_id"]: r["total"] for r in ledger.top_tippers()}
    assert tippers == {ALICE: 20_000_000, BOB: 5_000_000}
    # since_days window also works (both recent).
    assert len(ledger.top_tippers(10, since_days=7)) == 2


# ---------- bet edge cases ----------


def test_place_bet_on_missing_bet_returns_closed(ledger):
    assert ledger.place_bet(9999, ALICE, 0, 1_000_000) == "closed"


def test_place_bet_insufficient_returns_balance(ledger):
    fund(ledger, ALICE, 1_000_000)
    bid = ledger.create_bet(ALICE, "Доступно?", ["Да", "Нет"])
    assert ledger.place_bet(bid, ALICE, 0, 5_000_000) == "balance"
    assert ledger.balance(ALICE) == Decimal("1.000000")


def test_resolve_rejects_empty_and_abandoned(ledger):
    fund(ledger, ALICE, 100_000_000)
    empty = ledger.create_bet(ALICE, "Пустой?", ["А", "Б"])
    close_bet(ledger, empty)
    ok, msg = ledger.resolve_bet(empty, 0, ALICE)
    assert not ok and "нет денег" in msg

    bid = ledger.create_bet(ALICE, "Пустой?", ["А", "Б"])
    ledger.place_bet(bid, ALICE, 0, 1_000_000)
    close_bet(ledger, bid)
    ok, msg = ledger.resolve_bet(bid, 1, ALICE)  # no one bet on option 2
    assert not ok and "Никто не поставил" in msg


def test_resolve_rejects_wrong_option_and_closed(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    bid = ledger.create_bet(ALICE, "Вопрос", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    ok, msg = ledger.resolve_bet(bid, 5, ALICE)
    assert not ok and "номер" in msg
    close_bet(ledger, bid)
    ok, _ = ledger.resolve_bet(bid, 0, ALICE)
    assert ok
    ok, msg = ledger.resolve_bet(bid, 0, ALICE)  # already resolved
    assert not ok and "уже закрыта" in msg


def test_cancel_rejects_when_not_open(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    bid = ledger.create_bet(ALICE, "Вопрос", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    ok, msg = ledger.cancel_bet(bid, ALICE)
    assert not ok and "уже закрыта" in msg
    assert ledger.market_view(bid)["status"] == "resolved"


def test_market_view_unknown_is_none(ledger):
    assert ledger.market_view(9999) is None
    assert ledger.get_bet(9999) is None


def test_expired_market_refund_by_anyone(ledger, monkeypatch):
    import time

    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    # Deadline long in the past + grace passed.
    past = int(time.time()) - (config.MARKET_GRACE_HOURS + 1) * 3600
    bid = ledger.create_bet(ALICE, "Старый", ["А", "Б"], close_at=past)
    ledger.place_bet(bid, BOB, 0, 30_000_000)
    before = total_balance(ledger)
    assert ledger.market_view(bid)["expired"] is True

    ok, msg = ledger.cancel_bet(bid, BOB)  # not the creator!
    assert ok and "истёк" in msg
    assert ledger.balance(BOB) == Decimal("100.000000")
    assert total_balance(ledger) == before
    assert ledger.market_view(bid)["status"] == "cancelled"


def test_grace_not_passed_yet_blocks_non_creator(ledger):
    import time

    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    now = int(time.time())
    bid = ledger.create_bet(ALICE, "Свежий", ["А", "Б"], close_at=now)
    ledger.place_bet(bid, BOB, 0, 10_000_000)
    ok, msg = ledger.cancel_bet(bid, BOB)
    assert not ok and "только" in msg
    assert ledger.market_view(bid)["expired"] is False


# ---------- reaction tips ----------


def test_reaction_tip_happy_path(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 10_000_000)
    ledger.record_message(chat_id=-100, message_id=1, tg_id=ALICE)
    ok, reason, author = ledger.tip_by_reaction(-100, 1, BOB, 1_000_000)
    assert (ok, reason, author) == (True, "ok", ALICE)
    assert ledger.balance(ALICE) == Decimal("101.000000")
    assert ledger.balance(BOB) == Decimal("9.000000")


def test_reaction_tip_requires_balance(ledger):
    ledger.record_message(-100, 1, ALICE)
    ok, reason, _ = ledger.tip_by_reaction(-100, 1, BOB, 1_000_000)
    assert (ok, reason) == (False, "balance")


def test_reaction_tip_dedup(ledger):
    fund(ledger, BOB, 10_000_000)
    ledger.record_message(-100, 1, ALICE)
    assert ledger.tip_by_reaction(-100, 1, BOB, 1_000_000)[0] is True
    ok, reason, _ = ledger.tip_by_reaction(-100, 1, BOB, 5_000_000)
    assert (ok, reason) == (False, "duplicate")
    assert ledger.balance(BOB) == Decimal("9.000000")


def test_reaction_tip_self_and_missing_author(ledger):
    fund(ledger, ALICE, 10_000_000)
    ok, reason, _ = ledger.tip_by_reaction(-100, 1, ALICE, 1_000_000)
    assert (ok, reason) == (False, "author_missing")  # message not indexed

    ledger.record_message(-100, 1, ALICE)
    ok, reason, _ = ledger.tip_by_reaction(-100, 1, ALICE, 1_000_000)
    assert (ok, reason) == (False, "self")


def test_prune_message_index_removes_only_stale_rows(ledger):
    ledger.record_message(-100, 1, ALICE)
    ledger.record_message(-100, 2, BOB)
    ledger._conn.execute(
        "UPDATE message_authors SET created_at = %s WHERE message_id = 1",
        (int(time.time()) - 200 * 86400,),
    )
    ledger._conn.commit()
    assert ledger.prune_message_index(90 * 86400) == 1
    assert ledger.message_author(-100, 1) is None  # stale row pruned
    assert ledger.message_author(-100, 2) == BOB  # fresh row kept


def test_user_positions(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    bid = ledger.create_bet(ALICE, "Сыграем?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 20_000_000)
    ledger.place_bet(bid, ALICE, 1, 10_000_000)
    pos = ledger.user_positions(BOB)
    assert len(pos) == 1
    assert pos[0]["bet_id"] == bid
    assert pos[0]["stake_micro"] == 20_000_000
    assert pos[0]["potential_micro"] == 20_000_000 * 30_000_000 // 20_000_000
    # Resolved market drops out of open positions.
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    assert ledger.user_positions(BOB) == []


def test_a_market_without_a_stated_deadline_still_expires(ledger):
    """A NULL `close_at` used to mean "no deadline", and that is how money got
    parked: both the deadline watcher and the grace warning filtered on
    `close_at IS NOT NULL`, so an open-ended market was never pinged, never
    expired and never became refundable by anyone but its creator. Now the
    ledger fills MARKET_DEFAULT_SECONDS and the column cannot go back to NULL."""
    fund(ledger, ALICE, 200_000_000)
    fund(ledger, BOB, 100_000_000)

    bid = ledger.create_bet(ALICE, "Без дедлайна", ["А", "Б"])
    bet = ledger.get_bet(bid)
    assert bet["close_at"] is not None
    assert abs(int(bet["close_at"]) - int(time.time()) - config.MARKET_DEFAULT_SECONDS) <= 5

    # Trading still has to run its course: the creator may not settle at will.
    ledger.place_bet(bid, BOB, 0, 10_000_000)
    ok, msg = ledger.resolve_bet(bid, 0, ALICE)
    assert not ok and "ещё не закрыты" in msg

    mid = ledger.create_market(ALICE, "Рынок без дедлайна", ["А", "Б"], 50_000_000)
    assert isinstance(mid, int)
    m = ledger.get_market(mid)
    assert abs(int(m["close_at"]) - int(time.time()) - config.MARKET_DEFAULT_SECONDS) <= 5

    # Migration 015 made the column NOT NULL on both tables.
    import psycopg

    for table, row in (("bets", bid), ("markets", mid)):
        with pytest.raises(psycopg.errors.NotNullViolation):
            try:
                ledger._conn.execute(f"UPDATE {table} SET close_at = NULL WHERE id = %s", (row,))
            finally:
                ledger._conn.rollback()


def test_the_position_preview_credits_exactly_what_it_promises(ledger):
    """/mybets and the web cabinet used to compute the win fee themselves with
    `int(profit * WIN_FEE_PCT)`, which truncates, while resolve_bet ceilings it —
    so the screen promised a net one micro higher than the money that arrived.
    `user_positions` now returns `net_micro`, and this test resolves the same bet
    the preview is read from: promise == credit, and the truncated formula is
    provably not equal to either."""
    fund(ledger, ALICE, 10_000_000)
    fund(ledger, BOB, 10_000_000)
    bid = ledger.create_bet(ALICE, "Игра?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    ledger.place_bet(bid, ALICE, 1, 1_000_201)

    pos = next(p for p in ledger.user_positions(BOB) if p["bet_id"] == bid)
    profit = pos["potential_micro"] - pos["stake_micro"]
    assert profit == 1_000_201  # 2% of it is not a whole micro: the case that split
    fee = int((Decimal(profit) * config.WIN_FEE_PCT).to_integral_value(rounding=ROUND_CEILING))
    assert pos["net_micro"] == pos["potential_micro"] - fee
    assert int(profit * config.WIN_FEE_PCT) == fee - 1

    before = ledger.balance(BOB)  # the stake is already debited: 9 USDC
    close_bet(ledger, bid)
    ok, msg = ledger.resolve_bet(bid, 0, ALICE)
    assert ok, msg
    assert (ledger.balance(BOB) - before) * 1_000_000 == pos["net_micro"]


# ---------- batched reads: /api/markets and /mybets ----------


def test_bulk_market_views_matches_market_view_exactly(ledger):
    """The batch path replaced a market_view-per-row loop, so it owes the API
    the same dict — a key it forgets (expired) or a probability it rounds
    differently silently changes what the dashboard shows."""
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    ledger.ensure_user(ALICE, "alice")
    bids = [ledger.create_bet(ALICE, f"Вопрос {i}?", ["А", "Б", "В"]) for i in range(3)]
    for i, bid in enumerate(bids):
        ledger.place_bet(bid, BOB, i, (i + 1) * 5_000_000)
        ledger.place_bet(bid, ALICE, (i + 1) % 3, (3 - i) * 2_000_000)
    bulk = {v["id"]: v for v in ledger.bulk_market_views(bids)}
    assert set(bulk) == set(bids)
    for bid in bids:
        assert bulk[bid] == ledger.market_view(bid)


def test_bulk_market_views_keeps_the_order_it_was_given(ledger):
    """/api/markets feeds this from bets_by_status (ORDER BY id DESC). A plain
    `WHERE id IN (...)` answers in whatever order the planner likes, so without
    an explicit re-order the newest-first list the bot promises would shuffle."""
    fund(ledger, ALICE, 100_000_000)
    bids = [ledger.create_bet(ALICE, f"#{i}", ["А", "Б"]) for i in range(4)]
    assert [v["id"] for v in ledger.bulk_market_views(bids)] == bids
    assert [v["id"] for v in ledger.bulk_market_views(list(reversed(bids)))] == list(
        reversed(bids)
    )
    ordered = [int(b["id"]) for b in ledger.bets_by_status("open", 20)]
    assert ordered == sorted(ordered, reverse=True)  # sanity: bets_by_status is DESC
    assert [v["id"] for v in ledger.bulk_market_views(ordered)] == ordered


def test_bulk_market_views_edge_cases(ledger):
    assert ledger.bulk_market_views([]) == []
    assert ledger.bulk_market_views([999_999]) == []  # unknown id: dropped, no KeyError
    fund(ledger, ALICE, 10_000_000)
    bid = ledger.create_bet(ALICE, "Дубли?", ["А", "Б"])
    once = ledger.bulk_market_views([bid, bid, bid])
    assert [v["id"] for v in once] == [bid]  # one view per market, not per request


def test_bulk_market_views_expired_flag_tracks_status(ledger):
    """`expired` means "open but past grace" — refundable. A resolved bet whose
    deadline has since blown is settled money, not a refund, so it stays False."""
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    now = int(time.time())
    stale = ledger.create_bet(ALICE, "Просрочен", ["А", "Б"], close_at=now + 3600)
    ledger.place_bet(stale, BOB, 0, 5_000_000)
    fresh = ledger.create_bet(ALICE, "Живой", ["А", "Б"], close_at=now + 3600)
    ledger.place_bet(fresh, BOB, 0, 5_000_000)
    # Clock forward: only `stale` gets its deadline pushed past the grace.
    ledger._conn.execute(
        "UPDATE bets SET close_at = %s WHERE id = %s",
        (now - (config.MARKET_GRACE_HOURS + 1) * 3600, stale),
    )
    ledger._conn.commit()
    views = {v["id"]: v for v in ledger.bulk_market_views([stale, fresh])}
    assert views[stale]["expired"] is True
    assert views[fresh]["expired"] is False
    assert ledger.resolve_bet(stale, 0, ALICE)[0]
    assert ledger.bulk_market_views([stale])[0]["expired"] is False


def test_bulk_market_views_username_survives_a_missing_user_row(ledger):
    # The join replaces a username_of() call per row; a creator with no users row
    # (or a NULL username) must still read as None rather than dropping the bet.
    fund(ledger, ALICE, 10_000_000)
    anon = ledger.create_bet(ALICE, "Аноним?", ["А", "Б"])
    named = ledger.create_bet(BOB, "Именной?", ["А", "Б"])
    ledger.ensure_user(BOB, "bob")
    views = {v["id"]: v for v in ledger.bulk_market_views([anon, named])}
    assert views[anon]["creator"] == {"id": ALICE, "username": None}
    assert views[named]["creator"] == {"id": BOB, "username": "bob"}
    assert views[anon] == ledger.market_view(anon)
    assert views[named] == ledger.market_view(named)


def test_user_positions_covers_every_open_bet_of_the_user(ledger):
    """user_positions was rewritten to fetch all its bets in two queries. It
    must still report each (bet, option) row and the same parimutuel potential
    as bet_totals, across several bets and with non-open ones dropped."""
    fund(ledger, ALICE, 300_000_000)
    fund(ledger, BOB, 300_000_000)
    fund(ledger, CAROL, 300_000_000)
    b1 = ledger.create_bet(ALICE, "Первый?", ["А", "Б"])
    b2 = ledger.create_bet(ALICE, "Второй?", ["А", "Б", "В"])
    b3 = ledger.create_bet(ALICE, "Третий?", ["А", "Б"])
    ledger.place_bet(b1, BOB, 0, 20_000_000)
    ledger.place_bet(b1, BOB, 1, 5_000_000)  # two options in one bet: two rows
    ledger.place_bet(b1, ALICE, 1, 10_000_000)
    ledger.place_bet(b2, BOB, 2, 6_000_000)
    ledger.place_bet(b2, CAROL, 0, 9_000_000)
    ledger.place_bet(b3, BOB, 1, 7_000_000)
    close_bet(ledger, b3)
    ledger.resolve_bet(b3, 1, ALICE)  # settled: not an open position

    rows = ledger.user_positions(BOB)
    assert {(r["bet_id"], r["option_idx"]) for r in rows} == {(b1, 0), (b1, 1), (b2, 2)}
    for r in rows:
        totals = ledger.bet_totals(r["bet_id"])  # the whole pool, all backers
        mine = ledger.user_bet_stake(r["bet_id"], BOB)  # only BOB's own stakes
        pot = sum(totals.values())
        assert r["stake_micro"] == mine[r["option_idx"]]
        assert r["potential_micro"] == r["stake_micro"] * pot // totals[r["option_idx"]]
        assert r["question"] == ledger.get_bet(r["bet_id"])["question"]
        assert r["close_at"] == ledger.get_bet(r["bet_id"])["close_at"]
    # b1 option 1 is shared (BOB 5 + ALICE 10 of a 35 pot): a stake that leaked
    # in from the pooled totals would pay BOB for money he never risked.
    shared = next(r for r in rows if (r["bet_id"], r["option_idx"]) == (b1, 1))
    assert (shared["stake_micro"], shared["potential_micro"]) == (5_000_000, 11_666_666)
    # Scoping: pooled totals come from every backer, stakes from just this one.
    carol = ledger.user_positions(CAROL)
    assert [(c["bet_id"], c["option_idx"], c["stake_micro"]) for c in carol] == [
        (b2, 0, 9_000_000)
    ]
    assert carol[0]["potential_micro"] == 15_000_000  # whole pot: sole winner side
    alice = ledger.user_positions(ALICE)
    assert [(a["bet_id"], a["option_idx"], a["stake_micro"]) for a in alice] == [
        (b1, 1, 10_000_000)
    ]
    assert ledger.user_positions(4242) == []  # a stranger has nothing open


def test_block_tracking_and_close(ledger):
    assert ledger.last_block() == 0
    ledger.set_last_block(12345)
    assert ledger.last_block() == 12345
    ledger.close()  # must not raise


def test_open_bets_past_deadline_only_due_unnotified(ledger):
    past = int(time.time()) - 100
    future = int(time.time()) + 86400
    a = ledger.create_bet(ALICE, "Истёк", ["Да"], close_at=past)
    ledger.create_bet(ALICE, "Будущий", ["Да"], close_at=future)
    ledger.create_bet(ALICE, "Без дедлайна", ["Да"], close_at=None)
    fund(ledger, ALICE, 1_000_000)

    assert [r["id"] for r in ledger.open_bets_past_deadline()] == [a]
    ledger.mark_deadline_notified(a)
    assert ledger.open_bets_past_deadline() == []

    # Resolved markets are never returned, even with a past close_at.
    b = ledger.create_bet(ALICE, "Решён", ["Да", "Нет"], close_at=future)
    fund(ledger, ALICE, 1_000_000)
    fund(ledger, BOB, 1_000_000)
    ledger.place_bet(b, BOB, 0, 100_000)
    ledger._conn.execute("UPDATE bets SET close_at = %s WHERE id = %s", (past, b))
    ledger._conn.commit()
    ledger.resolve_bet(b, 0, ALICE)
    assert ledger.open_bets_past_deadline() == []


def test_creator_fees_only_market_fees(ledger):
    fund(ledger, ALICE, 1_000_000)
    fund(ledger, BOB, 1_000_000)
    bid = ledger.create_bet(ALICE, "Q", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 100_000)
    ledger.place_bet(bid, BOB, 1, 100_000)
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    assert ledger.creator_fees(ALICE) > 0
    # A withdraw fee is NOT creator income (it's what the platform charges).
    ledger.record_withdraw_fee(ALICE, "0x" + "a" * 40, 10_000, "0x" + "1" * 64)
    assert ledger.creator_fees(ALICE) > 0
    ledger.close()


# ---------- user settings ----------


def test_settings_defaults(ledger):
    assert ledger.get_settings(ALICE) == {
        "reaction_tips": True,
        "notify_deposits": True,
        "lang": "ru",
    }


def test_settings_toggle_and_unknown_key(ledger):
    ledger.set_setting(ALICE, "reaction_tips", False)
    ledger.set_setting(ALICE, "notify_deposits", False)
    assert ledger.get_settings(ALICE) == {
        "reaction_tips": False,
        "notify_deposits": False,
        "lang": "ru",
    }
    try:
        ledger.set_setting(ALICE, "bogus", True)
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_settings_language_roundtrip(ledger):
    for code in ("en", "zh", "ru"):
        ledger.set_setting(ALICE, "lang", code)
        assert ledger.get_settings(ALICE)["lang"] == code
    try:
        ledger.set_setting(ALICE, "lang", "de")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


# ---------- rain (group giveaway) ----------


def test_rain_splits_exactly_and_conserves(ledger):
    fund(ledger, ALICE, 100_000_000)
    members = (BOB, CAROL, 1004, 1005)
    for u in members:
        ledger.record_message(-1000, u, u)
    before = total_balance(ledger)
    ok, msg, chosen = ledger.rain(-1000, ALICE, 10_000_000, 4)
    assert ok
    assert sorted(chosen) == sorted(members)
    assert ledger.balance(ALICE) == Decimal("90.000000")
    for u in members:
        assert ledger.balance(u) == Decimal("2.500000")
    assert total_balance(ledger) == before  # pure transfers, nothing lost


def test_rain_remainder_stays_with_sender(ledger):
    fund(ledger, ALICE, 100_000_000)
    for u in (BOB, CAROL):
        ledger.record_message(-1000, u, u)
    ok, msg, chosen = ledger.rain(-1000, ALICE, 5_000_001, 2)  # 2 x 2.5 USDC, 1 micro left
    assert ok
    assert ledger.balance(ALICE) == Decimal("95.000000")  # only share x count debited
    assert ledger.balance(BOB) == Decimal("2.500000")


def test_rain_excludes_sender(ledger):
    fund(ledger, ALICE, 100_000_000)
    for u in (BOB, CAROL):
        ledger.record_message(-1000, u, u)
    ledger.record_message(-1000, 99, ALICE)  # sender wrote too
    ok, msg, chosen = ledger.rain(-1000, ALICE, 6_000_000, 2)
    assert ok
    assert ALICE not in chosen


def test_rain_not_enough_members(ledger):
    fund(ledger, ALICE, 100_000_000)
    ledger.record_message(-1000, 1, BOB)
    ok, msg, chosen = ledger.rain(-1000, ALICE, 10_000_000, 3)
    assert not ok and "мало активных" in msg
    assert chosen == []
    assert ledger.balance(ALICE) == Decimal("100.000000")


def test_rain_insufficient_balance(ledger):
    ledger.record_message(-1000, 1, BOB)
    ok, msg, chosen = ledger.rain(-1000, ALICE, 10_000_000, 1)
    assert not ok and "Недостаточно" in msg
    assert ledger.balance(ALICE) == Decimal("0")


def test_rain_min_micro_per_recipient(ledger):
    for u in (BOB, CAROL, 1004, 1005):
        ledger.record_message(-1000, u, u)
    ok, msg, chosen = ledger.rain(-1000, ALICE, 3, 4)  # less than 1 micro each
    assert not ok


# ---------- market analytics ----------


def test_payouts_for_open_market_empty(ledger):
    fund(ledger, ALICE, 10_000_000)
    bid = ledger.create_bet(ALICE, "Q", ["А", "Б"])
    assert ledger.payouts_for(bid) == []


def test_payouts_for_matches_resolve_math(ledger):
    fund(ledger, ALICE, 700_000_000)
    fund(ledger, BOB, 500_000_000)
    fund(ledger, CAROL, 100_000_000)
    bid = ledger.create_bet(ALICE, "Кто выиграет?", ["А", "Б"])
    ledger.place_bet(bid, ALICE, 1, 100_000_000)
    ledger.place_bet(bid, BOB, 0, 400_000_000)
    ledger.place_bet(bid, CAROL, 0, 100_000_000)
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    ps = {p["tg_id"]: p for p in ledger.payouts_for(bid)}
    assert ps[BOB]["win"] and ps[CAROL]["win"] and not ps[ALICE]["win"]
    assert ps[ALICE]["net_micro"] == 0
    # winners share pot minus 2% fee on profit: 480 - 1.6 + 120 - 0.4 = 598
    assert ps[BOB]["net_micro"] == 478_400_000
    assert ps[CAROL]["net_micro"] == 119_600_000
    assert ps[BOB]["net_micro"] + ps[CAROL]["net_micro"] == 598_000_000


def test_market_view_backers(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    fund(ledger, CAROL, 100_000_000)
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, ALICE, 0, 10_000_000)
    ledger.place_bet(bid, BOB, 0, 5_000_000)
    ledger.place_bet(bid, CAROL, 1, 3_000_000)
    view = ledger.market_view(bid)
    assert [o["backers"] for o in view["options"]] == [2, 1]
    assert view["total_backers"] == 3


def test_user_bet_stake(ledger):
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    bid = ledger.create_bet(ALICE, "Q", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 2_000_000)
    ledger.place_bet(bid, BOB, 0, 3_000_000)
    ledger.place_bet(bid, BOB, 1, 1_000_000)
    assert ledger.user_bet_stake(bid, BOB) == {0: 5_000_000, 1: 1_000_000}
    assert ledger.user_bet_stake(bid, ALICE) == {}


def test_volume_history_and_30d(ledger):
    fund(ledger, ALICE, 100_000_000)  # deposit 100
    ledger.transfer(ALICE, BOB, 20_000_000)  # tip 20
    bid = ledger.create_bet(ALICE, "Q", ["А", "Б"])
    ledger.place_bet(bid, ALICE, 0, 10_000_000)  # bet 10
    hist = ledger.volume_history(14)
    # One row per day, zero-filled: a sparse series drew a lonely bar under a
    # "last 14 days" heading.
    assert len(hist) == 14
    assert sum(r["volume_micro"] for r in hist) == 130_000_000
    assert hist[-1]["volume_micro"] == 130_000_000  # today is the last bucket
    assert [r["volume_micro"] for r in hist[:-1]] == [0] * 13
    assert ledger.global_stats()["volume_30d_micro"] == 130_000_000


def test_volume_includes_lmsr_purchases_and_books_an_exit_once(ledger):
    """The landing page lists share purchases in the volume legend, so a
    market_buy has to be counted — and its market_sell must not be: the same
    USDC was already counted when it entered the market. The creator's subsidy is
    counted like a pool stake, because it is the same shape of money."""
    fund(ledger, ALICE, 100_000_000)
    fund(ledger, CAROL, 10_000_000)  # the creator funds the AMM subsidy
    mid = ledger.create_market(CAROL, "Q?", ["А", "Б"], 10_000_000)
    assert isinstance(mid, int)
    status, info = ledger.buy_shares(mid, ALICE, 0, 5_000_000)
    assert status == "ok", status
    # Two deposits (the second funds the subsidy), the subsidy, the purchase.
    assert ledger.global_stats()["volume_micro"] == 125_000_000

    status, _ = ledger.sell_shares(mid, ALICE, 0, info["shares"])
    assert status == "ok", status
    assert ledger.global_stats()["volume_micro"] == 125_000_000


def test_volume_counts_content_purchases_but_not_the_earnings_mirror(ledger):
    """A paywalled post and a paid channel subscription are USDC a user spends
    inside the bot, so the published volume has to include them — while the
    creator's `paywall_earn` / `channel_earn` row is the same movement seen from
    the other account and would book it twice."""
    from bot.ledger._views import VOLUME_KINDS

    fund(ledger, ALICE, 50_000_000)
    fund(ledger, BOB, 1_000_000)  # owner of the post and of the channel
    item = ledger.create_paywall(BOB, "Пост", 20_000_000, "текст за платёжом")
    assert item is not None
    assert ledger.buy_paywall(ALICE, item) == "ok"
    assert ledger.set_paywall_channel(-10020, BOB, 5_000_000) is True
    assert ledger.subscribe_channel(-10020, ALICE) == "ok"

    # 50 + 1 deposited, 20 for the post, 5 for the channel.
    assert ledger.global_stats()["volume_micro"] == 76_000_000
    assert not {"paywall_earn", "channel_earn"} & set(VOLUME_KINDS)


def test_all_users(ledger):
    fund(ledger, ALICE, 1)
    ledger.ensure_user(BOB, "bob")
    assert {int(r["tg_id"]) for r in ledger.all_users()} == {ALICE, BOB}


# ---------- x402 agent payments ----------


def test_x402_credit_and_replay_proof(ledger):
    fund(ledger, ALICE, 1_000_000)  # 1 USDC
    tx = "0x" + "aa" * 32
    assert ledger.credit_x402(ALICE, tx, 5_000_000, "0xsender") is True
    assert ledger.user_view(ALICE)["balance_micro"] == 6_000_000
    assert ledger.user_view(ALICE)["tips_received_micro"] == 5_000_000
    # same tx again: refused, balance untouched
    assert ledger.credit_x402(ALICE, tx, 5_000_000, "0xsender") is False
    assert ledger.user_view(ALICE)["balance_micro"] == 6_000_000
    assert ledger.x402_paid(tx) is True
    assert ledger.x402_paid("0x" + "bb" * 32) is False


def test_x402_counts_into_volume_and_stats(ledger):
    fund(ledger, ALICE, 1_000_000)  # 1 USDC
    assert ledger.credit_x402(ALICE, "0x" + "cc" * 32, 7_000_000, "0xsender") is True
    stats = ledger.global_stats()
    assert stats["x402_micro"] == 7_000_000
    assert stats["volume_micro"] == 8_000_000
    assert stats["volume_30d_micro"] == 8_000_000
    assert ledger.user_stats(ALICE)[1] == 7_000_000  # tips_received


@pytest.mark.parametrize("count", [1, 2])
def test_rain_is_counted_once_and_in_the_right_direction(ledger, count):
    """A rain is one debit of the sender and `count` credits. Recipients must
    not show up as tippers, the sender must not receive their own shares, and
    the shares must not be added to volume a second time."""
    fund(ledger, ALICE, 10_000_000)
    for u in (BOB, CAROL)[:count]:
        ledger.record_message(-1000, u, u)
    ok, _, chosen = ledger.rain(-1000, ALICE, 2_000_000, count)
    assert ok and sorted(chosen) == sorted((BOB, CAROL)[:count])
    share = 2_000_000 // count

    assert ledger.user_stats(ALICE)[:2] == (2_000_000, 0)
    for u in chosen:
        assert ledger.user_stats(u)[:2] == (0, share)
    assert [int(r["tg_id"]) for r in ledger.top_tippers()] == [ALICE]
    stats = ledger.global_stats()
    assert stats["tips_micro"] == 2_000_000
    assert stats["volume_micro"] == 12_000_000
    assert stats["volume_30d_micro"] == 12_000_000
    assert sum(r["volume_micro"] for r in ledger.volume_history()) == 12_000_000


def test_credit_negative_amount_rejected(ledger):
    """A negative credit would mint balance out of thin air (a drained hot
    wallet for the exchange rate). The ledger must refuse it outright."""
    ledger.ensure_user(ALICE, "alice")
    from pytest import raises
    with raises(ValueError):
        ledger.credit(ALICE, -1, "tx")
    assert ledger.user_view(ALICE)["balance_micro"] == 0
    assert ledger.balance(ALICE) == 0


# ---------- paywall (paid content) ----------


def test_paywall_create_and_list(ledger):
    ledger.ensure_user(ALICE, "alice")
    item_id = ledger.create_paywall(ALICE, "Мой отчёт", 5_000_000, "секрет")
    row = ledger.paywall_item(item_id)
    assert row["title"] == "Мой отчёт"
    assert row["price_micro"] == 5_000_000
    assert row["content"] == "секрет"
    assert [int(r["id"]) for r in ledger.paywall_items_list()] == [item_id]
    assert ledger.paywall_item(999) is None


def test_paywall_items_list_is_bounded_and_leaves_the_paid_text_out(ledger):
    """Every page of the marketplace used to read every post on sale, each one's full
    paid text included (up to PAYWALL_MAX_CONTENT_LEN bytes), and pushed all of it
    across the single serialized ledger connection — text the list never shows. Only
    a buyer reads content, and that goes through paywall_item()."""
    ids = [ledger.create_paywall(ALICE, f"пост {i}", 100_000 + i, "x" * 3000) for i in range(5)]
    page = ledger.paywall_items_list(3)
    assert [int(r["id"]) for r in page] == sorted(ids, reverse=True)[:3]
    assert all("content" not in r for r in page)
    assert ledger.paywall_item(ids[-1])["content"] == "x" * 3000
    # no limit keeps the whole listing for the callers that want it
    assert len(ledger.paywall_items_list()) == 5


def test_paywall_buy_flow(ledger):
    fund(ledger, ALICE, 1_000_000)  # 1 USDC buyer
    fund(ledger, BOB, 1_000_000)  # owner
    item_id = ledger.create_paywall(BOB, "Пост", 400_000, "контент")

    assert ledger.buy_paywall(ALICE, item_id) == "ok"
    assert ledger.user_view(ALICE)["balance_micro"] == 600_000
    assert ledger.user_view(BOB)["balance_micro"] == 1_400_000
    assert ledger.paywall_purchased(item_id, ALICE) is True

    # second purchase is a dup (content re-shown for free)
    assert ledger.buy_paywall(ALICE, item_id) == "dup"
    assert ledger.user_view(ALICE)["balance_micro"] == 600_000
    assert ledger.user_view(BOB)["balance_micro"] == 1_400_000


def test_paywall_purchased_bulk_marks_exactly_what_a_buyer_owns(ledger):
    """/paywall list asked paywall_purchased() once per post, so the page cost one
    query per post anyone ever put up for sale. The batch answer has to agree with
    the row-by-row one — and must not leak another buyer's purchases in."""
    fund(ledger, ALICE, 10_000_000)
    fund(ledger, CAROL, 10_000_000)
    items = [ledger.create_paywall(BOB, f"пост {i}", 100, "x") for i in range(4)]
    assert ledger.buy_paywall(ALICE, items[0]) == "ok"
    assert ledger.buy_paywall(ALICE, items[2]) == "ok"
    assert ledger.buy_paywall(CAROL, items[1]) == "ok"

    mine = ledger.paywall_purchased_bulk(items, ALICE)
    assert mine == {items[0], items[2]}
    assert ledger.paywall_purchased_bulk(items, CAROL) == {items[1]}
    assert ledger.paywall_purchased_bulk(items, BOB) == set()  # the owner never buys
    assert ledger.paywall_purchased_bulk([], ALICE) == set()
    assert ledger.paywall_purchased_bulk([items[0], items[0]], ALICE) == {items[0]}
    for item_id in items:  # parity, post by post
        assert (item_id in mine) is ledger.paywall_purchased(item_id, ALICE)


def test_paywall_buy_insufficient_and_missing(ledger):
    fund(ledger, ALICE, 100_000)
    item_id = ledger.create_paywall(BOB, "Дорого", 500_000, "x")
    assert ledger.buy_paywall(ALICE, item_id) == "insufficient"
    assert ledger.user_view(ALICE)["balance_micro"] == 100_000
    assert ledger.buy_paywall(ALICE, 999) == "missing"


def test_paywall_owner_cannot_self_buy(ledger):
    fund(ledger, ALICE, 10_000_000)
    item_id = ledger.create_paywall(ALICE, "Мой пост", 500_000, "секрет")
    assert ledger.buy_paywall(ALICE, item_id) == "self"
    assert ledger.balance(ALICE) == Decimal("10.000000")
    assert ledger.paywall_purchased(item_id, ALICE) is False


def test_paywall_x402_purchase_credits_owner(ledger):
    fund(ledger, ALICE, 1_000_000)  # owner
    item_id = ledger.create_paywall(ALICE, "Отчёт", 5_000_000, "секрет")
    tx = "0x" + "dd" * 32
    assert ledger.x402_paywall_purchase(ALICE, item_id, tx, 5_000_000, "0xagent") == "ok"
    assert ledger.user_view(ALICE)["balance_micro"] == 6_000_000
    assert ledger.x402_paid(tx) is True
    # replay of the same tx -> 'replay', no double credit
    assert ledger.x402_paywall_purchase(ALICE, item_id, tx, 5_000_000, "0xagent") == "replay"
    assert ledger.user_view(ALICE)["balance_micro"] == 6_000_000
    # a tx already used as a tip cannot be replayed for a purchase either
    tx2 = "0x" + "ee" * 32
    assert ledger.credit_x402(ALICE, tx2, 1_000_000, "0xagent") is True
    assert ledger.x402_paywall_purchase(ALICE, item_id, tx2, 5_000_000, "0xagent") == "replay"
    assert ledger.user_view(ALICE)["balance_micro"] == 7_000_000


def test_paywall_shows_up_in_history(ledger):
    fund(ledger, ALICE, 1_000_000)
    fund(ledger, BOB, 1_000_000)
    item_id = ledger.create_paywall(BOB, "Пост", 400_000, "контент")
    ledger.buy_paywall(ALICE, item_id)
    alice_log = ledger.history(ALICE, 5)
    bob_log = ledger.history(BOB, 5)
    assert alice_log[0]["kind"] == "paywall"
    assert alice_log[0]["amount"] == 400_000
    assert bob_log[0]["kind"] == "paywall_earn"
    assert bob_log[0]["amount"] == 400_000


def test_paywall_item_limit_per_user(ledger, monkeypatch):
    from bot import config as cfg

    monkeypatch.setattr(cfg, "PAYWALL_MAX_ITEMS_PER_USER", 2)
    assert ledger.create_paywall(ALICE, "1", 100, "x") is not None
    assert ledger.create_paywall(ALICE, "2", 100, "x") is not None
    assert ledger.create_paywall(ALICE, "3", 100, "x") is None  # cap reached
    assert ledger.create_paywall(BOB, "b", 100, "x") is not None  # other user


def test_paywall_channel_limit_per_user(ledger, monkeypatch):
    from bot import config as cfg

    monkeypatch.setattr(cfg, "PAYWALL_MAX_CHANNELS_PER_USER", 2)
    assert ledger.set_paywall_channel(-100001, ALICE, 100)
    assert ledger.set_paywall_channel(-100002, ALICE, 100)
    assert not ledger.set_paywall_channel(-100003, ALICE, 100)  # cap reached
    # updating an existing channel never counts against the cap
    assert ledger.set_paywall_channel(-100001, ALICE, 200)
    assert ledger.set_paywall_channel(-100004, BOB, 100)


# ---------- channel paywall (paid access to channels) ----------


def test_paywall_channel_crud(ledger):
    ledger.set_paywall_channel(-100123, ALICE, 5_000_000)
    ch = ledger.paywall_channel(-100123)
    assert ch["owner_tg"] == ALICE
    assert ch["price_micro"] == 5_000_000
    assert ch["period_days"] == 30
    assert ledger.paywall_channel(-999) is None
    ledger.set_paywall_channel(-100123, ALICE, 7_000_000, 7)
    assert ledger.paywall_channel(-100123)["price_micro"] == 7_000_000
    assert ledger.paywall_channel(-100123)["period_days"] == 7
    assert [int(r["chat_id"]) for r in ledger.paywall_channels_list()] == [-100123]
    ledger.disable_paywall_channel(-100123, ALICE)
    assert ledger.paywall_channel(-100123) is None


def test_paywall_channels_list_page_is_a_stable_prefix(ledger):
    """created_at has second resolution, so channels registered together tie, and a
    LIMIT over a tie can hand back an arbitrary subset. chat_id has to settle it, or
    the bounded page shows channels the full listing did not."""
    for i in range(5):
        assert ledger.set_paywall_channel(-1001 - i, ALICE, 500_000)
    full = [int(r["chat_id"]) for r in ledger.paywall_channels_list()]
    assert len(full) == 5
    assert [int(r["chat_id"]) for r in ledger.paywall_channels_list(2)] == full[:2]
    assert [int(r["chat_id"]) for r in ledger.paywall_channels_list(0)] == []


def test_paywall_channel_subscribe_flow(ledger):
    fund(ledger, ALICE, 1_000_000)  # buyer
    fund(ledger, BOB, 1_000_000)  # owner
    ledger.set_paywall_channel(-100123, BOB, 400_000)
    assert ledger.subscribe_channel(-100123, ALICE) == "ok"
    assert ledger.user_view(ALICE)["balance_micro"] == 600_000
    assert ledger.user_view(BOB)["balance_micro"] == 1_400_000
    sub = ledger.channel_subscription(-100123, ALICE)
    assert int(sub["expires_at"]) > time.time() + 29 * 86400
    # not for sale / insufficient
    assert ledger.subscribe_channel(-999, ALICE) == "missing"
    ledger.set_paywall_channel(-100124, BOB, 700_000)  # more than ALICE has left
    assert ledger.subscribe_channel(-100124, ALICE) == "insufficient"
    assert ledger.user_view(ALICE)["balance_micro"] == 600_000


def test_channel_subscriptions_bulk_matches_channel_subscription(ledger):
    """/paywall channels asked for one subscription per channel. The batch read
    must hand back the very same rows keyed by chat, leave out channels the user
    never bought, and never show another subscriber's expiry."""
    fund(ledger, ALICE, 5_000_000)
    fund(ledger, CAROL, 5_000_000)
    for chat in (-1001, -1002, -1003):
        assert ledger.set_paywall_channel(chat, BOB, 100)
    assert ledger.subscribe_channel(-1001, ALICE) == "ok"
    assert ledger.subscribe_channel(-1003, ALICE) == "ok"
    assert ledger.subscribe_channel(-1001, CAROL) == "ok"

    asked = [-1001, -1002, -1003, -1004]  # -1004 is not even for sale
    subs = ledger.channel_subscriptions_bulk(asked, ALICE)
    assert set(subs) == {-1001, -1003}
    for chat, row in subs.items():
        assert row == ledger.channel_subscription(chat, ALICE)
    assert ledger.channel_subscriptions_bulk(asked, CAROL) == {
        -1001: ledger.channel_subscription(-1001, CAROL)
    }
    assert ledger.channel_subscriptions_bulk([], ALICE) == {}
    # Duplicates collapse: the placeholder list must match the parameter list.
    assert ledger.channel_subscriptions_bulk([-1001, -1001, -1003], ALICE) == subs


def test_paywall_channel_owner_cannot_self_subscribe(ledger):
    fund(ledger, ALICE, 10_000_000)
    ledger.set_paywall_channel(-100123, ALICE, 400_000)
    assert ledger.subscribe_channel(-100123, ALICE) == "self"
    assert ledger.balance(ALICE) == Decimal("10.000000")
    assert ledger.channel_subscription(-100123, ALICE) is None


def test_paywall_channel_subscribe_extends_active(ledger):
    fund(ledger, ALICE, 10_000_000)
    ledger.set_paywall_channel(-100123, BOB, 400_000)
    assert ledger.subscribe_channel(-100123, ALICE) == "ok"
    first = int(ledger.channel_subscription(-100123, ALICE)["expires_at"])
    assert ledger.subscribe_channel(-100123, ALICE) == "ok"
    second = int(ledger.channel_subscription(-100123, ALICE)["expires_at"])
    assert second - first == 30 * 86400  # extended from the current expiry
    assert ledger.user_view(ALICE)["balance_micro"] == 10_000_000 - 800_000


def test_paywall_channel_expire_and_list(ledger):
    fund(ledger, ALICE, 1_000_000)
    ledger.set_paywall_channel(-100123, BOB, 400_000)
    ledger.subscribe_channel(-100123, ALICE)
    rows = ledger.active_channel_subscriptions()
    assert [(int(r["chat_id"]), r["tg_id"]) for r in rows] == [(-100123, ALICE)]
    ledger.expire_channel_subscription(-100123, ALICE)
    assert ledger.active_channel_subscriptions() == []
    assert ledger.channel_subscription(-100123, ALICE) is None


def test_paywall_channel_history_kinds(ledger):
    fund(ledger, ALICE, 1_000_000)
    fund(ledger, BOB, 1_000_000)
    ledger.set_paywall_channel(-100123, BOB, 400_000)
    ledger.subscribe_channel(-100123, ALICE)
    alice_log = ledger.history(ALICE, 5)
    bob_log = ledger.history(BOB, 5)
    assert alice_log[0]["kind"] == "channel_pay"
    # `amount` is positive for every kind: the direction comes from the kind, so
    # a debit row must not be stored as a negative number (it rendered as −-0.4).
    assert alice_log[0]["amount"] == 400_000
    assert bob_log[0]["kind"] == "channel_earn"
    assert bob_log[0]["amount"] == 400_000


# ---------- grace-period warning ----------


def test_grace_warning_only_when_period_nearly_over(ledger):
    # grace is 72h; market closed 60h ago -> 12h left -> needs the warning
    early = ledger.create_bet(ALICE, "Скоро", ["Да"], close_at=int(time.time()) - 60 * 3600)
    ledger.mark_deadline_notified(early)
    warned = ledger.bets_need_grace_warning(12 * 3600)
    assert [int(r["id"]) for r in warned] == [early]
    assert warned[0]["close_at"] is not None


def test_grace_warning_skips_markets_not_due(ledger):
    # 10h past deadline -> 62h of grace left -> too early to warn
    far = ledger.create_bet(ALICE, "Далеко", ["Да"], close_at=int(time.time()) - 10 * 3600)
    ledger.mark_deadline_notified(far)
    assert ledger.bets_need_grace_warning(12 * 3600) == []


def test_grace_warning_skips_until_deadline_pinged(ledger):
    # deadline_notified=0 -> the first ping never went out, no warning yet
    never = ledger.create_bet(ALICE, "Тихий", ["Да"], close_at=int(time.time()) - 60 * 3600)
    assert ledger.bets_need_grace_warning(12 * 3600) == []
    ledger.mark_deadline_notified(never)
    assert [int(r["id"]) for r in ledger.bets_need_grace_warning(12 * 3600)] == [never]


def test_grace_warning_once(ledger):
    bid = ledger.create_bet(ALICE, "Раз", ["Да"], close_at=int(time.time()) - 60 * 3600)
    ledger.mark_deadline_notified(bid)
    assert ledger.bets_need_grace_warning(12 * 3600)
    ledger.mark_grace_warned(bid)
    assert ledger.bets_need_grace_warning(12 * 3600) == []


def test_grace_warning_skips_resolved(ledger):
    fund(ledger, ALICE, 10_000_000)
    fund(ledger, BOB, 10_000_000)
    bid = ledger.create_bet(ALICE, "Решён", ["Да", "Нет"], close_at=None)
    ledger.place_bet(bid, BOB, 0, 100_000)
    close_bet(ledger, bid)
    assert ledger.resolve_bet(bid, 0, ALICE)[0]
    # mark the deadline as passed (resolved markets must never be re-warned)
    ledger._conn.execute("UPDATE bets SET close_at = %s WHERE id = %s", (int(time.time()) - 60 * 3600, bid))
    ledger._conn.commit()
    ledger.mark_deadline_notified(bid)
    assert ledger.bets_need_grace_warning(12 * 3600) == []


def test_reconnect_after_connection_drop(ledger):
    # Simulate a PostgreSQL restart: kill the socket from the client side.
    ledger._conn.close()
    assert ledger._conn.closed
    # The next call must transparently reconnect and work.
    fund(ledger, ALICE, 10_000_000)
    assert ledger.balance(ALICE) == Decimal("10.000000")
    # The connection is live again (a subsequent call also works).
    assert ledger.user_exists(ALICE)


def test_reconnect_after_server_side_drop(ledger):
    # Force the server to drop the connection (pg_terminate_backend) — the
    # proxy must notice the broken socket and reconnect on the next call.
    import psycopg

    try:
        from conftest import TEST_ADMIN_URL
    except ImportError:
        from tests.conftest import TEST_ADMIN_URL

    pid = ledger._conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]
    # Terminate the backend only while the connection is IDLE (no open
    # transaction). Reconnecting mid-transaction is deliberately unsupported:
    # re-running a statement there could silently drop earlier uncommitted
    # writes of the same transaction (e.g. a debit without its credit).
    ledger._conn.commit()
    with psycopg.connect(TEST_ADMIN_URL, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
    # poison the client-side state so a reconnect is exercised, not a fresh call
    try:
        ledger._conn.execute("SELECT 1")
    except Exception:
        pass
    fund(ledger, BOB, 5_000_000)
    assert ledger.balance(BOB) == Decimal("5.000000")


def test_migration_does_not_disable_app_loggers(ledger):
    """alembic/env.py must call fileConfig(disable_existing_loggers=False).

    With the template default (True) every logger created *before* the upgrade
    is marked disabled for the life of the process. The upgrade runs inside the
    bot/agent process during Ledger.__init__, so all of tipbot's and agent's
    module-level loggers would go silent in production while money moves.
    """
    import logging

    import agent.caps  # noqa: F401  -- creates the real logger before the upgrade

    early = logging.getLogger("tipbot.probe.created.before.migration")
    early.disabled = False
    Ledger._run_alembic(TEST_DB_URL)
    assert early.disabled is False
    assert logging.getLogger("agent.caps").disabled is False


# ---------- schema migration wiring (alembic) ----------


def _alembic_stamp(ledger):
    ledger._conn.rollback()  # the test's own open transaction must not be trusted
    row = ledger._conn.execute("SELECT version_num FROM alembic_version").fetchone()
    return row["version_num"] if row else None


def test_run_alembic_upgrades_the_database_it_was_given(ledger, monkeypatch, caplog):
    """Ledger(database) must migrate *that* database, not whatever DATABASE_URL says.

    env.py used to rewrite sqlalchemy.url from the environment unconditionally, so
    every programmatic caller migrated the environment's database instead: locally
    the test suite ALTERed the developer's live `tippy` ledger, while tipbot_test —
    the database the Ledger actually uses — was never stamped at all, and only the
    DDL string 018 deleted kept it usable. The decoy below is unreachable on
    purpose: if alembic consults it, the upgrade fails and the stamp below never
    appears.
    """
    import logging

    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody:none@127.0.0.1:1/nope")
    with caplog.at_level(logging.ERROR, logger="tipbot.alembic"):
        Ledger._run_alembic(TEST_DB_URL)
    assert not caplog.records, caplog.text
    assert _alembic_stamp(ledger)


def test_alembic_runs_are_serialised_within_one_process(monkeypatch):
    """Two overlapping `command.upgrade` calls in one process corrupt each other.

    Alembic installs the names an env.py script reads into process-global dicts on
    entering an EnvironmentContext and deletes them on exit, so the second of two
    nested runs raises KeyError('config') out of a call _run_alembic() swallows —
    the tracked migrations just stop applying. This is reachable today:
    test_concurrent_buy_shares_no_insolvency builds a Ledger per thread.
    """
    import threading

    from alembic import command

    live, peak = [], []

    def fake_upgrade(cfg, target):
        live.append(1)
        peak.append(len(live))
        time.sleep(0.05)
        live.pop()

    monkeypatch.setattr(command, "upgrade", fake_upgrade)
    threads = [
        threading.Thread(target=Ledger._run_alembic, args=(TEST_DB_URL,)) for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == [1] * 4, f"overlapping alembic runs: {peak}"


@pytest.mark.parametrize("has_trades", [True, False])
def test_token_trade_downgrade_preserves_financial_history(monkeypatch, has_trades):
    import importlib.util
    from pathlib import Path
    from unittest.mock import MagicMock

    from sqlalchemy.engine import Connection, CursorResult

    filename = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "017_token_trade_kinds.py"
    spec = importlib.util.spec_from_file_location("token_trade_migration", filename)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    connection = MagicMock(spec=Connection)
    result = MagicMock(spec=CursorResult)
    result.scalar.return_value = 1 if has_trades else None
    connection.execute.return_value = result
    writes = []
    monkeypatch.setattr(migration.op, "get_bind", lambda: connection)
    monkeypatch.setattr(migration.op, "execute", writes.append)
    if has_trades:
        with pytest.raises(RuntimeError, match="financial"):
            migration.downgrade()
        assert not writes
    else:
        migration.downgrade()
        assert len(writes) == 2
        assert all("DELETE" not in statement for statement in writes)
    assert connection.execute.call_count == 1
    assert "token_buy" in str(connection.execute.call_args.args[0])
    assert "token_sale" in str(connection.execute.call_args.args[0])


def test_env_py_still_reads_database_url_for_a_plain_cli_run(ledger, monkeypatch, capsys):
    """`alembic upgrade head` from the docker entrypoint passes no attributes."""
    import pathlib

    from alembic.config import Config

    from alembic import command

    ini = pathlib.Path(__file__).resolve().parent.parent / "alembic.ini"
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    command.upgrade(Config(str(ini)), "head")
    assert _alembic_stamp(ledger)

    from sqlalchemy.engine import make_url

    url = make_url(TEST_DB_URL).set(password="test@only%secret").update_query_dict(
        {"application_name": "querymarker@private"}
    )
    # Verify interpolation and logging without using altered credentials to connect.
    db_url = url.render_as_string(hide_password=False)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("ALEMBIC_LOCK_TIMEOUT_MS", "invalid")
    cfg = Config(str(ini))
    with pytest.raises(SystemExit, match="ALEMBIC_LOCK_TIMEOUT_MS"):
        command.upgrade(cfg, "head")
    assert make_url(cfg.get_main_option("sqlalchemy.url")).password == "test@only%secret"
    logged = capsys.readouterr().err
    assert "migrating host=" in logged
    assert "querymarker" not in logged and "secret" not in logged


def test_env_py_refuses_to_migrate_a_guessed_database(monkeypatch):
    """Without a caller DSN or DATABASE_URL, stop instead of using alembic.ini.

    alembic.ini's sqlalchemy.url is a committed default (another host, another
    port); migrating it would leave the real database un-migrated while every
    check still said "head".
    """
    import pathlib

    import pytest
    from alembic.config import Config

    from alembic import command

    ini = pathlib.Path(__file__).resolve().parent.parent / "alembic.ini"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as exc:
        command.upgrade(Config(str(ini)), "head")
    assert "DATABASE_URL" in str(exc.value)


# ---------- the chain is the only schema source ----------

# `Ledger.__init__` runs `alembic upgrade head` and applies nothing after it, so the
# chain has to be sufficient by itself. These gates build one database that has never
# seen the DDL string 018 replaced, and measure the shipped code against it.
CHAIN_ONLY_DB = "tipbot_chain_only"
CHAIN_ONLY_URL = TEST_DB_URL.rsplit("/", 1)[0] + "/" + CHAIN_ONLY_DB

RUNTIME_PKGS = ("bot", "web", "agent", "deploy", "scripts")
EXEC_LIKE = frozenset({"execute", "executemany", "script"})
RELATION_RE = re.compile(r"\b(?:from|join|into|delete\s+from|update)\s+([a-z_][a-z0-9_.]*)")
CTE_RE = re.compile(r"\b([a-z_][a-z0-9_]*)\s*(?:\([^)]*\))?\s+as\s*\(")
# Reserved words that legally follow those keywords — none can name a table unquoted.
NOT_A_RELATION = frozenset({
    "select", "set", "values", "conflict", "returning", "where", "only", "distinct",
    "lateral", "natural", "recursive", "default", "if", "perform",
})
# Alembic's own bookkeeping table: written by alembic, read by alembic, named by no SQL here.
MIGRATION_TABLES = frozenset({"alembic_version"})
# `002` created a treasury-voting feature the bot never grew: no SQL in the runtime names
# these three, and every database here holds zero rows in them. Dropping them is a
# destructive change to live schemas and waits for the maintainer's word; until it comes,
# the set is pinned so the dead weight cannot grow by one more table nobody reads.
DEAD_TABLES = frozenset({"treasury_proposals", "treasury_transactions", "treasury_votes"})


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _sql_text(node, consts):
    """The SQL a call argument carries, as far as the AST can follow it."""
    import ast

    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else ""
    if isinstance(node, ast.FormattedValue):
        return ""  # a bound value is not a relation name
    if isinstance(node, ast.JoinedStr):
        return " ".join(_sql_text(v, consts) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _sql_text(node.left, consts) + " " + _sql_text(node.right, consts)
    if isinstance(node, ast.Name):
        return consts.get(node.id, "")
    return ""


def _assigned_text(tree):
    """Names this module binds to a string, so `execute(SQL)` is followed to its body."""
    import ast

    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign | ast.AugAssign):
            targets, value = [node.target], node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                text = _sql_text(value, out)
                if text.strip():
                    out[target.id] = text
    return out


def executed_relations() -> dict[str, set[str]]:
    """Every relation named by SQL the shipped code hands to `execute()`.

    Read from the call argument, not from the file text: prose is full of "from" and
    "update", and a gate that matched sentences could be satisfied by a schema missing
    real tables — or, worse, kept honest only by a list of words someone decides are
    prose.
    """
    import ast

    found: dict[str, set[str]] = {}
    for pkg in RUNTIME_PKGS:
        for dirpath, _dirs, files in os.walk(os.path.join(_root(), pkg)):
            for fname in files:
                if not fname.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, encoding="utf-8-sig") as handle:
                    text = handle.read()
                tree = ast.parse(text)
                consts = _assigned_text(tree)
                rel = os.path.relpath(path, _root()).replace("\\", "/")
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call) or not node.args:
                        continue
                    func = node.func
                    if not (isinstance(func, ast.Attribute) and func.attr in EXEC_LIKE):
                        continue
                    sql = _sql_text(node.args[0], consts).lower()
                    skip = {m.group(1) for m in CTE_RE.finditer(sql)} | NOT_A_RELATION
                    for match in RELATION_RE.finditer(sql):
                        name = match.group(1)
                        if "." in name or name in skip:
                            continue
                        if sql[match.end():match.end() + 1] == "(":
                            continue  # a set-returning function, not a relation
                        found.setdefault(name, set()).add(f"{rel}:{node.lineno}")
    return found


@pytest.fixture(scope="module")
def chain_only_database():
    """A database made by `alembic upgrade head` and nothing else, through the runtime's own call.

    Both `DROP`s carry `WITH (FORCE)`, the way `tests/conftest.py` drops `tipbot_test`:
    a plain `DROP DATABASE` waits **unbounded** for the AccessExclusiveLock, so one
    backend left on this database — a connection the GC had not yet closed, an
    autovacuum worker, or the wreckage of an aborted session — turns the fixture's
    teardown into a hang. Under `--timeout-method=thread` that hang does not fail one
    test: the timeout aborts the whole session, and a twelve-minute run reports nothing.
    """
    try:
        from conftest import TEST_ADMIN_URL
    except ImportError:
        from tests.conftest import TEST_ADMIN_URL

    with psycopg.connect(TEST_ADMIN_URL, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {CHAIN_ONLY_DB} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {CHAIN_ONLY_DB}")
    try:
        Ledger._run_alembic(CHAIN_ONLY_URL)
        yield CHAIN_ONLY_URL
    finally:
        with psycopg.connect(TEST_ADMIN_URL, autocommit=True) as admin:
            admin.execute(f"DROP DATABASE IF EXISTS {CHAIN_ONLY_DB} WITH (FORCE)")


def _string_value(node) -> str | None:
    """The text of a string constant or of an f-string with its holes cut to `?`."""
    import ast

    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(
            value.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str)
            else "?"
            for value in node.values
        )
    return None


def test_a_test_database_is_never_dropped_without_force():
    """A bare `DROP DATABASE` waits **unbounded** for the AccessExclusiveLock: one
    backend left on that database — an un-GC'd connection, an autovacuum worker, the
    wreckage of an earlier aborted session — turns the drop into a hang, and under
    `--timeout-method=thread` a hang in a teardown does not fail one test, it aborts
    the run and reports nothing but a stack. That is how a full twelve-minute session
    died here: the chain-only teardown dropped the way `conftest.py` had stopped
    dropping in 2026. The set is every `tests/*.py`, not the two files someone
    remembered, and the count is asserted so a blind scan cannot pass."""
    import ast
    from pathlib import Path

    force_re = re.compile(r"DROP\s+DATABASE[^;]*?\bWITH\s*\(\s*FORCE\s*\)", re.I)
    drops, offenders = 0, []
    for path in sorted(Path(__file__).parent.glob("*.py")):
        source = path.read_text(encoding="utf-8-sig")
        for node in ast.walk(ast.parse(source)):
            # The call argument, not the file's prose: a docstring about a DROP is not one.
            if not isinstance(node, ast.Call) or not node.args:
                continue
            text = _string_value(node.args[0])
            if text is None or "DROP DATABASE" not in text.upper():
                continue
            drops += 1
            if not force_re.search(" ".join(text.split())):
                offenders.append(f"{path.name}:{node.lineno} {text.strip()[:70]!r}")
    assert drops >= 3, f"only {drops} DROP DATABASE statements were read — the scan is blind"
    assert not offenders, f"{offenders} can wait forever for a lock some other backend holds"


def _query(url, sql, args=()):
    with psycopg.connect(url) as conn:
        return [tuple(row) for row in conn.execute(sql, args).fetchall()]


def chain_relations(url) -> set[str]:
    return {row[0] for row in _query(url, """
        SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'
        UNION SELECT table_name FROM information_schema.views WHERE table_schema = 'public'
    """)}


def test_deposit_upgrade_rechecks_only_open_rows(chain_only_database):
    """Exercise a real 018 database, including a deposit with no known block."""
    from alembic.config import Config
    from sqlalchemy.exc import DBAPIError

    from alembic import command

    cfg = Config(os.path.join(_root(), "alembic.ini"))
    cfg.attributes["tippy.database_url"] = chain_only_database
    command.downgrade(cfg, "018")
    try:
        with psycopg.connect(chain_only_database) as conn:
            conn.execute("INSERT INTO last_block (id, block) VALUES (1, 999)")
            conn.execute("""
                INSERT INTO pending_deposits (tx_hash, sender, amount_micro, block, claimed)
                VALUES ('settled', 'one', 11, 20, 1), ('open', 'two', 22, 330, 0),
                       ('legacy', 'three', 33, NULL, 0)
            """)
        command.upgrade(cfg, "head")
        assert _query(chain_only_database, "SELECT block FROM last_block") == [(330,)]
        assert _query(chain_only_database, """
            SELECT tx_hash, claimed, verified, amount_micro FROM pending_deposits ORDER BY amount_micro
        """) == [("settled", 1, False, 11), ("open", 0, False, 22), ("legacy", 0, False, 33)]
        with pytest.raises(DBAPIError, match="Reconcile unverified deposits"):
            command.downgrade(cfg, "018")
        assert _query(chain_only_database, "SELECT COUNT(*) FROM pending_deposits WHERE verified") == [(0,)]
    finally:
        command.upgrade(cfg, "head")
        with psycopg.connect(chain_only_database) as conn:
            conn.execute("TRUNCATE pending_deposits, last_block")


def test_the_chain_alone_serves_every_relation_the_runtime_names(chain_only_database):
    """018 exists because this sentence was false, and nothing could see it.

    The chain never created `recurring_payments`, `x402_invoices`, `login_nonces`,
    `paymaster_usage`, `gas_drips`, `market_subsidies`, `notification_outbox`,
    `creator_tokens`, `creator_token_holders` or `creator_dividends` — subscriptions,
    the x402 paywall, the gasless allowance counter and revenue sharing had no table.
    Every process hid it by applying a second DDL string after the chain, so a fresh
    install (compose up on a new volume) was the only case that showed it, and the
    swallowed migration error showed even that only as a log line.
    """
    named = executed_relations()
    assert len(named) >= 30, (
        f"the extractor named {len(named)} relations — it stopped reading the code, "
        "and a green run here would mean nothing was measured")
    missing = sorted(set(named) - chain_relations(chain_only_database))
    assert not missing, (
        "alembic upgrade head alone does not create "
        + "; ".join(f"{t} (called from {', '.join(sorted(named[t])[:3])})" for t in missing)
        + " — there is no second DDL to apply after the chain anymore")


def test_the_chain_alone_holds_the_columns_indexes_and_checks_the_code_writes_to(
        chain_only_database):
    """Objects the deleted DDL string owned and the chain did not, verified present.

    A missing column is the same failure as a missing table and a different symptom:
    the INSERT raises on a running process instead of on a fresh install, so the
    deposit scanner had no block to record and no timestamp to order by only on the
    databases that had never had the string applied.
    """
    columns = {(r[0], r[1]) for r in _query(chain_only_database, """
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = 'public'
    """)}
    nullable = dict(_query(chain_only_database, """
        SELECT table_name || '.' || column_name, is_nullable FROM information_schema.columns
        WHERE table_schema = 'public' AND column_name = 'close_at'
          AND table_name IN ('bets', 'markets')
    """))
    indexes = {r[0] for r in _query(chain_only_database,
                                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")}
    checks = {r[0] for r in _query(chain_only_database, """
        SELECT conname FROM pg_constraint
        WHERE connamespace = to_regnamespace('public')::oid AND contype = 'c'
    """)}

    for table in ("users", "pending_deposits", "x402_payments", "recurring_payments",
                  "x402_invoices", "login_nonces", "paymaster_usage", "creator_tokens",
                  "creator_token_holders", "creator_dividends", "gas_drips",
                  "market_subsidies", "notification_outbox", "audit_logs", "idempotency_keys"):
        assert any(t == table for t, _ in columns), f"the chain creates no table {table}"
    for table, column in (("users", "smart_address"), ("users", "smart_deployed"),
                          ("users", "smart_created_at"), ("pending_deposits", "block"),
                          ("pending_deposits", "verified"), ("pending_deposits", "block_hash"),
                          ("pending_deposits", "orphaned"), ("pending_deposits", "ambiguous"),
                          ("pending_deposits", "created_at"), ("x402_payments", "pay_to")):
        assert (table, column) in columns, f"the chain creates no {table}.{column}"
    # 015 made the deadline mandatory; the DDL string still allowed a market with none,
    # which is the parked money 015 exists to prevent.
    assert nullable == {"bets.close_at": "NO", "markets.close_at": "NO"}, nullable
    for name in ("idx_bets_status", "idx_markets_status", "idx_pending_deposits_claimed",
                 "idx_recurring_payments_due", "idx_x402_invoices_credited"):
        assert name in indexes, f"the chain creates no index {name}"
    for name in ("chk_ai_usage_day_nn", "chk_ai_provider_fails_nn", "chk_idempotency_status"):
        assert name in checks, f"the chain creates no check {name}"


def test_one_unique_fact_has_one_index_name(chain_only_database):
    """The DDL string and the chain each declared these facts, under two names apiece.

    Two indexes on one column list are two objects to keep consistent, one of which the
    planner may ignore: `user_wallets` carried both the auto-named UNIQUE constraint and
    `uq_wallets_user_slot`, `create2_proxies` two expression indexes on `lower(proxy_address)`.
    """
    duplicated = _query(chain_only_database, r"""
        SELECT indrelid::regclass::text,
               regexp_replace(pg_get_indexdef(idx.indexrelid),
                              '^CREATE (UNIQUE )?INDEX \\S+ ON', 'INDEX ON') AS shape,
               count(*), string_agg(cls.relname, ', ' ORDER BY cls.relname) AS names
        FROM pg_index idx
        JOIN pg_class cls ON cls.oid = idx.indexrelid
        JOIN pg_class tab ON tab.oid = idx.indrelid
        JOIN pg_namespace ns ON ns.oid = tab.relnamespace
        WHERE ns.nspname = 'public' AND idx.indisunique
        GROUP BY 1, 2
        HAVING count(*) > 1
    """)
    assert not duplicated, "one unique fact has several names: " + "; ".join(
        f"{r[0]} -> {r[3]}" for r in duplicated)
    names = {r[0] for r in _query(chain_only_database,
                                  "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")}
    for gone in ("user_wallets_tg_id_slot_key", "idx_create2_proxies_addr",
                 "idx_pending_deposits_sender"):
        assert gone not in names, f"the duplicate index {gone} is back beside the chain's own name"


def test_the_status_domain_the_database_states_is_the_domain_the_ddl_states(chain_only_database):
    """`bets.status` names its vocabulary in its own CREATE TABLE, and now in the catalog.

    Until 018 the comment lived only in the DDL string, so a fresh database described
    nothing about the states the interface is held to when an operator inspected it.
    """
    ddl = {}
    versions = os.path.join(_root(), "alembic", "versions")
    for fname in sorted(os.listdir(versions)):
        if not fname.endswith(".py"):
            continue
        with open(os.path.join(versions, fname), encoding="utf-8-sig") as handle:
            text = handle.read()
        for table in ("bets", "markets"):
            block = re.search(rf"CREATE TABLE (?:IF NOT EXISTS )?{table} \(.*?^\s*\);",
                              text, re.S | re.M)
            if block:
                stated = re.search(
                    r"status\s+TEXT NOT NULL DEFAULT '\w+',?\s*--\s*([\w |]+)", block.group(0))
                if stated:
                    ddl[table] = {w.strip() for w in stated.group(1).split("|") if w.strip()}
    assert ddl == {"bets": {"open", "resolved", "cancelled"},
                   "markets": {"open", "resolved", "cancelled"}}, ddl

    for table, words in ddl.items():
        in_db = _query(chain_only_database,
                       "SELECT col_description(attrelid, attnum) FROM pg_attribute "
                       "WHERE attrelid = %s::regclass AND attname = 'status'", (table,))
        assert in_db and in_db[0][0], f"the database says nothing about {table}.status"
        assert {w.strip() for w in in_db[0][0].split("|") if w.strip()} == words, (table, in_db[0][0])


def test_the_chain_creates_no_table_the_runtime_never_reads(chain_only_database):
    """Dead schema is a promise the product cannot keep, at storage cost.

    `002` created treasury proposals, votes and transactions for a voting feature no
    handler, route or ledger method implements — the same shape as the deleted
    `CreditScorer`, whose `/credit` screen printed a limit nothing could lend against.
    """
    unread = chain_relations(chain_only_database) - set(executed_relations()) - MIGRATION_TABLES
    assert unread == DEAD_TABLES, (
        f"tables the chain creates and no executed SQL names: {sorted(unread)}; "
        f"recorded as dead: {sorted(DEAD_TABLES)}")


def test_no_second_schema_source_ships():
    """The chain is the only writer, so nothing may carry DDL beside it again.

    `bot/ledger/_schema.py` was deleted rather than kept "for safety": a second source
    that is applied unconditionally is a second source nobody diffs, which is exactly
    how the two came to disagree in both directions.
    """
    import ast

    assert not os.path.exists(os.path.join(_root(), "bot", "ledger", "_schema.py"))
    assert not hasattr(Ledger, "ensure_schema")
    assert "SCHEMA_DDL" not in dir(sys.modules["bot.ledger"])

    offenders: list[str] = []
    for pkg in RUNTIME_PKGS:
        for dirpath, _dirs, files in os.walk(os.path.join(_root(), pkg)):
            for fname in files:
                if not fname.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, encoding="utf-8-sig") as handle:
                    text = handle.read()
                for node in ast.walk(ast.parse(text)):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                            and "CREATE TABLE" in node.value.upper():
                        offenders.append(os.path.relpath(path, _root()).replace("\\", "/"))
                        break
    assert not offenders, (
        "DDL outside alembic/versions would be a second schema source: " + ", ".join(sorted(set(offenders))))


def test_the_chain_is_one_line_of_revisions_with_one_head():
    """`alembic upgrade head` has one answer only if the chain is one line.

    The chain is now the only writer of this database's schema and every process runs it
    at boot, so a second head, a revision id used twice or a `down_revision` naming a
    revision the tree does not have is not untidiness — it is `MultipleHeadDetected` or
    `RevisionIsNotRegistered` on every start, in production, and there is no longer a DDL
    string behind it to make the process look healthy. Nothing but this gate reads the
    graph: 018 joined the chain while the files were already fourteen months old.
    """
    versions = os.path.join(_root(), "alembic", "versions")
    files = sorted(f for f in os.listdir(versions) if f.endswith(".py"))
    assert len(files) >= 18, "the chain read fewer revisions than the directory holds"

    declared: dict[str, str] = {}
    parents: dict[str, list[str]] = {}
    for fname in files:
        with open(os.path.join(versions, fname), encoding="utf-8-sig") as handle:
            text = handle.read()
        rev = re.search(r'^revision(?::\s*str)?\s*=\s*["\']([^"\']+)["\']', text, re.M)
        assert rev, f"{fname} declares no revision id — alembic cannot register it"
        assert rev.group(1) not in declared, (
            f"revision id {rev.group(1)} is declared by both {declared.get(rev.group(1))} "
            f"and {fname}; the second file silently replaces the first")
        declared[rev.group(1)] = fname
        down = re.search(r"^down_revision[^=\n]*=\s*(.+)$", text, re.M)
        parents[rev.group(1)] = re.findall(r'["\']([^"\']+)["\']', down.group(1)) if down else []

    unknown = sorted(f"{rev} -> {p} ({declared[rev]})"
                     for rev, ps in parents.items() for p in ps if p not in declared)
    assert not unknown, "a revision continues one the tree does not have: " + "; ".join(unknown)

    merged = sorted(rev for rev, ps in parents.items() if len(ps) > 1)
    assert not merged, (
        f"{', '.join(merged)} merges two revisions: without a head to upgrade to, "
        "`upgrade head` refuses and every process fails at boot")

    child_count: dict[str, list[str]] = {}
    for rev, ps in parents.items():
        for parent in ps:
            child_count.setdefault(parent, []).append(rev)
    branches = sorted(f"{parent} is continued by {children}"
                      for parent, children in child_count.items() if len(children) > 1)
    assert not branches, "the chain forks, so it has more than one head: " + "; ".join(branches)

    heads = sorted(rev for rev in declared if rev not in child_count)
    assert len(heads) == 1, f"`upgrade head` has {len(heads)} answers: {', '.join(heads)}"

    walked: set[str] = set()
    cursor: str | None = heads[0]
    while cursor is not None and cursor not in walked:
        walked.add(cursor)
        cursor = parents[cursor][0] if parents[cursor] else None
    assert walked == set(declared), (
        "revisions no upgrade path reaches, so their DDL never runs: "
        + ", ".join(sorted(set(declared) - walked)))


def test_a_failing_migration_stops_the_process(monkeypatch):
    """A database whose schema is unknown is not a database to move USDC in.

    `_run_alembic()` used to log and swallow every failure because the DDL string ran
    afterwards and made the process look healthy; with the string gone, a swallowed
    error means serving money on a schema the chain never asked for.
    """
    from alembic import command

    def boom(cfg, target):
        raise psycopg.errors.SyntaxError("no such column")

    monkeypatch.setattr(command, "upgrade", boom)
    with pytest.raises(psycopg.errors.SyntaxError):
        Ledger._run_alembic(TEST_DB_URL, retries=3, delay=0)
    # The same failure through the real constructor: no process starts on a schema
    # the chain refused to describe.
    with pytest.raises(psycopg.errors.SyntaxError):
        Ledger(TEST_DB_URL)


def test_schema_contention_is_retried_and_a_stuck_lock_is_loud(monkeypatch):
    """Boot contention is real (the bot, web and agent all migrate) and is not an error.

    `env.py` sets `lock_timeout` so the loser of the advisory lock raises instead of
    hanging; that has to be retried, and a lock that never clears has to end in a
    refusal rather than a silent pass.
    """
    from alembic import command

    calls = []

    def contends_then_works(cfg, target):
        calls.append(1)
        if len(calls) < 3:
            raise psycopg.errors.LockNotAvailable("another backend holds the lock")

    monkeypatch.setattr(command, "upgrade", contends_then_works)
    Ledger._run_alembic(TEST_DB_URL, retries=5, delay=0)
    assert len(calls) == 3, calls

    calls.clear()

    def never_clears(cfg, target):
        calls.append(1)
        raise psycopg.errors.LockNotAvailable("the schema lock stayed held")

    monkeypatch.setattr(command, "upgrade", never_clears)
    with pytest.raises(RuntimeError, match="stayed locked"):
        Ledger._run_alembic(TEST_DB_URL, retries=2, delay=0)
    assert len(calls) == 2, calls


@pytest.mark.parametrize(("exc", "contention"), [
    (psycopg.errors.LockNotAvailable, True),
    (psycopg.errors.DeadlockDetected, True),
    (psycopg.errors.OperationalError, True),
    (psycopg.errors.InterfaceError, True),
    (psycopg.errors.SyntaxError, False),
    (psycopg.errors.UndefinedTable, False),
    (psycopg.errors.NotNullViolation, False),
    (RuntimeError, False),
])
def test_only_contention_and_an_unreachable_server_are_worth_another_attempt(exc, contention):
    """Retrying a broken migration would boot a process on a schema it never asked for.

    The decision is read off the innermost cause, because alembic wraps SQLAlchemy which
    wraps psycopg: the Postgres state arrives three objects down.
    """
    assert Ledger._is_transient(exc("x")) is contention
    wrapped = RuntimeError("Migration failed")
    wrapped.__cause__ = exc("original")
    assert Ledger._is_transient(wrapped) is contention


# ---------- concurrency safety ----------

def test_concurrent_buy_shares_no_insolvency(ledger):
    """Two processes buying shares on the same market must not create
    insolvency.  With SELECT FOR UPDATE the second transaction blocks
    until the first commits, so escrow always equals the total spent."""
    import threading

    fund(ledger, ALICE, 100_000_000)
    fund(ledger, BOB, 100_000_000)
    fund(ledger, CAROL, 100_000_000)

    market_id = ledger.create_market(ALICE, "Test race?", ["Yes", "No"], 50_000_000)
    assert isinstance(market_id, int)

    results = {}
    errors = {}

    def buy(user_id, spend, label):
        try:
            conn = Ledger(TEST_DB_URL)
            ok, info = conn.buy_shares(market_id, user_id, 0, spend)
            results[label] = (ok, info)
            conn.close()
        except Exception as e:
            errors[label] = e

    t1 = threading.Thread(target=buy, args=(BOB, 20_000_000, "bob"))
    t2 = threading.Thread(target=buy, args=(CAROL, 30_000_000, "carol"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, f"thread errors: {errors}"
    assert results["bob"][0] == "ok"
    assert results["carol"][0] == "ok"

    m = ledger.get_market(market_id)
    escrow = int(m["escrow_micro"])
    # subsidy (50M) + bob (20M) + carol (30M) = 100M
    assert escrow == 100_000_000, f"escrow={escrow}, expected 100000000"

    q = ledger.market_quantities(market_id)
    total_shares = q[0]
    # LMSR gives more shares per dollar at low prices; the key invariant
    # is that escrow == subsidy + total spent (no insolvency), checked above.
    assert total_shares > 0, f"shares={total_shares}, expected > 0"

    # Funding theorem: escrow >= max shares for any option
    assert escrow >= total_shares


RACE_ADDR = "0x" + "ab" * 20


def _run_parallel(fns):
    """Run each callable in its own thread over its own Ledger connection.

    Real cross-process races are reproduced here: worker connections are
    separate sessions, so only Postgres atomicity (guarded UPDATE, unique
    keys, row locks) can keep the money correct — the in-process RLock of
    the fixture's ledger coordinates nothing between them.
    """
    import threading

    results, errors = {}, {}

    def wrap(i, fn):
        try:
            results[i] = fn()
        except Exception as e:  # noqa: BLE001 — the test turns it into evidence
            errors[i] = e

    threads = [threading.Thread(target=wrap, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    return results, errors


def test_concurrent_withdraw_staging_leaves_one_prompt(ledger):
    """Separate sessions must agree which prompt can still be confirmed."""
    from threading import Barrier

    sessions = [Ledger(TEST_DB_URL) for _ in range(4)]
    ready = Barrier(len(sessions), timeout=10)

    def stage(session, amount):
        ready.wait()
        return session.stage_withdraw(ALICE, RACE_ADDR, amount, 0)

    try:
        tokens, errors = _run_parallel([
            lambda i=i, db=db: stage(db, (i + 1) * 1_000_000) for i, db in enumerate(sessions)
        ])
    finally:
        for db in sessions:
            db.close()
    assert not errors and len(tokens) == len(sessions)
    live = [(i, row) for i, token in tokens.items() if (row := ledger.take_withdraw(ALICE, token))]
    assert len(live) == 1
    index, row = live[0]
    assert row["amount_micro"] == (index + 1) * 1_000_000
    assert ledger.withdraw_queue() == []


def test_concurrent_withdraws_cannot_overdraft(ledger):
    """Twelve bot processes race to withdraw 60 USDC from a 100 USDC balance.

    The guarded `UPDATE ... WHERE balance >= total` must let exactly one
    debit through; the rest re-read the committed row after the lock wait
    and report 'balance'. Anything else is money creation or a stuck lock.
    """
    fund(ledger, ALICE, 100_000_000)
    # No open read transaction on the main connection: the worker
    # constructors run DDL (ACCESS EXCLUSIVE) and would wait on it.
    ledger._conn.rollback()
    conns = [Ledger(TEST_DB_URL) for _ in range(12)]
    try:
        results, errors = _run_parallel(
            [lambda c=c: c.reserve_withdraw(ALICE, RACE_ADDR, 60_000_000, 0) for c in conns]
        )
    finally:
        for c in conns:
            c.close()

    assert not errors, f"thread errors: {errors}"
    outcomes = [results[i] for i in range(len(conns))]
    won = [(wd_id, reason) for wd_id, reason in outcomes if wd_id is not None]
    assert len(won) == 1, f"expected exactly one winner, got {outcomes}"
    assert [reason for wd_id, reason in outcomes if wd_id is None] == ["balance"] * 11
    assert ledger.balance(ALICE) == Decimal("40.000000")
    rows = ledger._conn.execute(
        "SELECT amount FROM tx_log WHERE kind = 'withdraw'"
    ).fetchall()
    assert [int(r["amount"]) for r in rows] == [60_000_000]


def test_concurrent_duplicate_bet_charges_once(ledger):
    """Twelve requests carrying the SAME Idempotency-Key race on one bet.

    The key row is inserted inside the money transaction, so duplicates
    serialize on the primary key: one stake lands, eleven calls raise
    IdempotencyDuplicate, and the pot holds a single 10 USDC position.
    """
    from bot.ledger import IdempotencyDuplicate

    fund(ledger, ALICE, 100_000_000)
    bet_id = ledger.create_bet(CAROL, "Race?", ["A", "B"], close_at=int(time.time()) + 3600)
    ledger._conn.rollback()
    key = "a" * 64
    conns = [Ledger(TEST_DB_URL) for _ in range(12)]
    try:
        results, errors = _run_parallel(
            [lambda c=c: c.place_bet(bet_id, ALICE, 0, 10_000_000, idem=(key, ALICE)) for c in conns]
        )
    finally:
        for c in conns:
            c.close()

    assert list(results.values()) == ["ok"], f"results={results}, errors={errors}"
    assert len(errors) == 11, errors
    assert all(isinstance(e, IdempotencyDuplicate) for e in errors.values()), errors
    assert ledger.balance(ALICE) == Decimal("90.000000")
    positions = ledger.bet_positions(bet_id)
    assert sum(int(p["amount"]) for p in positions) == 10_000_000


def test_concurrent_bets_with_distinct_keys_never_overdraft(ledger):
    """Twelve distinct-key bets of 10 USDC against a 100 USDC balance.

    Ten must land and two must be refused for funds — never eleven debits,
    and never a negative balance, however the row locks interleave.
    """
    fund(ledger, ALICE, 100_000_000)
    bet_id = ledger.create_bet(CAROL, "Race?", ["A", "B"], close_at=int(time.time()) + 3600)
    ledger._conn.rollback()
    conns = [Ledger(TEST_DB_URL) for _ in range(12)]
    try:
        results, errors = _run_parallel(
            [
                lambda i=i, c=c: c.place_bet(
                    bet_id, ALICE, i % 2, 10_000_000, idem=(f"{i:064d}", ALICE)
                )
                for i, c in enumerate(conns)
            ]
        )
    finally:
        for c in conns:
            c.close()

    assert not errors, f"thread errors: {errors}"
    outcomes = sorted(results.values())
    assert outcomes == ["balance"] * 2 + ["ok"] * 10, outcomes
    assert ledger.balance(ALICE) == 0
    positions = ledger.bet_positions(bet_id)
    assert sum(int(p["amount"]) for p in positions) == 100_000_000


def test_concurrent_refund_of_one_withdraw_credits_once(ledger):
    """Two reconciliation paths racing to refund the same withdrawal.

    The guarded update of a pending row with the observed hash is the
    gate: exactly one caller wins the flip and credits; the loser must not
    pay a second time. Without it a crash-sweep overlap doubles the money.
    """
    fund(ledger, ALICE, 10_000_000)
    wd_id, reason = ledger.reserve_withdraw(ALICE, RACE_ADDR, 5_000_000, 50_000)
    assert wd_id is not None and reason == ""
    assert ledger.balance(ALICE) == Decimal("4.950000")
    assert ledger.claim_withdraw_batch([wd_id]) == [wd_id]
    ledger._conn.rollback()
    conns = [Ledger(TEST_DB_URL) for _ in range(4)]
    try:
        results, errors = _run_parallel(
            [lambda c=c: c.refund_withdraw(wd_id, ALICE, 5_050_000) for c in conns]
        )
    finally:
        for c in conns:
            c.close()

    assert not errors, f"thread errors: {errors}"
    assert sorted(results.values()) == [False, False, False, True]
    assert ledger.balance(ALICE) == Decimal("10.000000")
    refunds = ledger._conn.execute(
        "SELECT amount FROM tx_log WHERE kind = 'withdraw_refund'"
    ).fetchall()
    assert [int(r["amount"]) for r in refunds] == [5_050_000]


# ---------- P2: Smart Wallet ----------

def test_smart_wallet_lifecycle(ledger):
    fund(ledger, ALICE, 10_000_000)
    assert not ledger.has_smart_wallet(ALICE)
    assert ledger.get_smart_wallet(ALICE) is None

    addr = "0x" + "ab" * 20
    ledger.set_smart_wallet(ALICE, addr)
    assert ledger.has_smart_wallet(ALICE)
    row = ledger.get_smart_wallet(ALICE)
    assert row["smart_address"].lower() == addr.lower()
    assert row["smart_deployed"] is True
    assert row["smart_created_at"] is not None

    # mark_smart_wallet_deployed is idempotent
    ledger.mark_smart_wallet_deployed(ALICE)
    assert ledger.get_smart_wallet(ALICE)["smart_deployed"] is True

    # another user still has no smart wallet
    assert not ledger.has_smart_wallet(BOB)


def test_smart_wallet_deployed_flag(ledger):
    fund(ledger, ALICE, 5_000_000)
    assert not ledger.has_smart_wallet(ALICE)

    addr = "0x" + "cd" * 20
    ledger.set_smart_wallet(ALICE, addr)
    assert ledger.get_smart_wallet(ALICE)["smart_deployed"] is True


LEDGER_CALL_RE = re.compile(r"(?:_ledger|ledger|async_ledger|led)\.([a-zA-Z_][a-zA-Z0-9_]*)\(")


def test_every_ledger_call_site_resolves_on_the_real_class():
    """`bot/credit.py` called five Ledger methods that were never written, so
    `/credit` answered every user with an AttributeError — and its own test was
    green because it handed the scorer a dict of its own invention. A call site
    is checked against the class here, so a ledger API that does not exist cannot
    be merged, and no test can invent one."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    real = {name for name in dir(Ledger) if not name.startswith("__")}

    unresolved: dict[str, list[str]] = {}
    for pkg in ("bot", "web", "agent", "deploy", "scripts"):
        for dirpath, _dirs, files in os.walk(os.path.join(root, pkg)):
            for fname in files:
                if not fname.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, encoding="utf-8") as handle:
                    for name in LEDGER_CALL_RE.findall(handle.read()):
                        if name not in real:
                            rel = os.path.relpath(path, root).replace("\\", "/")
                            unresolved.setdefault(name, []).append(rel)

    assert not unresolved, (
        f"Ledger has no {sorted(unresolved)} — "
        + "; ".join(f"{m}() called from {', '.join(set(sites))}" for m, sites in sorted(unresolved.items()))
    )


def _money_verdict_methods() -> set[str]:
    """Public Ledger methods that both write a `tx_log` row and answer with a
    bool — the shape whose return value IS the fact 'the money moved'."""
    import ast

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    names: set[str] = set()
    for dirpath, _dirs, files in os.walk(os.path.join(root, "bot", "ledger")):
        for fname in files:
            if not fname.endswith(".py"):
                continue
            path = os.path.join(dirpath, fname)
            with open(path, encoding="utf-8-sig") as handle:
                text = handle.read()
            for fn in ast.walk(ast.parse(text)):
                if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                if fn.name.startswith("_"):
                    continue
                source = ast.get_source_segment(text, fn) or ""
                if "INSERT INTO tx_log" not in source:
                    continue
                answers_bool = (isinstance(fn.returns, ast.Name) and fn.returns.id == "bool") or any(
                    isinstance(r, ast.Return)
                    and isinstance(r.value, ast.Constant)
                    and isinstance(r.value.value, bool)
                    for r in ast.walk(fn)
                )
                if answers_bool:
                    names.add(fn.name)
    return names


def test_no_verdict_of_a_money_writing_ledger_call_is_thrown_away():
    """`transfer()` answers False when the payer cannot cover the amount, and the
    recurring executor called it as a statement and then recorded the payment as
    executed — a subscription that silently never paid, and a recipient who was
    never credited. The same discard on `refund_withdraw()` made the withdraw
    sweep log 'refunding' for a row that was already terminal and had not been
    credited at all. The set of such methods is read off the ledger package, so a
    money primitive written tomorrow is covered without anyone adding its name."""
    import ast

    names = _money_verdict_methods()
    assert names, "no money-writing Ledger method answers with a bool — this gate stopped measuring"
    assert names <= {n for n in dir(Ledger) if not n.startswith("__")}, (
        f"{sorted(names - set(dir(Ledger)))} are not on the real Ledger")

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    offenders: list[str] = []
    for pkg in ("bot", "web", "agent", "deploy", "scripts"):
        for dirpath, _dirs, files in os.walk(os.path.join(root, pkg)):
            for fname in files:
                if not fname.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fname)
                with open(path, encoding="utf-8-sig") as handle:
                    text = handle.read()
                for node in ast.walk(ast.parse(text)):
                    if not isinstance(node, ast.Expr):
                        continue
                    call = node.value
                    if isinstance(call, ast.Await):
                        call = call.value
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and call.func.attr in names):
                        rel = os.path.relpath(path, root).replace("\\", "/")
                        offenders.append(f"{rel}:{node.lineno} discards {call.func.attr}()")

    assert not offenders, "a bool verdict about money was read as a statement of fact:\n" + "\n".join(sorted(offenders))


def test_the_first_ledger_connection_carries_the_bound_later_ones_do():
    """One connection, one bound — for its whole life.

    `_connect()` set `statement_timeout` while `__init__` opened its connection
    directly, so the statement a process actually runs on from boot — the one it
    never replaces — was the single connection in the tree with no bound at all.
    A query waiting on a row lock then pinned `self._lock` forever, froze every
    money path in the process, and stopped `/api/health` answering inside the
    watchdog's probe budget, which reads as a dead origin rather than a slow
    database. Postgres reports the setting in milliseconds.
    """
    from bot.ledger._conn import ReconnectingConn

    conn = ReconnectingConn(TEST_DB_URL)
    try:
        def _timeout_ms() -> str:
            return conn.execute(
                "SELECT setting FROM pg_settings WHERE name = 'statement_timeout'"
            ).fetchone()["setting"]

        first = _timeout_ms()
        assert first == "10000", (
            f"a brand-new ledger connection opened with statement_timeout={first}ms; "
            "an unbounded statement holds the ledger lock for the life of the process"
        )
        conn._conn.close()
        conn._ensure()
        assert _timeout_ms() == first, (
            "the first connection and a reconnect are the same code path: two bounds "
            "written twice are two numbers waiting to disagree"
        )
    finally:
        conn.close()

def test_withdraw_hash_binding_races_timeout_across_connections(ledger):
    """The hash binder or the no-hash timeout wins, never both."""
    fund(ledger, ALICE, 10_000_000)
    wd_id, _ = ledger.reserve_withdraw(ALICE, RACE_ADDR, 5_000_000, 50_000)
    assert ledger.claim_withdraw_batch([wd_id]) == [wd_id]
    tx_hash = "0x" + "a1" * 32
    peer = Ledger(TEST_DB_URL)
    try:
        results, errors = _run_parallel([
            lambda: ledger.set_withdraw_pending_hash(wd_id, tx_hash),
            lambda: peer.refund_withdraw(wd_id, ALICE, 5_050_000),
        ])
        if results[1]:
            assert isinstance(errors.get(0), RuntimeError)
            assert ledger.balance(ALICE) == Decimal("10")
            assert not ledger.pending_withdraws()
        else:
            assert not errors
            assert ledger.pending_withdraws()[0]["tx_hash"] == tx_hash
            assert ledger.balance(ALICE) == Decimal("4.95")
        assert ledger.total_liabilities() == 10_000_000
    finally:
        peer.close()


def test_withdraw_batch_binding_is_all_or_nothing(ledger):
    fund(ledger, ALICE, 12_000_000)
    ids = [ledger.reserve_withdraw(ALICE, RACE_ADDR, 5_000_000, 50_000)[0] for _ in range(2)]
    assert set(ledger.claim_withdraw_batch(ids)) == set(ids)
    assert ledger.refund_withdraw(ids[1], ALICE, 5_050_000)
    tx_hash = "0x" + "a2" * 32
    with pytest.raises(RuntimeError, match="claim changed"):
        ledger.set_withdraw_batch_hash(ids, tx_hash)
    assert ledger.pending_withdraws()[0]["tx_hash"] is None
    ledger.set_withdraw_pending_hash(ids[0], tx_hash)
    assert not ledger.refund_withdraw(ids[0], ALICE, 5_050_000)
    with pytest.raises(RuntimeError, match="claim changed"):
        ledger.set_withdraw_pending_hash(ids[0], "0x" + "ff" * 32)
    assert ledger.pending_withdraws()[0]["tx_hash"] == tx_hash
    assert ledger.total_liabilities() == 12_000_000
