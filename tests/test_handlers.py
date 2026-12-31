"""Handler-level tests: commands, inline bet flow, reactions.

Commands are invoked directly (not through the aiogram router) with mocked
message/bot objects; signatures use real local crypto (eth_account).
"""

import ast
import asyncio
import re
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from aiogram.filters import CommandObject
from aiogram.types import ReactionTypeEmoji
from conftest import close_bet
from eth_account import Account
from eth_account.messages import encode_defunct

from bot import handlers
from bot.handlers import (
    _bet_card,
    _edit_menu,
    _history_text,
    _index_message,
    _notify_bet_cancelled,
    _notify_bet_result,
    _notify_tip_received,
    _parse_deadline,
    _to_micro,
    cb_bet_amount,
    cb_bet_place,
    cb_market,
    cb_menu,
    cb_res,
    cb_settings,
    cb_tip_pick,
    cb_withdraw_confirm,
    cmd_balance,
    cmd_bet,
    cmd_bets,
    cmd_broadcast,
    cmd_cancel,
    cmd_claim,
    cmd_confirm,
    cmd_deposit,
    cmd_donate,
    cmd_export,
    cmd_history,
    cmd_import,
    cmd_link,
    cmd_menu,
    cmd_mybets,
    cmd_paywall,
    cmd_rain,
    cmd_resolve,
    cmd_settings,
    cmd_start,
    cmd_stats,
    cmd_tip,
    cmd_top,
    cmd_wallet,
    cmd_withdraw,
    on_menu,
    on_reaction,
)

ALICE, BOB = 2001, 2002
ACC = Account.from_key("0x" + "22" * 32)
ACC2 = Account.from_key("0x" + "33" * 32)


# ---------- mocks ----------


class User:
    def __init__(self, id, username=None, is_bot=False):
        self.id = id
        self.username = username
        self.is_bot = is_bot


class Chat:
    def __init__(self, id=-1000, members=(), type="private"):
        self.id = id
        self.members = list(members)
        self.type = type

    async def get_members(self, limit=200):
        for m in self.members[:limit]:
            yield m


class Bot:
    def __init__(self):
        self.sent = []
        self.username = "base_tipbot"

    async def send_message(self, chat_id, text=None, **kw):
        self.sent.append((chat_id, text))

    async def get_me(self):
        return SimpleNamespace(username=self.username)


class Message:
    def __init__(self, text="", from_id=ALICE, username="alice", bot=None, chat=None, reply_to=None, message_id=1):
        self.text = text
        self.from_user = User(from_id, username)
        self.bot = bot or Bot()
        self.chat = chat or Chat()
        self.reply_to_message = reply_to
        self.message_id = message_id
        self.answers = []
        self.photos = []

    async def answer(self, text=None, reply_markup=None, **kw):
        self.answers.append((text, reply_markup))

    async def answer_photo(self, photo, caption=None, reply_markup=None, **kw):
        self.photos.append((photo, caption, reply_markup))


class ChannelBot(Bot):
    """Bot mock with Telegram channel APIs for /paywall channel tests."""

    def __init__(self, bot_id=123456, members=None, title="Paid Channel"):
        super().__init__()
        self.id = bot_id
        self.title = title
        self.members = members or {}  # tg_id -> status
        self.invites = []
        self.chat_calls = []  # chat_ids get_chat was asked about

    async def get_chat_member(self, chat_id, user_id):
        status = self.members.get(user_id, "left")
        return SimpleNamespace(status=status)

    async def get_chat(self, chat_id):
        self.chat_calls.append(chat_id)
        if isinstance(chat_id, int):
            cid = chat_id
        else:
            s = str(chat_id)
            cid = int(s) if s.lstrip("-").isdigit() else CHANNEL_ID
        return SimpleNamespace(id=cid, title=self.title, username="paid_channel")

    async def create_chat_invite_link(self, chat_id, member_limit=None, expire_date=None):
        link = f"https://t.me/+INVITE{len(self.invites)}"
        self.invites.append((chat_id, member_limit, expire_date))
        return SimpleNamespace(invite_link=link)


class AnswerRecorder:
    def __init__(self, bot=None):
        self.text = None
        self.markup = None
        self.caption = None
        self.bot = bot or Bot()

    async def edit_text(self, text, reply_markup=None, **kw):
        self.text = text
        self.markup = reply_markup

    async def edit_caption(self, caption=None, reply_markup=None, **kw):
        self.caption = caption
        self.markup = reply_markup


class Callback:
    def __init__(self, data, from_id, bot=None):
        self.data = data
        self.from_user = User(from_id)
        self.message = AnswerRecorder(bot)
        self.message.chat = Chat()
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


def run(coro):
    return asyncio.run(coro)


def statements_used(ledger, coro_factory):
    """(result, the SQL statements that run issued).

    A list renderer that reads one row per item and one that reads them in bulk
    answer with byte-identical text, so the count is the only thing that can
    tell them apart. The spy is installed and removed by hand instead of through
    monkeypatch: monkeypatch.undo() would also tear down the `ledger` fixture's
    rebinding of every module-level singleton, and the handler would then run
    against whatever DATABASE_URL points at — a developer's live database, not
    tipbot_test.
    """
    seen = []
    real = ledger._conn.execute

    def spy(query, *args, **kwargs):
        seen.append(query)
        return real(query, *args, **kwargs)

    ledger._conn.execute = spy
    try:
        out = run(coro_factory())
    finally:
        del ledger._conn.execute
    return out, seen


# ---------- parsing ----------


@pytest.mark.parametrize("s,days", [("24h", 1), ("7d", 7), ("1h", 0), ("48h", 2), ("120h", 5)])
def test_parse_deadline(s, days):
    assert _parse_deadline(s) >= days * 86400


def test_parse_deadline_invalid():
    assert _parse_deadline("abc") is None
    assert _parse_deadline("24") is None
    assert _parse_deadline("1000h") is None


def test_to_micro_rounding_ceiling():
    assert _to_micro(Decimal("1.000001")) == 1_000_001
    assert _to_micro(Decimal("1.000000")) == 1_000_000
    assert _to_micro(Decimal("0.000001")) == 1


# ---------- start / menu ----------


def test_cmd_start_help(ledger):
    m = Message("/start")
    run(cmd_start(m, CommandObject(command="start", args=None)))
    assert m.answers and "Tippy" in m.answers[0][0]
    assert ledger.user_exists(ALICE)

    from bot import config, fees, i18n

    for lang in i18n.LANGS:
        text = i18n.help_text(lang)
        assert "////" not in text
        for emoji, amount in config.REACTION_TIPS.items():
            assert f"{emoji} {fees.usdc_label(amount)}" in text


def test_cmd_start_donate_landing(ledger, monkeypatch):
    ledger.ensure_user(BOB, "bob")

    async def fake_qr(data):
        return b"\x89PNG"

    monkeypatch.setattr(handlers._common, "_qr_bytes", fake_qr)
    m = Message("/start", from_id=ALICE, username="alice")
    run(cmd_start(m, CommandObject(command="start", args="donate_2002")))
    assert m.photos, "expected a photo with QR"
    caption = m.photos[0][1]
    assert "bob" in caption


def test_cmd_start_non_donate_args(ledger):
    m = Message("/start", from_id=ALICE)
    run(cmd_start(m, CommandObject(command="start", args="garbage")))
    assert "Tippy" in m.answers[0][0]


def test_cmd_start_market_deep_link(ledger):
    bid = ledger.create_bet(ALICE, "Кто победит?", ["А", "Б"])
    ledger.credit(ALICE, 1_000_000, "deposit")
    ledger.place_bet(ALICE, bid, 0, 100_000)
    m = Message("/start", from_id=BOB, username="bob")
    run(cmd_start(m, CommandObject(command="start", args=f"bet_{bid}")))
    assert any("Кто победит?" in a[0] for a in m.answers)
    kb = m.answers[0][1]
    assert kb is not None
    data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert f"betq:{bid}:0" in data


def test_cmd_start_market_deep_link_unknown(ledger):
    m = Message("/start", from_id=BOB, username="bob")
    run(cmd_start(m, CommandObject(command="start", args="bet_999999")))
    assert "не найден" in m.answers[0][0]


def test_cmd_start_paywall_deep_link_and_buy(ledger):
    ledger.ensure_user(BOB, "bob")
    ledger.credit(ALICE, 10_000_000, "deposit")
    item_id = ledger.create_paywall(BOB, "Альфа-сигнал", 1_000_000, "секретный контент")
    m = Message("/start", from_id=ALICE, username="alice")
    run(cmd_start(m, CommandObject(command="start", args=f"paywall_{item_id}")))
    text, kb = m.answers[0]
    assert "Альфа-сигнал" in text
    assert "1 USDC" in text
    data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert f"paywall_buy:{item_id}" in data
    # one-tap purchase via the callback button
    cb = Callback(f"paywall_buy:{item_id}", ALICE)
    run(handlers.cb_paywall_buy(cb))
    assert "секретный контент" in cb.message.text
    assert ledger.user_view(ALICE)["balance_micro"] == 9_000_000
    # already bought -> content shown again
    cb2 = Callback(f"paywall_buy:{item_id}", ALICE)
    run(handlers.cb_paywall_buy(cb2))
    assert "Уже куплено" in cb2.message.text
    # unknown item
    cb3 = Callback("paywall_buy:999", ALICE)
    run(handlers.cb_paywall_buy(cb3))
    assert "не найден" in cb3.message.text


def test_cmd_start_greeting_shows_balance(ledger):
    ledger.credit(ALICE, 5_000_000, "deposit")
    m = Message("/start", from_id=ALICE, username="alice")
    run(cmd_start(m, CommandObject(command="start", args=None)))
    assert "Привет" in m.answers[0][0]
    assert "5" in m.answers[0][0]


def test_cmd_menu_shows_keyboard(ledger):
    ledger.credit(ALICE, 5_000_000, "deposit")
    m = Message("/menu", from_id=ALICE)
    run(cmd_menu(m))
    assert "Баланс" in m.answers[0][0]
    assert m.answers[0][1] is not None  # menu keyboard attached


def test_menu_callbacks(ledger):
    for data in ("bal", "dep", "top", "hist", "bets", "donate", "stats"):
        cb = Callback(data, ALICE)
        run(handlers.on_menu(cb))
        assert cb.message.text is not None or cb.message.caption is not None


# ---------- wallet commands ----------


def test_cmd_balance(ledger):
    ledger.credit(ALICE, 5_000_000, "deposit")
    m = Message("/balance")
    run(cmd_balance(m))
    assert "5" in m.answers[0][0] and "USDC" in m.answers[0][0]


def test_cmd_deposit(ledger, monkeypatch):
    monkeypatch.setattr(handlers.base, "hot_wallet", lambda: "0x" + "ab" * 20)
    m = Message("/deposit")
    run(cmd_deposit(m))
    assert m.photos and "0x" in m.photos[0][1]

    from unittest.mock import AsyncMock

    from bot import create2

    proxy = "0x" + "bc" * 20
    monkeypatch.setattr(create2, "is_create2_enabled", lambda: True)
    monkeypatch.setattr(create2, "verified_proxy", lambda _: proxy)
    monkeypatch.setattr(create2, "deploy_proxy", AsyncMock(return_value=None))
    assert "0x" not in run(handlers._deposit_text(ALICE))
    failed = Message("/deposit")
    run(cmd_deposit(failed))
    assert not failed.photos and "0x" not in failed.answers[0][0]
    assert ledger.create2_proxy_of(ALICE) is None
    monkeypatch.setattr(create2, "deploy_proxy", AsyncMock(return_value=proxy))
    success = Message("/deposit")
    run(cmd_deposit(success))
    assert proxy in success.photos[0][1]
    assert proxy in run(handlers._deposit_text(ALICE))
    group = Callback("dep", ALICE)
    group.message.chat = Chat(type="group")
    run(handlers.on_menu(group))
    assert group.answers[0][1] and group.message.text is None


def test_cmd_donate_shows_link(ledger):
    m = Message("/donate")
    run(cmd_donate(m))
    assert f"donate_{ALICE}" in m.answers[0][0]


def test_cmd_claim_bad_format(ledger, monkeypatch):
    m = Message("/claim notahash")
    run(cmd_claim(m))
    assert "Формат" in m.answers[0][0]

    # The token ID from /createtoken is also a valid /claim argument.
    from unittest.mock import AsyncMock

    from bot.handlers import _common as common

    token = SimpleNamespace(token_id="ct_2001_1234567890")
    create = AsyncMock(return_value=token)
    claim = AsyncMock(return_value=0)
    monkeypatch.setattr(common.creator_tokens, "create_token", create)
    monkeypatch.setattr(common.creator_tokens, "claim_dividends", claim)
    run(handlers.cmd_create_token(Message('/createtoken "My Token" MTK 1000000 0.10')))
    create.assert_awaited_once_with(creator_tg_id=ALICE, name="My Token", symbol="MTK",
                                    total_supply=1_000_000, initial_price_micro=100_000)
    run(cmd_claim(Message(f"/claim {token.token_id}")))
    claim.assert_awaited_once_with(token.token_id, ALICE)


def test_cmd_claim_ok(ledger, monkeypatch):
    async def _cutoff():
        return 999_999_999

    monkeypatch.setattr(handlers.base, "deposit_cutoff", _cutoff)
    ledger.record_pending("0x" + "1" * 64, ACC.address, 5_000_000, block=100, cutoff=490)
    nonce = ledger.new_link_nonce(ALICE, ACC.address)
    ledger.confirm_link(ALICE, ACC.address, nonce)
    m = Message("/claim 0x" + "1" * 64)
    run(cmd_claim(m))
    assert "Депозит зачислен" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("5.000000")


def test_cmd_claim_other_users_deposit_rejected(ledger, monkeypatch):
    """BOB cannot claim ALICE's deposit even knowing the tx hash."""
    async def _cutoff():
        return 999_999_999

    monkeypatch.setattr(handlers.base, "deposit_cutoff", _cutoff)
    ledger.record_pending("0x" + "1" * 64, ACC.address, 5_000_000, block=100, cutoff=490)
    nonce = ledger.new_link_nonce(ALICE, ACC.address)
    ledger.confirm_link(ALICE, ACC.address, nonce)
    m = Message("/claim 0x" + "1" * 64, from_id=BOB, username="bob")
    run(cmd_claim(m))
    assert "Привяжи" in m.answers[0][0]
    assert ledger.balance(BOB) == Decimal("0")
    assert ledger.balance(ALICE) == Decimal("0")


def test_cmd_claim_unknown(ledger, monkeypatch):
    async def _cutoff():
        return 999_999_999

    monkeypatch.setattr(handlers.base, "deposit_cutoff", _cutoff)
    m = Message("/claim 0x" + "2" * 64)
    run(cmd_claim(m))
    assert "Транзакция не найдена" in m.answers[0][0]


def test_cmd_claim_not_mature(ledger, monkeypatch):
    """A still-immature pending deposit must NOT be credited via /claim."""
    async def _cutoff():
        return 10_000

    monkeypatch.setattr(handlers.base, "deposit_cutoff", _cutoff)
    ledger.record_pending("0x" + "1" * 64, ACC.address, 5_000_000, block=2_000_000, cutoff=490)
    nonce = ledger.new_link_nonce(ALICE, ACC.address)
    ledger.confirm_link(ALICE, ACC.address, nonce)
    m = Message("/claim 0x" + "1" * 64)
    run(cmd_claim(m))
    assert ledger.balance(ALICE) == Decimal("0")
    assert not m.answers[0][0].startswith("Депозит зачислен")


def _sign_text_from_answer(text):
    import re

    m = re.search(r"<code>(Tippy: link \d+:[0-9a-f]+)</code>", text)
    assert m, f"sign text not found in: {text!r}"
    return m.group(1)


def test_cmd_link_and_confirm_real_signature(ledger):
    m = Message("/link " + ACC.address)
    run(cmd_link(m))
    sign_msg = _sign_text_from_answer(m.answers[0][0])
    sig = "0x" + ACC.sign_message(encode_defunct(text=sign_msg)).signature.hex()
    assert sig.startswith("0x")

    m2 = Message("/confirm " + sig)
    run(cmd_confirm(m2))
    assert "привязан" in m2.answers[0][0]
    assert ledger.linked_address(ALICE).lower() == ACC.address.lower()


def test_cmd_confirm_wrong_signature(ledger):
    m = Message("/link " + ACC.address)
    run(cmd_link(m))
    sign_msg = _sign_text_from_answer(m.answers[0][0])
    sig = "0x" + ACC2.sign_message(encode_defunct(text=sign_msg)).signature.hex()  # wrong key
    m2 = Message("/confirm " + sig)
    run(cmd_confirm(m2))
    assert "не совпадает" in m2.answers[0][0]
    assert ledger.linked_address(ALICE) is None


def test_cmd_link_bad_format(ledger):
    m = Message("/link nope")
    run(cmd_link(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_confirm_no_pending(ledger):
    m = Message("/confirm 0x" + "f" * 130)
    run(cmd_confirm(m))
    assert "Сначала начни привязку" in m.answers[0][0]


def test_cmd_confirm_bad_signature_format(ledger):
    m = Message("/confirm garbage")
    run(cmd_confirm(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_confirm_stale_nonce(ledger):
    m = Message("/link " + ACC.address)
    run(cmd_link(m))
    sign_msg = _sign_text_from_answer(m.answers[0][0])
    sig = "0x" + ACC.sign_message(encode_defunct(text=sign_msg)).signature.hex()
    from bot import config

    ledger._conn.execute(
        "UPDATE link_nonces SET created_at = %s WHERE tg_id = %s",
        (int(time.time()) - config.LINK_NONCE_TTL_SECONDS - 60, ALICE),
    )
    ledger._conn.commit()
    m2 = Message("/confirm " + sig)
    run(cmd_confirm(m2))
    assert "устарел" in m2.answers[0][0]
    assert ledger.linked_address(ALICE) is None


# ---------- tips ----------


def test_cmd_tip_reply(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    reply = Message("/tip", from_id=BOB, username="bob")
    m = Message("/tip 5", from_id=ALICE, username="alice", reply_to=reply)
    run(cmd_tip(m))
    assert "5 USDC" in m.answers[0][0] or "5.000000" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("5.000000")
    assert ledger.balance(BOB) == Decimal("5.000000")
    assert any(chat_id == BOB for chat_id, _ in m.bot.sent)


def test_cmd_tip_by_username(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    m = Message("/tip 2 @Bob", from_id=ALICE, username="alice")
    run(cmd_tip(m))
    assert ledger.balance(BOB) == Decimal("2.000000")


def test_cmd_tip_self_rejected(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message("/tip 1", from_id=ALICE, username="alice", reply_to=Message("/hi", from_id=ALICE))
    run(cmd_tip(m))
    assert "Себе" in m.answers[0][0]


def test_cmd_tip_insufficient(ledger):
    ledger.ensure_user(BOB, "bob")
    m = Message("/tip 5 @bob", from_id=ALICE, username="alice")
    run(cmd_tip(m))
    assert "Недостаточно" in m.answers[0][0]


def test_cmd_tip_unknown_user_falls_back_to_chat(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bob_member = SimpleNamespace(user=User(BOB, "bob"))
    m = Message("/tip 1 @bob", from_id=ALICE, username="alice", chat=Chat(members=[bob_member]))
    run(cmd_tip(m))
    assert ledger.balance(BOB) == Decimal("1.000000")


def test_cmd_tip_zero_rejected(ledger):
    m = Message("/tip 0 @bob", from_id=ALICE)
    run(cmd_tip(m))
    assert "больше нуля" in m.answers[0][0]


def test_cmd_tip_over_max(ledger):
    ledger.credit(ALICE, 10_000_000_000, "deposit")
    from bot import config

    m = Message(f"/tip {int(config.MAX_TIP_USDC) + 1} @bob", from_id=ALICE)
    run(cmd_tip(m))
    assert "Максимум" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("10000.000000")


def test_cmd_tip_throttled(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    m1 = Message("/tip 1 @bob", from_id=ALICE)
    run(cmd_tip(m1))
    assert "USDC" in m1.answers[0][0]
    m2 = Message("/tip 1 @bob", from_id=ALICE)
    run(cmd_tip(m2))
    assert "Слишком часто" in m2.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("9.000000")


# ---------- withdraw ----------


@pytest.fixture
def withdraw_rpc(monkeypatch):
    """Only successful withdrawal tests opt into a simulated Base EOA."""
    from bot.chain import core

    eth = SimpleNamespace(chain_id=handlers.config.EXPECTED_CHAIN_ID, get_code=lambda addr: b"")
    rpc = SimpleNamespace(eth=eth)
    monkeypatch.setattr(core, "w3", rpc)
    monkeypatch.setattr(core, "_w3_providers", [rpc])
    return eth


def _wd_token(m):
    """Pull the one-shot confirmation token out of a /withdraw prompt."""
    confirm, cancel = m.answers[0][1].inline_keyboard[0]
    assert confirm.callback_data.startswith("wd:y:")
    assert cancel.callback_data.startswith("wd:n:")
    return confirm.callback_data.split(":", 2)[2]


def _wd_tap(token, verdict="y", from_id=ALICE):
    cb = Callback(f"wd:{verdict}:{token}", from_id)
    run(cb_withdraw_confirm(cb))
    return cb


def test_cmd_withdraw_stages_before_debiting(ledger, withdraw_rpc):
    """/withdraw only asks; the money moves on the confirm tap."""
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m))
    token = _wd_token(m)
    assert "5.05" in m.answers[0][0]  # the exact total is what gets confirmed
    assert ledger.balance(ALICE) == Decimal("10.000000")
    assert ledger.withdraw_queue() == []

    cb = _wd_tap(token)
    # Batching: the withdrawal is QUEUED (not instantly sent), flushed later.
    assert "очередь" in cb.message.text
    # 5 USDC enqueued + 1% fee (50_000 micro) debited.
    assert ledger.balance(ALICE) == Decimal("4.950000")
    q = ledger.withdraw_queue()
    assert len(q) == 1
    assert q[0]["status"] == "queued"
    assert q[0]["counterparty"].lower() == ACC.address.lower()
    assert q[0]["amount"] == 5_000_000
    assert ledger.pending_withdraws() == []  # not yet broadcast


def test_cmd_withdraw_cancel_tap_moves_nothing(ledger, withdraw_rpc):
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m))
    cb = _wd_tap(_wd_token(m), verdict="n")
    assert "отмен" in cb.message.text
    assert ledger.balance(ALICE) == Decimal("10.000000")
    assert ledger.withdraw_queue() == []


def test_cmd_withdraw_confirm_is_single_use(ledger, withdraw_rpc):
    """A double-click must not reserve the payout twice."""
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m))
    token = _wd_token(m)
    _wd_tap(token)
    second = _wd_tap(token)
    assert "устарел" in second.message.text
    assert ledger.balance(ALICE) == Decimal("4.950000")
    assert len(ledger.withdraw_queue()) == 1


def test_cmd_withdraw_stale_prompt_cannot_be_confirmed(ledger, withdraw_rpc, monkeypatch):
    """Staging a newer request retires the older prompt's buttons."""
    monkeypatch.setattr(handlers.config, "MONEY_CMD_COOLDOWN_SECONDS", 0)
    ledger.credit(ALICE, 20_000_000, "deposit")
    m1 = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m1))
    old = _wd_token(m1)
    m2 = Message(f"/withdraw {ACC.address} 7", from_id=ALICE)
    run(cmd_withdraw(m2))
    assert _wd_token(m2) != old
    cb = _wd_tap(old)
    assert "устарел" in cb.message.text
    assert ledger.balance(ALICE) == Decimal("20.000000")
    assert ledger.withdraw_queue() == []


def test_cmd_withdraw_queued_row_is_not_refunded(ledger, withdraw_rpc):
    """A confirmed withdrawal leaves exactly one queued row.

    The handler never sends to the chain, so it can never refund either: the
    batch flush (watcher) owns success and refund, which is what keeps a crash
    between enqueue and flush from silently losing the user's debited USDC.
    """
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m))
    _wd_tap(_wd_token(m))
    rows = ledger._conn.execute(
        "SELECT kind, status FROM tx_log WHERE tg_id = %s AND kind = 'withdraw' ORDER BY id",
        (ALICE,),
    ).fetchall()
    assert [(r["kind"], r["status"]) for r in rows] == [("withdraw", "queued")]
    assert ledger.balance(ALICE) == Decimal("4.950000")


def test_cmd_withdraw_bad_format(ledger):
    m = Message("/withdraw nope 5", from_id=ALICE)
    run(cmd_withdraw(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_withdraw_insufficient(ledger, withdraw_rpc):
    m = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m))
    assert "Недостаточно" in m.answers[0][0]
    assert m.answers[0][1] is None  # a refusal never offers a confirm button


def test_cmd_withdraw_below_min(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    from bot import config

    m = Message(f"/withdraw {ACC.address} {config.MIN_WITHDRAW_USDC / 2}", from_id=ALICE)
    run(cmd_withdraw(m))
    assert "Минимум" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("10.000000")


def test_cmd_withdraw_refuses_first_party_addresses(ledger, monkeypatch):
    """Each refused destination gets its own reason.

    The handler used to keep an allow-list that contradicted the ledger's
    block-list, so a funded user who typed the bot's own address was told they
    had no balance.
    """
    from bot.base import hot_wallet

    monkeypatch.setattr(handlers.config, "MONEY_CMD_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(handlers.config, "VAULT_ADDRESS", "0x" + "a" * 40)
    monkeypatch.setattr(handlers.config, "X402_RECEIVE_ADDRESS", "0x" + "c" * 40)
    ledger.credit(ALICE, 10_000_000, "deposit")
    for addr, reason in (
        ("0x" + "0" * 40, "Нулевой адрес"),
        (str(hot_wallet()).lower(), "самого бота"),
        (handlers.config.USDC_ADDRESS.lower(), "заблокирован"),
        ("0x" + "a" * 40, "хранилище бота"),
        ("0x" + "c" * 40, "приёмный пул x402"),
    ):
        m = Message(f"/withdraw {addr} 5", from_id=ALICE)
        run(cmd_withdraw(m))
        assert reason in m.answers[0][0], addr
        assert "Недостаточно" not in m.answers[0][0], addr
    assert ledger.balance(ALICE) == Decimal("10.000000")
    assert ledger.withdraw_queue() == []


def test_cmd_withdraw_checks_address_before_staging_and_before_debit(ledger, withdraw_rpc, monkeypatch):
    ledger.credit(ALICE, 10_000_000, "deposit")
    monkeypatch.setattr(handlers.config, "MONEY_CMD_COOLDOWN_SECONDS", 0)

    def unavailable(addr):
        raise ConnectionError("rpc offline")

    withdraw_rpc.get_code = unavailable
    m = Message(f"/withdraw {ACC.address} 5")
    run(cmd_withdraw(m))
    assert "Деньги не списаны" in m.answers[0][0]
    assert m.answers[0][1] is None
    assert not ledger._conn.execute("SELECT 1 FROM withdraw_confirmations").fetchone()

    for new_probe, refusal in [(unavailable, "Деньги не списаны"), (lambda addr: b"\x60", "заблокирован")]:
        withdraw_rpc.get_code = lambda addr: b""
        m = Message(f"/withdraw {ACC.address} 5")
        run(cmd_withdraw(m))
        token = _wd_token(m)
        withdraw_rpc.get_code = new_probe
        cb = _wd_tap(token)
        assert refusal in cb.message.text
        assert cb.answers == [(cb.message.text, True)]
        assert "устарел" in _wd_tap(token).message.text
        assert ledger.balance(ALICE) == Decimal("10")
        assert ledger.withdraw_queue() == []


def test_cmd_withdraw_blocks_contract_destination(ledger, monkeypatch):
    """A withdrawal to a smart contract (e.g. the USDC token, a router) must be
    refused up front — funds sent to a contract can be burned permanently."""
    ledger.credit(ALICE, 10_000_000, "deposit")
    from bot.chain import network

    contract_addr = "0x" + "c0" * 20  # arbitrary contract-looking address

    async def _contract(addr):
        return addr.lower() == contract_addr.lower()

    monkeypatch.setattr(handlers.config, "MONEY_CMD_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(network, "is_contract", _contract)

    # EOA address (is_contract == False) -> withdrawal is staged for confirm.
    m = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m))
    assert "Подтверди" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("10.000000")

    # Contract address (is_contract == True) -> refused up front, no stage.
    m2 = Message(f"/withdraw {contract_addr} 1", from_id=ALICE)
    run(cmd_withdraw(m2))
    assert "заблокирован" in m2.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("10.000000")


def test_cmd_withdraw_throttled(ledger, withdraw_rpc):
    ledger.credit(ALICE, 10_000_000, "deposit")
    m1 = Message(f"/withdraw {ACC.address} 1", from_id=ALICE)
    run(cmd_withdraw(m1))
    assert "Подтверди" in m1.answers[0][0]
    m2 = Message(f"/withdraw {ACC.address} 1", from_id=ALICE)
    run(cmd_withdraw(m2))
    assert "Слишком часто" in m2.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("10.000000")  # nothing debited yet


def test_cmd_withdraw_daily_limit(ledger, withdraw_rpc, monkeypatch):
    from bot import config

    monkeypatch.setattr(handlers.config, "MONEY_CMD_COOLDOWN_SECONDS", 0)
    ledger.credit(ALICE, 100_000_000, "deposit")

    for _ in range(config.MAX_WITHDRAWS_PER_DAY):
        m = Message(f"/withdraw {ACC.address} 1", from_id=ALICE)
        run(cmd_withdraw(m))
        _wd_tap(_wd_token(m))
    assert len(ledger.withdraw_queue()) == config.MAX_WITHDRAWS_PER_DAY
    m = Message(f"/withdraw {ACC.address} 1", from_id=ALICE)
    run(cmd_withdraw(m))
    assert "Лимит" in m.answers[0][0]


def test_withdraw_refusal_names_each_reason(ledger):
    """A refused payout never claims the user is broke unless that is why."""
    from bot.handlers.wallet import _withdraw_refusal

    ledger.credit(ALICE, 10_000_000, "deposit")
    assert "Лимит" in run(_withdraw_refusal(ALICE, "ru", "cap", 5_000_000, 50_000))
    text = run(_withdraw_refusal(ALICE, "ru", "blocked", 5_000_000, 50_000))
    assert "служебный" in text and "Недостаточно" not in text
    assert "Недостаточно" in run(
        _withdraw_refusal(ALICE, "ru", "balance", 5_000_000, 50_000)
    )
    assert ledger.balance(ALICE) == Decimal("10.000000")


def test_cmd_withdraw_balance_gone_by_confirm_tap(ledger, withdraw_rpc):
    """Staging holds no funds — if the balance moved on, the confirm tap says
    'not enough' rather than queueing a payout that cannot be paid."""
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message(f"/withdraw {ACC.address} 5", from_id=ALICE)
    run(cmd_withdraw(m))
    assert ledger.debit(ALICE, 6_000_000)  # spent elsewhere while prompting
    cb = _wd_tap(_wd_token(m))
    assert "Недостаточно" in cb.message.text
    assert ledger.balance(ALICE) == Decimal("4.000000")
    assert ledger.withdraw_queue() == []


# ---------- bets ----------


def test_cmd_bet_create_with_deadline(ledger):
    m = Message("/bet create Кто победит? | А | Б 24h", from_id=ALICE)
    run(cmd_bet(m))
    bid = ledger.open_bets(1)[0]
    assert bid["close_at"] is not None
    assert "создана" in m.answers[0][0]


def test_cmd_bet_create_too_many_options(ledger):
    m = Message("/bet create Вопрос? | 1 | 2 | 3 | 4 | 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "Максимум 4" in m.answers[0][0]


def test_cmd_bet_create_format_error(ledger):
    m = Message("/bet create Маловато вариантов", from_id=ALICE)
    run(cmd_bet(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_bet_place(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    m = Message(f"/bet {bid} 1 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "Ставка принята" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("5.000000")


def test_cmd_bet_place_bad_option(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    m = Message(f"/bet {bid} 9 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "Неверный номер" in m.answers[0][0]


def test_cmd_bet_place_over_max(ledger):
    from bot import config

    ledger.credit(ALICE, 1_000_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    m = Message(f"/bet {bid} 1 {int(config.MAX_BET_USDC) + 1}", from_id=ALICE)
    run(cmd_bet(m))
    assert "Максимум" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("1000.000000")


def test_cmd_bet_create_long_option(ledger):
    from bot import config

    long_opt = "в" * (config.MAX_OPTION_LEN + 1)
    m = Message(f"/bet create Вопрос? | А | {long_opt}", from_id=ALICE)
    run(cmd_bet(m))
    assert "Вариант длиннее" in m.answers[0][0]
    assert ledger.open_bets(1) == []


def test_cmd_bet_place_throttled(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    m1 = Message(f"/bet {bid} 1 1", from_id=ALICE)
    run(cmd_bet(m1))
    assert "принята" in m1.answers[0][0]
    m2 = Message(f"/bet {bid} 1 1", from_id=ALICE)
    run(cmd_bet(m2))
    assert "Слишком часто" in m2.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("9.000000")


def test_cb_bet_place_throttled(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    cb1 = Callback(f"bets:{bid}:0:5", ALICE)
    run(cb_bet_place(cb1))
    assert cb1.message.text and "принята" in cb1.message.text
    cb2 = Callback(f"bets:{bid}:0:5", ALICE)
    run(cb_bet_place(cb2))
    assert cb2.answers and "Слишком часто" in cb2.answers[0][0]


def test_cmd_resolve(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.credit(BOB, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 1, 2_000_000)
    close_bet(ledger, bid)
    m = Message(f"/resolve {bid} 2", from_id=ALICE)
    run(cmd_resolve(m))
    assert "закрыта" in m.answers[0][0]
    assert ledger.market_view(bid)["status"] == "resolved"
    assert any(chat_id == BOB for chat_id, _ in m.bot.sent)  # bettor notified


def test_cmd_resolve_not_creator(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    m = Message(f"/resolve {bid} 1", from_id=BOB)
    run(cmd_resolve(m))
    assert "только" in m.answers[0][0]


def test_cmd_resolve_bad_format(ledger):
    m = Message("/resolve 1", from_id=ALICE)
    run(cmd_resolve(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_cancel_notifies(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.credit(BOB, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    m = Message(f"/cancel {bid}", from_id=ALICE)
    run(cmd_cancel(m))
    assert "возвращены" in m.answers[0][0]
    assert any(chat_id == BOB for chat_id, _ in m.bot.sent)


def test_cmd_cancel_bad_format(ledger):
    m = Message("/cancel", from_id=ALICE)
    run(cmd_cancel(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_mybets(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, ALICE, 0, 3_000_000)
    m = Message("/mybets", from_id=ALICE)
    run(cmd_mybets(m))
    assert "3 USDC" in m.answers[0][0] or "3.000000" in m.answers[0][0]


def test_cmd_mybets_empty(ledger):
    m = Message("/mybets", from_id=ALICE)
    run(cmd_mybets(m))
    assert "нет открытых позиций" in m.answers[0][0]


# ---------- stats / top / history ----------


def test_cmd_stats(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message("/stats", from_id=ALICE)
    run(cmd_stats(m))
    assert m.answers[0][0]


def test_cmd_top(ledger):
    ledger.ensure_user(ALICE, "alice")
    ledger.ensure_user(BOB, "bob")
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.transfer(ALICE, BOB, 2_000_000)
    m = Message("/top", from_id=ALICE)
    run(cmd_top(m))
    assert "alice" in m.answers[0][0]

    ledger.set_setting(ALICE, "lang", "en")
    cb = Callback("top", ALICE)
    run(on_menu(cb))
    translated = Message("/top", from_id=ALICE)
    run(cmd_top(translated))
    assert cb.message.text == translated.answers[0][0] != m.answers[0][0]


def test_cmd_top_reads_names_once_whatever_the_leaderboard_size(ledger):
    """/top called username_of() for every row, so ten names cost ten statements on
    top of the ranking query — each one waiting on the ledger lock.

    Every tipper here has a username on purpose: a nameless one makes the handler
    fall back to tip_targets.display_name_for(), whose ENSIP reverse lookup costs
    queries of its own, and the count would then measure the fixture's network
    state rather than the row count."""

    def top_statements():
        return statements_used(ledger, lambda: cmd_top(Message("/top", from_id=ALICE)))[1]

    def tipper(tg_id, username, amount):
        ledger.ensure_user(tg_id, username)
        ledger.credit(tg_id, 10_000_000, "deposit")
        ledger.transfer(tg_id, ALICE, amount)

    tipper(ALICE, "alice", 3_000_000)
    tipper(BOB, "bob", 2_000_000)
    first = top_statements()
    for i in range(4):
        tipper(3001 + i, f"tipper{i}", 1_000_000 - i)  # distinct totals, all inside top-10
    second = top_statements()
    assert len(second) == len(first), (
        f"/top cost {len(second) - len(first)} more statements for 4 extra tippers"
    )
    assert any("IN (" in q for q in second), "the leaderboard reads usernames one by one"

    m = Message("/top", from_id=ALICE)
    run(cmd_top(m))
    text = m.answers[0][0]
    for name in ("alice", "bob", "tipper0", "tipper1", "tipper2", "tipper3"):
        assert f"@{name}" in text
    assert text.count("USDC") == 6


def test_cmd_history(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message("/history", from_id=ALICE)
    run(cmd_history(m))
    assert "операции" in m.answers[0][0]


def test_cmd_history_reads_tipper_names_once_whatever_the_row_count(ledger):
    """Each tip line used to resolve its @username with a statement of its own.
    The plain page and the `/history tip` filtered page have separate render
    loops, so both are measured: fixing only one leaves the other paying per row."""

    def history_statements(text):
        return statements_used(
            ledger, lambda: cmd_history(Message(text, from_id=ALICE))
        )[1]

    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    ledger.transfer(ALICE, BOB, 1_000_000)
    plain = history_statements("/history")
    filtered = history_statements("/history tip")

    anonymous = 3005  # tipped, but never given a username
    for i, tg in enumerate((3001, 3002, 3003, anonymous)):
        if tg != anonymous:
            ledger.ensure_user(tg, f"payer{i}")
        ledger.transfer(ALICE, tg, 500_000 + i)
    plain2 = history_statements("/history")
    filtered2 = history_statements("/history tip")

    assert len(plain2) == len(plain), (
        f"/history cost {len(plain2) - len(plain)} more statements for 4 extra tips"
    )
    assert len(filtered2) == len(filtered), (
        f"/history tip cost {len(filtered2) - len(filtered)} more statements for 4 extra tips"
    )
    assert any("IN (" in q for q in plain2), "the page resolves names row by row again"
    assert any("IN (" in q for q in filtered2), "the filtered page resolves names row by row"

    m = Message("/history", from_id=ALICE)
    run(cmd_history(m))
    text = m.answers[0][0]
    assert "@bob" in text
    assert "@payer0" in text
    assert str(anonymous) in text  # no username -> the bare id, as before
    assert text.count("→") == 5  # one line per tip, none lost or duplicated


# ---------- inline bet flow ----------


def test_market_callback_shows_options(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Кто победит?", ["Алиса", "Боб"])
    close_bet(ledger, bid)  # the close button appears only past the deadline
    cb = Callback(f"market:{bid}", ALICE)
    run(cb_market(cb))
    assert "Алиса" in cb.message.text
    rows = cb.message.markup.inline_keyboard
    assert len(rows) == 4  # options + creator's "close" + back to list
    assert rows[0][0].callback_data == f"betq:{bid}:0"


def test_market_callback_creator_gets_close_button(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    close_bet(ledger, bid)
    cb = Callback(f"market:{bid}", ALICE)
    run(cb_market(cb))
    rows = cb.message.markup.inline_keyboard
    assert rows[2][0].callback_data == f"res:{bid}"


def test_market_callback_backer_gets_no_close_button(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.credit(BOB, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    cb = Callback(f"market:{bid}", BOB)
    run(cb_market(cb))
    rows = cb.message.markup.inline_keyboard
    assert len(rows) == 3
    assert not any(b.callback_data.startswith("res:") for row in rows for b in row)


def test_bet_amount_callback(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    cb = Callback(f"betq:{bid}:1", ALICE)
    run(cb_bet_amount(cb))
    rows = cb.message.markup.inline_keyboard
    assert [b.callback_data for b in rows[0]] == [f"bets:{bid}:1:{a}" for a in ("5", "10", "25", "50")]
    assert len(rows) == 2
    assert rows[1][0].callback_data == f"market:{bid}"


def test_bet_place_callback_full_flow(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    ledger.credit(BOB, 100_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Сыграем?", ["Да", "Нет"])
    cb = Callback(f"bets:{bid}:0:10", BOB)
    run(cb_bet_place(cb))
    assert "Ставка принята" in cb.message.text
    assert ledger.balance(BOB) == Decimal("90.000000")

    cb2 = Callback(f"bets:{bid}:1:95", BOB)
    run(cb_bet_place(cb2))
    assert cb2.answers and cb2.answers[0][1] is True  # alert shown
    assert ledger.balance(BOB) == Decimal("90.000000")


def test_bet_place_after_deadline_alert(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Скоро закроем?", ["Да", "Нет"], close_at=0)
    cb = Callback(f"bets:{bid}:0:5", ALICE)
    run(cb_bet_place(cb))
    assert cb.answers and "истекло" in cb.answers[0][0]


def test_cb_market_unknown(ledger):
    cb = Callback("market:99999", ALICE)
    run(cb_market(cb))
    assert cb.answers and cb.answers[0][1] is True  # alert


# ---------- reactions ----------


def _reaction_update(chat_id, message_id, reactor, emojis, bot):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        message_id=message_id,
        user=reactor,
        new_reaction=[ReactionTypeEmoji(emoji=e) for e in emojis],
        bot=bot,
    )


def test_reaction_tip_end_to_end(ledger):
    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.record_message(-100, 7, ALICE)
    bot = Bot()
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🔥"], bot)
    run(on_reaction(upd))
    assert ledger.balance(ALICE) == Decimal("1.000000")  # 🔥 = 1 USDC
    assert ledger.balance(BOB) == Decimal("9.000000")
    assert any(chat_id == ALICE for chat_id, _ in bot.sent)  # author notified


def test_reaction_tip_notifies_reactor(ledger):
    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.record_message(-100, 7, ALICE)
    bot = Bot()
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🔥"], bot)
    run(on_reaction(upd))
    sent_to = [chat_id for chat_id, _ in bot.sent]
    assert ALICE in sent_to  # author notified
    assert BOB in sent_to    # reactor gets a confirmation too


def test_reaction_tip_throttled_silently(ledger):
    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.record_message(-100, 7, ALICE)
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🔥"], Bot())
    run(on_reaction(upd))
    assert ledger.balance(ALICE) == Decimal("1.000000")
    run(on_reaction(upd))  # second reaction within cooldown
    assert ledger.balance(ALICE) == Decimal("1.000000")  # throttled, no double tip


def test_reaction_unsupported_emoji_ignored(ledger):
    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.record_message(-100, 7, ALICE)
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["👍"], Bot())
    run(on_reaction(upd))
    assert ledger.balance(BOB) == Decimal("10.000000")


def test_reaction_insufficient_balance_warns(ledger):
    ledger.record_message(-100, 7, ALICE)
    bot = Bot()
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🎉"], bot)
    run(on_reaction(upd))
    assert any(chat_id == BOB for chat_id, _ in bot.sent)
    assert ledger.balance(ALICE) == Decimal("0")


def test_reaction_bot_reactor_ignored(ledger):
    ledger.record_message(-100, 7, ALICE)
    upd = _reaction_update(-100, 7, User(999, "bot", is_bot=True), ["🔥"], Bot())
    run(on_reaction(upd))
    assert ledger.balance(ALICE) == Decimal("0")


# ---------- edge coverage ----------


def test_qr_error_falls_back_to_text(ledger, monkeypatch):
    ledger.ensure_user(BOB, "bob")

    async def boom(*a, **k):
        raise RuntimeError("qr backend broken")

    monkeypatch.setattr(handlers.qrlib, "qr_bytes", boom)
    m = Message("/start", from_id=ALICE, username="alice")
    run(cmd_start(m, CommandObject(command="start", args="donate_2002")))
    assert not m.photos
    assert m.answers and "Поддержать" in m.answers[0][0]


def test_edit_menu_fallback_to_caption():
    class NoEdit(AnswerRecorder):
        async def edit_text(self, text, reply_markup=None, **kw):
            raise RuntimeError("not editable")

    cb = Callback("x", ALICE)
    cb.message = NoEdit()
    run(_edit_menu(cb, "hello"))
    assert cb.message.caption == "hello"


def test_edit_menu_both_fail_silently():
    class NoEdit(AnswerRecorder):
        async def edit_text(self, text, reply_markup=None, **kw):
            raise RuntimeError("1")

        async def edit_caption(self, caption=None, reply_markup=None, **kw):
            raise RuntimeError("2")

    cb = Callback("x", ALICE)
    cb.message = NoEdit()
    run(_edit_menu(cb, "hello"))
    assert cb.message.text is None and cb.message.caption is None


def test_on_menu_no_user():
    cb = Callback("bal", ALICE)
    cb.from_user = None
    run(on_menu(cb))
    assert cb.answers == []


def test_on_menu_bets_with_markets(ledger):
    ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    cb = Callback("bets", ALICE)
    run(on_menu(cb))
    assert "Открытые ставки" in cb.message.text


MENU_SCREEN_CALLBACKS = ['bal', 'dep', 'top', 'hist', 'bets', 'donate', 'stats', 'settings',
                        'betcreate', 'paywall_list', 'tip', 'ask', 'wallet', 'miniapp', 'menu_more']


@pytest.mark.parametrize("data", MENU_SCREEN_CALLBACKS)
def test_every_menu_screen_leaves_a_way_back(ledger, data, monkeypatch):
    """`_edit_menu(cb, text)` with no keyboard deletes the buttons from the
    message it replaces, and ten of the fourteen menu buttons did exactly that:
    one tap on «Баланс» and the menu was gone until the user retyped /menu.
    Every screen therefore has to answer with a keyboard that routes to 'menu'."""
    ledger.credit(ALICE, 10_000_000, "deposit")
    cb = Callback(data, ALICE)
    run(on_menu(cb))
    assert cb.message.markup is not None, f"{data} left the user with no keyboard"
    routes = {btn.callback_data
              for row in cb.message.markup.inline_keyboard for btn in row}
    assert 'menu' in routes, f"{data} offers {sorted(r for r in routes if r)}"

    if data == "miniapp":
        from bot import config, i18n

        assert cb.message.text == i18n.t("ru", "app_unavailable")
        assert all(not b.web_app for row in cb.message.markup.inline_keyboard for b in row)
        monkeypatch.setattr(config, "MINI_APP_URL", "https://tippy.example.com")
        run(on_menu(cb))
        assert cb.message.markup.inline_keyboard[0][0].web_app.url == "https://tippy.example.com/app"


def test_cmd_deposit_linked(ledger):
    m = Message("/link " + ACC.address)
    run(cmd_link(m))
    nonce = ledger._conn.execute(
        "SELECT nonce FROM link_nonces WHERE tg_id = %s", (ALICE,)
    ).fetchone()["nonce"]
    ledger.confirm_link(ALICE, ACC.address, nonce)
    m2 = Message("/deposit", from_id=ALICE)
    run(cmd_deposit(m2))
    assert "привязанного кошелька" in m2.photos[0][1]


def test_cmd_confirm_parse_error(ledger):
    """Real invalid signature: v=0x20 -> eth_account raises BadSignature."""
    m = Message("/link " + ACC.address)
    run(cmd_link(m))
    m2 = Message("/confirm " + "0x20" + "ff" * 32 + "00" * 32)
    run(cmd_confirm(m2))
    assert "Не удалось разобрать" in m2.answers[0][0]
    assert ledger.linked_address(ALICE) is None


def test_cmd_tip_bad_format(ledger):
    m = Message("/tip abc def", from_id=ALICE)
    run(cmd_tip(m))
    assert "Формат: /tip" in m.answers[0][0]


def test_cmd_tip_target_no_at(ledger):
    m = Message("/tip 5 bob", from_id=ALICE)
    run(cmd_tip(m))
    assert "Укажи получателя" in m.answers[0][0]


def test_cmd_tip_user_not_found(ledger):
    m = Message("/tip 5 @nobody", from_id=ALICE)
    run(cmd_tip(m))
    assert "Не нашёл" in m.answers[0][0]


def test_cmd_tip_resolve_in_chat_exception(ledger):
    class BoomChat(Chat):
        async def get_members(self, limit=200):
            raise RuntimeError("forbidden")
            yield  # pragma: no cover

    m = Message("/tip 5 @bob", from_id=ALICE, chat=BoomChat())
    run(cmd_tip(m))
    assert "Не нашёл" in m.answers[0][0]


def test_cmd_tip_self(ledger):
    ledger.ensure_user(ALICE, "alice")
    m = Message("/tip 5 @alice", from_id=ALICE)
    run(cmd_tip(m))
    assert "Себе" in m.answers[0][0]


def _kb_buttons(kb):
    return [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]


def test_cmd_tip_without_amount_offers_amount_chips(ledger):
    """/tip used to answer a sentence about syntax. The chips are the syntax."""
    ledger.ensure_user(ALICE, "alice")
    m = Message("/tip", from_id=ALICE)
    run(cmd_tip(m))
    text, kb = m.answers[0]
    assert "Сколько" in text
    assert [cd for _, cd in _kb_buttons(kb)] == ["tip:a:5", "tip:a:10", "tip:a:25", "tip:a:50"]


def test_cmd_tip_with_amount_offers_the_people_already_tipped(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    run(cmd_tip(Message("/tip 1 @bob", from_id=ALICE)))
    m = Message("/tip 5", from_id=ALICE)
    run(cmd_tip(m))
    text, kb = m.answers[0]
    assert "5 USDC" in text
    assert _kb_buttons(kb) == [("@bob", f"tip:r:5:{BOB}")]


def test_cmd_tip_without_history_explains_the_text_form(ledger):
    """No history to offer: then, and only then, the answer is a sentence."""
    ledger.credit(ALICE, 10_000_000, "deposit")
    m = Message("/tip 5", from_id=ALICE)
    run(cmd_tip(m))
    text, kb = m.answers[0]
    assert kb is None
    assert "/tip 5 @" in text


def test_tip_chip_flow_moves_the_money_and_notifies(ledger, monkeypatch):
    monkeypatch.setattr(handlers.config, "MONEY_CMD_COOLDOWN_SECONDS", 0)
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    run(cmd_tip(Message("/tip 1 @bob", from_id=ALICE)))

    bot = Bot()
    pick = Callback("tip:a:10", ALICE, bot=bot)
    run(cb_tip_pick(pick))
    assert pick.message.markup is not None
    assert [cd for _, cd in _kb_buttons(pick.message.markup)] == [f"tip:r:10:{BOB}"]

    go = Callback(f"tip:r:10:{BOB}", ALICE, bot=bot)
    run(cb_tip_pick(go))
    assert "10" in go.message.text and "Чаевые" not in go.message.text
    assert ledger.balance(BOB) == Decimal("11.000000")
    assert ledger.balance(ALICE) == Decimal("39.000000")
    assert any(chat_id == BOB and "10" in text for chat_id, text in bot.sent)

    # An old button must obey a newly lowered limit, down to one micro-unit.
    from bot.handlers.tips import amount_kb

    monkeypatch.setattr(handlers.config, "MAX_TIP_USDC", Decimal("5"))
    assert [cd for _, cd in _kb_buttons(amount_kb())] == ["tip:a:5"]
    for amount in ("0", "5.000001", "10", "50"):
        rejected = Callback(f"tip:a:{amount}", ALICE, bot=bot)
        run(cb_tip_pick(rejected))
        assert rejected.answers[0][1] is True
        run(cb_tip_pick(Callback(f"tip:r:{amount}:{BOB}", ALICE, bot=bot)))
        assert ledger.balance(BOB) == Decimal("11")
        assert ledger.balance(ALICE) == Decimal("39")
    run(cb_tip_pick(Callback(f"tip:r:5:{BOB}", ALICE, bot=bot)))
    assert ledger.balance(BOB) == Decimal("16")
    monkeypatch.setattr(handlers.config, "MAX_TIP_USDC", Decimal("0.5"))
    assert not amount_kb().inline_keyboard


def test_tip_chip_to_yourself_is_refused_without_moving_money(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    run(cmd_tip(Message("/tip 1 @bob", from_id=ALICE)))
    cb = Callback(f"tip:r:10:{ALICE}", ALICE)
    run(cb_tip_pick(cb))
    assert cb.answers and "Себе" in cb.answers[0][0] and cb.answers[0][1] is True
    assert ledger.balance(ALICE) == Decimal("49.000000")


def test_tip_chip_rejects_malformed_callback_data(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    for data in ("tip:r:abc:2", "tip:r:5:not-an-id", "tip:z:1", "tip:r:5:123456789012345678901"):
        cb = Callback(data, ALICE)
        run(cb_tip_pick(cb))
        assert cb.answers and cb.answers[-1][1] is True, data
    assert ledger.balance(ALICE) == Decimal("50.000000")


def test_tip_chip_respects_the_throttle(ledger):
    """A chip is not a bypass around the money cooldown the typed command obeys."""
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    run(cmd_tip(Message("/tip 1 @bob", from_id=ALICE)))
    cb = Callback(f"tip:r:10:{BOB}", ALICE)
    run(cb_tip_pick(cb))
    assert "Подожди" in cb.message.text
    assert ledger.balance(BOB) == Decimal("1.000000")


def test_notify_tip_received_self_is_noop():
    m = Message("/tip 1 @alice", from_id=ALICE)
    run(_notify_tip_received(m.bot, ALICE, ALICE, 5, "alice"))
    assert m.bot.sent == []


def test_tip_notification_failure_silent(ledger):
    class BoomBot(Bot):
        async def send_message(self, chat_id, text=None, **kw):
            raise RuntimeError("blocked")

    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    m = Message("/tip 5 @bob", from_id=ALICE, bot=BoomBot())
    run(cmd_tip(m))
    assert "Остаток" in m.answers[0][0]


def test_cmd_withdraw_zero(ledger):
    m = Message(f"/withdraw {ACC.address} 0", from_id=ALICE)
    run(cmd_withdraw(m))
    assert "больше нуля" in m.answers[0][0]


def test_cmd_bet_no_args(ledger):
    m = Message("/bet", from_id=ALICE)
    run(cmd_bet(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_bet_create_long_question(ledger):
    m = Message("/bet create " + "в" * 201 + " | А | Б", from_id=ALICE)
    run(cmd_bet(m))
    assert "длинный вопрос" in m.answers[0][0]


def test_cmd_bet_place_wrong_count(ledger):
    m = Message("/bet 1 2", from_id=ALICE)
    run(cmd_bet(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_bet_place_non_numeric_option(ledger):
    m = Message("/bet 1 abc 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_bet_place_zero(ledger):
    m = Message("/bet 1 1 0", from_id=ALICE)
    run(cmd_bet(m))
    assert "больше нуля" in m.answers[0][0]


def test_cmd_bet_place_not_found(ledger):
    m = Message("/bet 999 1 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "не найдена" in m.answers[0][0]


def test_cmd_bet_place_closed(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.credit(BOB, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    m = Message(f"/bet {bid} 1 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "уже закрыта" in m.answers[0][0]


def test_cmd_bet_place_deadline_expired(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"], close_at=0)
    m = Message(f"/bet {bid} 1 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "истекло" in m.answers[0][0]


def test_cmd_bet_place_insufficient(ledger):
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    m = Message(f"/bet {bid} 1 5", from_id=ALICE)
    run(cmd_bet(m))
    assert "Недостаточно" in m.answers[0][0]


def test_bet_card_unknown():
    assert run(_bet_card({"id": 99999})) == ""


def test_cmd_bets_empty(ledger):
    m = Message("/bets", from_id=ALICE)
    run(cmd_bets(m))
    assert "Открытых ставок нет" in m.answers[0][0]


def test_cmd_bets_with_markets(ledger):
    ledger.create_bet(ALICE, "Кто победит?", ["А", "Б"])
    m = Message("/bets", from_id=ALICE)
    run(cmd_bets(m))
    assert "Открытые ставки" in m.answers[0][0]
    assert m.answers[0][1] is not None  # keyboard attached


def test_cb_bet_amount_unknown(ledger):
    cb = Callback("betq:99999:0", ALICE)
    run(cb_bet_amount(cb))
    assert cb.answers and cb.answers[0][1] is True


def test_cb_bet_place_invalid_amount(ledger):
    cb = Callback("bets:1:0:abc", ALICE)
    run(cb_bet_place(cb))
    assert cb.answers and "Неверная сумма" in cb.answers[0][0]


def test_cb_bet_place_unknown_market(ledger):
    cb = Callback("bets:99999:0:5", ALICE)
    run(cb_bet_place(cb))
    assert cb.answers and "не найден" in cb.answers[0][0].lower()


def test_cb_bet_place_closed_alert(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.credit(BOB, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    cb = Callback(f"bets:{bid}:0:5", ALICE)
    run(cb_bet_place(cb))
    assert cb.answers and "закрыт" in cb.answers[0][0]


def test_cb_bet_place_insufficient_alert(ledger):
    ledger.credit(BOB, 5_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    cb = Callback(f"bets:{bid}:0:10", BOB)
    run(cb_bet_place(cb))
    assert cb.answers and "Недостаточно баланса" in cb.answers[0][0]
    assert ledger.balance(BOB) == Decimal("5.000000")


def test_cb_bet_place_no_user():
    cb = Callback("bets:1:0:5", ALICE)
    cb.from_user = None
    run(cb_bet_place(cb))
    assert cb.answers == []


def test_cmd_resolve_non_numeric_option(ledger):
    m = Message("/resolve 1 abc", from_id=ALICE)
    run(cmd_resolve(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_cancel_not_open(ledger):
    m = Message("/cancel 999", from_id=ALICE)
    run(cmd_cancel(m))
    assert "не найдена" in m.answers[0][0]


def test_history_all_kinds(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    ledger.transfer(ALICE, BOB, 1_000_000)
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    ledger.resolve_bet(bid, 0, ALICE)
    bid2 = ledger.create_bet(ALICE, "Вопрос2?", ["А", "Б"])
    ledger.place_bet(bid2, BOB, 0, 1_000_000)
    ledger.cancel_bet(bid2, ALICE)
    ledger._conn.execute(
        "INSERT INTO tx_log (kind, tg_id, counterparty, amount, tx_hash) VALUES "
        "('withdraw', %s, %s, %s, %s)",
        (ALICE, ACC.address, 100, "0xabc"),
    )
    ledger._conn.commit()
    txt = run(_history_text(ALICE))
    assert "mystery" not in txt
    assert "−0.0001" in txt  # withdraw row rendered
    # Bob's side of the same tip is now a row of his own, labelled as income.
    bob_txt = run(_history_text(BOB))
    assert "+1 ←" in bob_txt


def test_history_survives_a_kind_it_has_no_label_for(ledger):
    """tx_log now refuses unknown kinds at the database, so a row the renderer
    has never seen arrives only through a hand-fed override. It must render with
    a generic label and a sign, never with the internal name and never by
    raising — a KeyError here would take down /history for that user."""
    txt = run(_history_text(ALICE, rows_override=[
        {"kind": "mystery", "counterparty": "x", "amount": 1, "note": "n"},
    ]))
    assert "mystery" not in txt
    assert "Операция" in txt
    assert "−0.000001" in txt


def test_index_message_records(ledger):
    m = Message("hello", from_id=ALICE, username="alice")
    run(_index_message(m))
    ledger.credit(BOB, 10_000_000, "deposit")
    bot = Bot()
    upd = _reaction_update(m.chat.id, m.message_id, User(BOB, "bob"), ["❤️"], bot)
    run(on_reaction(upd))
    assert ledger.balance(ALICE) == Decimal("2.000000")


def test_index_message_skips_bot_and_missing_user(ledger):
    m = Message("hi", from_id=999)
    m.from_user.is_bot = True
    run(_index_message(m))
    m2 = Message("hi", from_id=999)
    m2.from_user = None
    run(_index_message(m2))
    rows = ledger._conn.execute(
        "SELECT COUNT(*) AS c FROM message_authors", ()
    ).fetchone()["c"]
    assert rows == 0


def test_reaction_reactor_none(ledger):
    upd = _reaction_update(-100, 7, None, ["🔥"], Bot())
    run(on_reaction(upd))


def test_reaction_notification_failure_silent(ledger):
    class BoomBot(Bot):
        async def send_message(self, chat_id, text=None, **kw):
            raise RuntimeError("blocked")

    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.record_message(-100, 7, ALICE)
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🔥"], BoomBot())
    run(on_reaction(upd))
    assert ledger.balance(ALICE) == Decimal("1.000000")


def test_reaction_balance_warn_failure_silent(ledger):
    class BoomBot(Bot):
        async def send_message(self, chat_id, text=None, **kw):
            raise RuntimeError("blocked")

    ledger.record_message(-100, 7, ALICE)
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🎉"], BoomBot())
    run(on_reaction(upd))  # must not raise


def test_qr_success_path(ledger, monkeypatch):
    async def _qr(*a, **k):
        return b"\x89PNG\r\n\x1a\n"
    monkeypatch.setattr(handlers.qrlib, "qr_bytes", _qr)
    m = Message("/start", from_id=ALICE, username="alice")
    run(cmd_start(m, CommandObject(command="start", args="donate_2002")))
    assert m.photos


def test_bet_create_deadline_only_option(ledger):
    # "| А | 24h" — deadline eats the missing option, still a format error.
    m = Message("/bet create Вопрос? | А | 24h", from_id=ALICE)
    run(cmd_bet(m))
    assert "Формат" in m.answers[0][0]


def test_bet_create_deadline_in_trailing_word(ledger):
    m = Message("/bet create Вопрос? | А | Б и 24h", from_id=ALICE)
    run(cmd_bet(m))
    assert "создана" in m.answers[0][0]
    assert "Б и" in m.answers[0][0]
    assert ledger.open_bets(1)[0]["close_at"] is not None


def test_cmd_bets_shows_expired_badge(ledger):
    ledger.create_bet(ALICE, "Просроченный?", ["А", "Б"], close_at=0)
    m = Message("/bets", from_id=ALICE)
    run(cmd_bets(m))
    assert "истёк" in m.answers[0][0]


def test_cmd_bets_shows_deadline(ledger):
    import time

    ledger.create_bet(ALICE, "С дедлайном?", ["А", "Б"], close_at=int(time.time()) + 3600)
    m = Message("/bets", from_id=ALICE)
    run(cmd_bets(m))
    assert "h" in m.answers[0][0] or "m" in m.answers[0][0]


def test_cb_market_expired_text(ledger):
    bid = ledger.create_bet(ALICE, "Истёк?", ["А", "Б"], close_at=0)
    cb = Callback(f"market:{bid}", ALICE)
    run(cb_market(cb))
    assert "истёк" in cb.message.text


def test_cb_market_deadline_text(ledger):
    import time

    bid = ledger.create_bet(ALICE, "Срок?", ["А", "Б"], close_at=int(time.time()) + 3600)
    cb = Callback(f"market:{bid}", ALICE)
    run(cb_market(cb))
    assert "h" in cb.message.text or "m" in cb.message.text


def test_notify_bet_result_dedup(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    ledger.credit(BOB, 100_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 2_000_000)
    ledger.place_bet(bid, BOB, 1, 2_000_000)  # BOB on both options
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    m = Message(f"/resolve {bid} 1", from_id=ALICE)
    run(_notify_bet_result(m, bid))
    assert sum(1 for chat_id, _ in m.bot.sent if chat_id == BOB) == 1
    text = next(t for c, t in m.bot.sent if c == BOB)
    assert "Ты выиграл" in text and "3.96" in text


def test_notify_bet_result_bot_failure(ledger):
    class BoomBot(Bot):
        async def send_message(self, chat_id, text=None, **kw):
            raise RuntimeError("blocked")

    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.credit(BOB, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    ledger.resolve_bet(bid, 0, ALICE)
    m = Message(f"/resolve {bid} 1", from_id=ALICE, bot=BoomBot())
    run(_notify_bet_result(m, bid))


def test_notify_bet_cancelled_dedup(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    ledger.credit(BOB, 100_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    ledger.place_bet(bid, BOB, 1, 1_000_000)
    m = Message(f"/cancel {bid}", from_id=ALICE)
    run(_notify_bet_cancelled(m, bid))
    assert sum(1 for chat_id, _ in m.bot.sent if chat_id == BOB) == 1


def test_notify_bet_cancelled_bot_failure(ledger):
    class BoomBot(Bot):
        async def send_message(self, chat_id, text=None, **kw):
            raise RuntimeError("blocked")

    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.credit(BOB, 10_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["А", "Б"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    m = Message(f"/cancel {bid}", from_id=ALICE, bot=BoomBot())
    run(_notify_bet_cancelled(m, bid))


# ---------- rain (group giveaway) ----------


def test_cmd_rain_private_chat(ledger):
    m = Message("/rain 10")
    run(cmd_rain(m))
    assert "только в группах" in m.answers[0][0]


def test_cmd_rain_bad_format(ledger):
    m = Message("/rain abc", chat=Chat(type="group"))
    run(cmd_rain(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_rain_over_max_amount(ledger):
    m = Message("/rain 500", chat=Chat(type="group"))
    run(cmd_rain(m))
    assert "Максимум за один дождь" in m.answers[0][0]


def test_cmd_rain_over_max_recipients(ledger):
    m = Message("/rain 10 100", chat=Chat(type="group"))
    run(cmd_rain(m))
    assert "Максимум участников" in m.answers[0][0]


def test_cmd_rain_zero_amount(ledger):
    m = Message("/rain 0", chat=Chat(type="group"))
    run(cmd_rain(m))
    assert "больше нуля" in m.answers[0][0]


def test_cmd_rain_zero_count(ledger):
    m = Message("/rain 10 0", chat=Chat(type="group"))
    run(cmd_rain(m))
    assert "больше нуля" in m.answers[0][0]


def test_cmd_rain_success(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    for u in (BOB, 2003, 2004, 2005):
        ledger.record_message(-1000, u, u)
    m = Message("/rain 5 3", from_id=ALICE, chat=Chat(id=-1000, type="group"))
    run(cmd_rain(m))
    assert "Дождь закончился" in m.answers[0][0]
    assert "Получили:" in m.answers[0][0]
    assert ledger.balance(ALICE) == Decimal("95.000002")  # 3 x 1.666666, remainder stays


def test_cmd_rain_no_members(ledger):
    m = Message("/rain 5 3", from_id=BOB, chat=Chat(id=-1000, type="group"))
    run(cmd_rain(m))
    assert "мало активных" in m.answers[0][0]


def test_cmd_rain_reads_the_recipient_names_in_one_go(ledger):
    """/rain resolved each recipient's @name with a query of its own, so the
    eight-name line-up it prints cost eight round trips on the one serialized
    ledger connection — before the message rendered at all."""
    ledger.credit(ALICE, 100_000_000, "deposit")
    # rain() excludes the sender from the pool, so the eight candidates below are
    # deliberately ids other than ALICE; eight candidates for count=8 makes the
    # draw deterministic and the whole line-up visible.
    for i in range(7):
        ledger.ensure_user(2100 + i, f"payer{i}")
        ledger.record_message(-1000, 2100 + i, 2100 + i)
    ledger.ensure_user(2200, None)  # tipped, but no Telegram username on file
    ledger.record_message(-1000, 2200, 2200)

    m = Message("/rain 5 8", from_id=ALICE, chat=Chat(id=-1000, type="group"))
    _, queries = statements_used(ledger, lambda: cmd_rain(m))

    # Checked first: if the handler short-circuited before the line-up, the name
    # queries below are absent and this test proves nothing.
    text = m.answers[0][0]
    assert "Получили:" in text
    for i in range(7):
        assert f"@payer{i}" in text
    assert "id2200" in text  # the same fallback the per-row reader gave

    assert sum("SELECT username FROM users WHERE tg_id = %s" in q for q in queries) == 0, (
        "the line-up resolves names one recipient at a time"
    )
    assert sum("FROM users WHERE tg_id IN (" in q for q in queries) == 1


# ---------- settings ----------


def test_cmd_settings_shows_toggles(ledger):
    m = Message("/settings")
    run(cmd_settings(m))
    assert "Реакции-чаевые" in m.answers[0][0]
    assert "включены" in m.answers[0][0]


def test_cb_settings_toggles_and_menu(ledger):
    cb = Callback("set:react", ALICE)
    run(cb_settings(cb))
    assert "выключены" in cb.message.text
    assert not ledger.get_settings(ALICE)["reaction_tips"]
    cb = Callback("set:notif", ALICE)
    run(cb_settings(cb))
    assert not ledger.get_settings(ALICE)["notify_deposits"]
    cb = Callback("menu", ALICE)
    run(cb_menu(cb))
    assert "Баланс" in cb.message.text


def test_reaction_disabled_via_settings(ledger):
    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.record_message(-100, 7, ALICE)
    ledger.set_setting(BOB, "reaction_tips", False)
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🔥"], Bot())
    run(on_reaction(upd))
    assert ledger.balance(ALICE) == Decimal("0")
    assert ledger.balance(BOB) == Decimal("10.000000")


def test_reaction_enabled_via_settings_again(ledger):
    ledger.credit(BOB, 10_000_000, "deposit")
    ledger.record_message(-100, 7, ALICE)
    ledger.set_setting(BOB, "reaction_tips", False)
    ledger.set_setting(BOB, "reaction_tips", True)
    upd = _reaction_update(-100, 7, User(BOB, "bob"), ["🔥"], Bot())
    run(on_reaction(upd))
    assert ledger.balance(ALICE) == Decimal("1.000000")


# ---------- broadcast ----------


def test_cmd_broadcast_non_admin(ledger):
    m = Message("/broadcast всем привет")
    run(cmd_broadcast(m))
    assert "Только для владельца" in m.answers[0][0]


def test_cmd_broadcast_admin(ledger, monkeypatch):
    monkeypatch.setattr(handlers.config, "ADMIN_TG_ID", ALICE)
    ledger.credit(BOB, 5_000_000, "deposit")
    m = Message("/broadcast всем привет", from_id=ALICE)
    run(cmd_broadcast(m))
    assert m.answers[0][0].startswith("Разослано: 1")
    assert m.bot.sent == [(BOB, "всем привет")]


def test_cmd_broadcast_admin_no_text(ledger, monkeypatch):
    monkeypatch.setattr(handlers.config, "ADMIN_TG_ID", ALICE)
    m = Message("/broadcast", from_id=ALICE)
    run(cmd_broadcast(m))
    assert "Формат" in m.answers[0][0]


def test_cmd_broadcast_send_failure_silent(ledger, monkeypatch):
    class BoomBot(Bot):
        async def send_message(self, chat_id, text=None, **kw):
            raise RuntimeError("blocked")

    monkeypatch.setattr(handlers.config, "ADMIN_TG_ID", ALICE)
    ledger.credit(BOB, 5_000_000, "deposit")
    m = Message("/broadcast всем привет", from_id=ALICE, bot=BoomBot())
    run(cmd_broadcast(m))
    assert "Разослано: 0" in m.answers[0][0]


# ---------- inline resolution (creator flow) ----------


def test_cb_res_shows_options_for_creator(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    cb = Callback(f"res:{bid}", ALICE)
    run(cb_res(cb))
    assert "Кто победил?" in cb.message.text
    rows = cb.message.markup.inline_keyboard
    assert rows[0][0].callback_data == f"res:{bid}:0"
    assert rows[-1][0].callback_data == f"market:{bid}"


def test_cb_res_non_creator_alerted(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    cb = Callback(f"res:{bid}", BOB)
    run(cb_res(cb))
    assert cb.answers and cb.answers[0][1] is True  # alert shown
    assert ledger.get_bet(bid)["status"] == "open"


def test_cb_res_closed_market_alerted(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.credit(BOB, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    ledger.place_bet(bid, BOB, 0, 1_000_000)
    close_bet(ledger, bid)
    ledger.resolve_bet(bid, 0, ALICE)
    cb = Callback(f"res:{bid}", ALICE)
    run(cb_res(cb))
    assert cb.answers and cb.answers[0][1] is True


def test_cb_res_choose_resolves_and_dms(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    ledger.credit(BOB, 100_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    ledger.place_bet(bid, BOB, 0, 10_000_000)
    close_bet(ledger, bid)
    bot = Bot()
    cb = Callback(f"res:{bid}:0", ALICE, bot=bot)
    run(cb_res(cb))
    assert ledger.get_bet(bid)["status"] == "resolved"
    assert ledger.get_bet(bid)["winner"] == 0
    assert "закрыта" in cb.message.text
    assert any(cid == BOB and "Ты выиграл" in text for cid, text in bot.sent)


def test_cb_res_choose_bad_index_alerted(ledger):
    ledger.credit(ALICE, 50_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    cb = Callback(f"res:{bid}:7", ALICE)
    run(cb_res(cb))
    assert cb.answers and cb.answers[0][1] is True
    assert ledger.get_bet(bid)["status"] == "open"


def test_cb_res_bet_not_found_alerted(ledger):
    cb = Callback("res:999", ALICE)
    run(cb_res(cb))
    assert cb.answers and cb.answers[0][1] is True


# ---------- compact /bets ----------


def test_cmd_bets_compact_listing(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    ledger.credit(BOB, 100_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Вопрос?", ["Да", "Нет"])
    ledger.place_bet(bid, BOB, 0, 10_000_000)
    m = Message("/bets", from_id=ALICE)
    run(cmd_bets(m))
    text = m.answers[0][0]
    assert "Вопрос?" in text and "10 USDC" in text
    assert "Комиссия на выигрыш" not in text  # no full cards, just the listing
    rows = m.answers[0][1].inline_keyboard
    assert rows[0][0].callback_data == f"market:{bid}"
    # The create button is still there; the way back is now the last row, which
    # is what keeps the listing from eating the menu when it opens over it.
    assert [r[0].callback_data for r in rows[:-1]][-1] == "betcreate"
    assert rows[-1][0].callback_data == "menu"


def test_cmd_bets_no_markets_still_has_create_button(ledger):
    m = Message("/bets", from_id=ALICE)
    run(cmd_bets(m))
    rows = m.answers[0][1].inline_keyboard
    assert rows[0][0].callback_data == "betcreate"
    assert rows[-1][0].callback_data == "menu"


def test_cmd_bets_keeps_the_newest_first_order_of_open_bets(ledger):
    """bulk_market_views() returns views in the id order it was handed, which is
    the order open_bets() chose (id DESC). A batched read that reordered the
    list would look correct in every other test and silently shuffle the UI."""
    old = ledger.create_bet(ALICE, "Старый рынок?", ["Да", "Нет"])
    new = ledger.create_bet(ALICE, "Новый рынок?", ["Да", "Нет"])
    m = Message("/bets", from_id=ALICE)
    run(cmd_bets(m))
    text = m.answers[0][0]
    assert text.index("Новый рынок?") < text.index("Старый рынок?")
    rows = m.answers[0][1].inline_keyboard
    assert [r[0].callback_data for r in rows[:2]] == [f"market:{new}", f"market:{old}"]


def test_cmd_bets_queries_do_not_grow_with_the_market_count(ledger):
    """/bets used to call market_view() once per row — four statements each, so a
    ten-market list cost forty queries on every open. bulk_market_views()
    replaces that with a fixed few. Counting statements is the only way to pin
    this down: the rendered text is identical either way."""

    def run_bets():
        return statements_used(ledger, lambda: cmd_bets(Message("/bets", from_id=ALICE)))[1]

    # A market must exist for both runs: with an empty list the handler returns
    # before reading positions, so comparing empty-vs-full would only measure the
    # branch, not the batch.
    ledger.create_bet(ALICE, "Первый рынок?", ["Да", "Нет"])
    first = run_bets()
    for i in range(4):
        ledger.create_bet(ALICE, f"Рынок {i}?", ["Да", "Нет"])
    second = run_bets()
    assert len(second) == len(first), (
        f"/bets cost {len(second) - len(first)} more statements for 4 extra markets"
    )
    assert any("IN (" in q for q in second), "the list reads markets one by one again"


def test_cb_settings_unknown_key_ignored(ledger):
    cb = Callback("set:bogus", ALICE)
    run(cb_settings(cb))  # must not raise, nothing toggled
    assert ledger.get_settings(ALICE)["reaction_tips"]


def test_cb_settings_no_user_ignored(ledger):
    cb = Callback("set:react", ALICE)
    cb.from_user = None
    run(cb_settings(cb))


def test_cb_menu_no_user_ignored(ledger):
    cb = Callback("menu", ALICE)
    cb.from_user = None
    run(cb_menu(cb))


def test_cmd_rain_throttled(ledger, monkeypatch):
    monkeypatch.setattr(handlers._common, "_now", lambda: 1000.0)
    m = Message("/rain 10", from_id=BOB, chat=Chat(id=-1000, type="group"))
    run(cmd_rain(m))
    m2 = Message("/rain 10", from_id=BOB, chat=Chat(id=-1000, type="group"))
    run(cmd_rain(m2))
    assert "Слишком часто" in m2.answers[0][0]


def test_notify_bet_result_unknown_bet(ledger):
    m = Message("/resolve 999 1", from_id=ALICE)
    run(_notify_bet_result(m, 999))  # must not raise
    assert m.bot.sent == []


def test_balance_shows_open_positions(ledger):
    ledger.credit(ALICE, 100_000_000, "deposit")
    bid = ledger.create_bet(ALICE, "Q", ["А", "Б"])
    ledger.place_bet(bid, ALICE, 0, 10_000_000)
    m = Message("/balance")
    run(cmd_balance(m))
    assert "В игре" in m.answers[0][0]
    assert "Потенциальный выигрыш" in m.answers[0][0]


# ---------- paywall ----------


def test_cmd_paywall_help(ledger):
    m = Message("/paywall")
    run(cmd_paywall(m, CommandObject(command="paywall", args=None)))
    assert "Платный контент" in m.answers[0][0]
    assert "/paywall create" in m.answers[0][0]


@pytest.mark.parametrize("lang,needle", [("en", "Paid content"), ("zh", "付费内容")])
def test_paywall_help_follows_the_users_language(ledger, lang, needle):
    """The screen was one hardcoded Russian constant for as long as it existed,
    so a user who had switched the bot to English or Chinese still got a wall of
    Cyrillic back. `check_i18n.py` cannot catch this: the key was never in the
    dictionary to begin with."""
    ledger.set_setting(ALICE, "lang", lang)
    m = Message("/paywall")
    run(cmd_paywall(m, CommandObject(command="paywall", args=None)))
    text = m.answers[0][0]
    assert needle in text
    assert not re.search(r"[а-яА-ЯёЁ]", text), text


def test_paywall_deep_link_card_is_localized(ledger):
    """The buy button and the price label are the first thing a shared Frame
    shows, and they were Russian whatever the buyer's language."""
    ledger.ensure_user(BOB, "bob")
    item_id = ledger.create_paywall(BOB, "Signal", 1_000_000, "content")
    ledger.set_setting(ALICE, "lang", "en")
    m = Message("/start", from_id=ALICE, username="alice")
    run(cmd_start(m, CommandObject(command="start", args=f"paywall_{item_id}")))
    text, kb = m.answers[0]
    assert "Price: <b>1 USDC</b>" in text
    assert not re.search(r"[а-яА-ЯёЁ]", text), text
    labels = [btn.text for row in kb.inline_keyboard for btn in row]
    assert any("Buy for 1 USDC" in label for label in labels), labels


def test_cmd_paywall_create_asks_for_content(ledger):
    m = Message("/paywall create 5 Мой отчёт")
    run(cmd_paywall(m, CommandObject(command="paywall", args="create 5 Мой отчёт")))
    assert "пришли" in m.answers[0][0].lower()
    assert (ALICE, 5_000_000, "Мой отчёт") in [(k, v[0], v[1]) for k, v in handlers._paywall_draft.items()]
    # malformed price
    m2 = Message("/paywall create abc Заголовок")
    run(cmd_paywall(m2, CommandObject(command="paywall", args="create abc Заголовок")))
    assert "Формат" in m2.answers[0][0]
    # cancel
    m3 = Message("/paywall cancel")
    run(cmd_paywall(m3, CommandObject(command="paywall", args="cancel")))
    assert ALICE not in handlers._paywall_draft


def test_cmd_paywall_draft_captures_content(ledger):
    m = Message("/paywall create 5 Мой отчёт")
    run(cmd_paywall(m, CommandObject(command="paywall", args="create 5 Мой отчёт")))
    msg = Message("вот секретный текст контента", from_id=ALICE)
    run(_index_message(msg))
    items = ledger.paywall_items_list()
    assert len(items) == 1
    assert items[0]["title"] == "Мой отчёт"
    assert items[0]["price_micro"] == 5_000_000
    # The list reader no longer carries `content`, so the stored text is checked
    # through the single-item reader the buy path uses.
    assert "content" not in items[0]
    assert ledger.paywall_item(items[0]["id"])["content"] == "вот секретный текст контента"
    # a command cancels the draft
    m = Message("/paywall create 5 Ещё")
    run(cmd_paywall(m, CommandObject(command="paywall", args="create 5 Ещё")))
    cmd = Message("/balance", from_id=ALICE)
    run(_index_message(cmd))
    assert ALICE not in handlers._paywall_draft
    assert len(ledger.paywall_items_list()) == 1


def test_cmd_paywall_draft_rejected_at_item_cap(ledger, monkeypatch):
    from bot import config as cfg

    monkeypatch.setattr(cfg, "PAYWALL_MAX_ITEMS_PER_USER", 1)
    ledger.create_paywall(ALICE, "Первый", 500_000, "x")
    m = Message("/paywall create 5 Второй")
    run(cmd_paywall(m, CommandObject(command="paywall", args="create 5 Второй")))
    msg = Message("контент второго", from_id=ALICE)
    run(_index_message(msg))
    assert "Лимит" in msg.answers[0][0]
    assert ALICE not in handlers._paywall_draft
    assert len(ledger.paywall_items_list()) == 1


def test_cmd_paywall_list_and_buy(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    ledger.credit(BOB, 10_000_000, "deposit")
    item_id = ledger.create_paywall(BOB, "Пост", 400_000, "секретный контент")

    m = Message("/paywall list", from_id=ALICE)
    run(cmd_paywall(m, CommandObject(command="paywall", args="list")))
    assert f"#{item_id}" in m.answers[0][0]
    assert "0.4 USDC" in m.answers[0][0]

    m2 = Message(f"/paywall buy {item_id}", from_id=ALICE)
    run(cmd_paywall(m2, CommandObject(command="paywall", args=f"buy {item_id}")))
    assert "секретный контент" in m2.answers[0][0]
    assert ledger.user_view(ALICE)["balance_micro"] == 9_600_000

    # already bought -> content shown again for free
    m3 = Message(f"/paywall buy {item_id}", from_id=ALICE)
    run(cmd_paywall(m3, CommandObject(command="paywall", args=f"buy {item_id}")))
    assert "Уже куплено" in m3.answers[0][0]
    assert ledger.user_view(ALICE)["balance_micro"] == 9_600_000

    # unknown item
    m4 = Message("/paywall buy 999", from_id=ALICE)
    run(cmd_paywall(m4, CommandObject(command="paywall", args="buy 999")))
    assert "не найден" in m4.answers[0][0]


def test_cmd_paywall_list_sends_one_message(ledger):
    ledger.ensure_user(BOB, "bob")
    item_id = ledger.create_paywall(BOB, "Пост", 400_000, "секретный контент")
    m = Message("/paywall list", from_id=ALICE)
    run(cmd_paywall(m, CommandObject(command="paywall", args="list")))
    assert len(m.answers) == 1, "list must send exactly one message"
    text = m.answers[0][0]
    assert f"#{item_id}" in text
    assert "0.4 USDC" in text
    assert "Купить: /paywall buy" in text


def test_cmd_paywall_list_reads_ownership_once_whatever_the_post_count(ledger):
    """The ✓ marker used to cost one paywall_purchased() per post — so opening the
    list was a query for every post any user ever put up for sale, each one behind
    the ledger lock."""

    def list_statements():
        return statements_used(
            ledger,
            lambda: cmd_paywall(
                Message("/paywall list", from_id=ALICE),
                CommandObject(command="paywall", args="list"),
            ),
        )[1]

    ledger.ensure_user(BOB, "bob")
    ledger.credit(ALICE, 10_000_000, "deposit")
    bought = ledger.create_paywall(BOB, "Купленный пост", 400_000, "контент")
    assert ledger.buy_paywall(ALICE, bought) == "ok"
    first = list_statements()
    for i in range(4):
        assert ledger.create_paywall(BOB, f"Пост {i}", 100_000 + i, "контент")
    second = list_statements()
    assert len(second) == len(first), (
        f"/paywall list cost {len(second) - len(first)} more statements for 4 extra posts"
    )
    assert any("IN (" in q for q in second), "the list checks ownership post by post"

    m = Message("/paywall list", from_id=ALICE)
    run(cmd_paywall(m, CommandObject(command="paywall", args="list")))
    text = m.answers[0][0]
    lines = {l.split(" ")[0]: l for l in text.split("\n") if l.startswith("#")}
    assert len(lines) == 5
    # Parity with the single-row reader the batch replaced, post by post.
    for r in ledger.paywall_items_list():
        assert ("✓" in lines[f"#{r['id']}"]) == bool(ledger.paywall_purchased(r["id"], ALICE))
    assert sum("✓" in l for l in lines.values()) == 1


def test_cmd_paywall_list_shows_a_page_and_says_so(ledger):
    """/paywall list used to render every post on sale. Telegram hard-caps a text
    message at 4096 characters and an over-long answer is not trimmed by the server —
    the send is refused and the user receives nothing at all. So the list is a page
    of the newest posts, and it says how many it shows."""
    from bot import config as cfg
    from bot.handlers.paywall import TG_MESSAGE_MAX

    ledger.ensure_user(BOB, "bob")
    for i in range(cfg.PAYWALL_LIST_MAX + 5):
        assert ledger.create_paywall(BOB, f"Пост {i}", 100_000 + i, "контент")

    m = Message("/paywall list", from_id=ALICE)
    run(cmd_paywall(m, CommandObject(command="paywall", args="list")))
    assert len(m.answers) == 1
    text = m.answers[0][0]
    shown = {int(l.split(" ")[0][1:]) for l in text.split("\n") if l.startswith("#")}
    assert len(shown) == cfg.PAYWALL_LIST_MAX
    all_ids = sorted(int(r["id"]) for r in ledger.paywall_items_list())
    assert shown == set(all_ids[-cfg.PAYWALL_LIST_MAX:])  # the newest, none older
    assert str(cfg.PAYWALL_LIST_MAX) in text
    assert len(text) <= TG_MESSAGE_MAX


def test_cmd_paywall_list_trims_to_what_telegram_accepts(ledger):
    """The row cap alone does not guarantee the page fits: titles are user-written
    and html.escape can turn one 120-character title into 600 characters, so a page
    well inside PAYWALL_LIST_MAX can still cross 4096 and be rejected outright."""
    from bot.handlers.paywall import TG_MESSAGE_MAX

    ledger.ensure_user(BOB, "bob")
    ids = [ledger.create_paywall(BOB, "&" * 120, 100_000 + i, "контент") for i in range(8)]

    m = Message("/paywall list", from_id=ALICE)
    run(cmd_paywall(m, CommandObject(command="paywall", args="list")))
    text = m.answers[0][0]
    assert len(text) <= TG_MESSAGE_MAX
    shown = {int(l.split(" ")[0][1:]) for l in text.split("\n") if l.startswith("#")}
    assert 1 <= len(shown) < 8, "the page was not trimmed to fit"
    assert max(ids) in shown  # trimming drops the older posts, never the newest
    assert min(ids) not in shown


def test_paywall_list_shown_renders_in_every_language():
    from bot import i18n

    for lang in ("ru", "en", "zh"):
        msg = i18n.t(lang, "paywall_list_shown", n=20)
        assert "20" in msg
        assert "{n}" not in msg


def test_on_menu_paywall_list_shows_posts(ledger):
    ledger.ensure_user(BOB, "bob")
    item_id = ledger.create_paywall(BOB, "Пост", 400_000, "секретный контент")
    cb = Callback("paywall_list", ALICE)
    run(on_menu(cb))
    text = cb.message.text
    assert f"#{item_id}" in text
    assert "0.4 USDC" in text
    assert "Купить: /paywall buy" in text


def test_oc_registry_warn_placeholders():
    from bot import i18n
    for lang in ("ru", "en", "zh"):
        msg = i18n.t(lang, "oc_registry_warn", err="db down", id2=42)
        assert "db down" in msg
        assert "42" in msg


def test_cmd_paywall_buy_insufficient(ledger):
    ledger.credit(ALICE, 100_000, "deposit")
    item_id = ledger.create_paywall(BOB, "Дорого", 500_000, "x")
    m = Message(f"/paywall buy {item_id}", from_id=ALICE)
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"buy {item_id}")))
    assert "Недостаточно" in m.answers[0][0]
    assert ledger.user_view(ALICE)["balance_micro"] == 100_000


def test_cmd_paywall_rejects_overlong_title(ledger):
    m = Message(f"/paywall create 5 {'x' * 200}")
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"create 5 {'x' * 200}")))
    assert "слишком длинный" in m.answers[0][0]
    assert ALICE not in handlers._paywall_draft


def test_cmd_paywall_rejects_overlong_content(ledger):
    m = Message("/paywall create 5 Мой отчёт")
    run(cmd_paywall(m, CommandObject(command="paywall", args="create 5 Мой отчёт")))
    msg = Message("y" * 5000, from_id=ALICE)
    run(_index_message(msg))
    assert "слишком длинный" in msg.answers[0][0]
    assert ALICE not in handlers._paywall_draft
    assert ledger.paywall_items_list() == []


def test_cmd_paywall_owner_cannot_buy_own_post(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    item_id = ledger.create_paywall(ALICE, "Мой пост", 500_000, "секрет")
    m = Message(f"/paywall buy {item_id}", from_id=ALICE)
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"buy {item_id}")))
    assert "твой пост" in m.answers[0][0]
    assert ledger.user_view(ALICE)["balance_micro"] == 10_000_000


def test_paywall_kinds_in_history_text(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    ledger.credit(BOB, 10_000_000, "deposit")
    item_id = ledger.create_paywall(BOB, "Пост", 400_000, "секретный контент")
    ledger.buy_paywall(ALICE, item_id)
    txt = run(_history_text(ALICE))
    assert "платный контент" in txt
    txt_bob = run(_history_text(BOB))
    assert "продажа" in txt_bob


# ---------- channel paywall ----------

CHANNEL_ID = -100123


def _channel_message(text, chat_type="channel", from_id=ALICE, bot=None):
    return Message(text, from_id=from_id, bot=bot, chat=Chat(id=CHANNEL_ID, type=chat_type))


def test_paywall_channel_requires_channel_and_admin(ledger):
    bot = ChannelBot(members={ALICE: "creator", 123456: "administrator"})
    # not inside a channel -> refused
    m = Message("/paywall channel 5", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args="channel 5")))
    assert "в самом канале" in m.answers[0][0]
    # bot is not an admin -> refused
    bot2 = ChannelBot(members={ALICE: "creator"})
    m2 = _channel_message("/paywall channel 5", bot=bot2)
    run(cmd_paywall(m2, CommandObject(command="paywall", args="channel 5")))
    assert "админом канала" in m2.answers[0][0]
    # user is not an admin -> refused
    bot3 = ChannelBot(members={ALICE: "member", 123456: "administrator"})
    m3 = _channel_message("/paywall channel 5", bot=bot3)
    run(cmd_paywall(m3, CommandObject(command="paywall", args="channel 5")))
    assert "Только админ" in m3.answers[0][0]


def test_paywall_channel_enable_and_disable(ledger):
    bot = ChannelBot(members={ALICE: "creator", 123456: "administrator"})
    m = _channel_message("/paywall channel 5", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args="channel 5")))
    assert "продаётся" in m.answers[0][0]
    ch = ledger.paywall_channel(CHANNEL_ID)
    assert ch["owner_tg"] == ALICE
    assert ch["price_micro"] == 5_000_000
    # malformed price
    m2 = _channel_message("/paywall channel abc", bot=bot)
    run(cmd_paywall(m2, CommandObject(command="paywall", args="channel abc")))
    assert "Формат" in m2.answers[0][0]
    # disable
    m3 = _channel_message("/paywall channel off", bot=bot)
    run(cmd_paywall(m3, CommandObject(command="paywall", args="channel off")))
    assert "выключена" in m3.answers[0][0]
    assert ledger.paywall_channel(CHANNEL_ID) is None


def test_paywall_subscribe_new_member_gets_invite(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.set_paywall_channel(CHANNEL_ID, BOB, 5_000_000)
    bot = ChannelBot(members={BOB: "creator", 123456: "administrator"})  # ALICE is 'left'
    m = Message(f"/paywall subscribe {CHANNEL_ID}", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"subscribe {CHANNEL_ID}")))
    assert "Жми ссылку" in m.answers[0][0]
    assert bot.invites and bot.invites[0][0] == CHANNEL_ID and bot.invites[0][1] == 1
    assert ledger.user_view(ALICE)["balance_micro"] == 5_000_000
    assert ledger.user_view(BOB)["balance_micro"] == 5_000_000
    assert ledger.channel_subscription(CHANNEL_ID, ALICE) is not None
    # owner got a sale notification
    assert any("подписка" in t for _, t in bot.sent)


def test_paywall_subscribe_member_extends(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.set_paywall_channel(CHANNEL_ID, BOB, 5_000_000)
    bot = ChannelBot(members={ALICE: "member", BOB: "creator", 123456: "administrator"})
    m = Message(f"/paywall subscribe {CHANNEL_ID}", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"subscribe {CHANNEL_ID}")))
    assert "продлён" in m.answers[0][0]
    assert bot.invites == []  # already inside — no invite link
    assert ledger.channel_subscription(CHANNEL_ID, ALICE) is not None


def test_paywall_subscribe_admin_and_unknown(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.set_paywall_channel(CHANNEL_ID, ALICE, 5_000_000)
    bot = ChannelBot(members={ALICE: "creator", 123456: "administrator"})
    # admin of the channel does not need a subscription
    m = Message(f"/paywall subscribe {CHANNEL_ID}", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"subscribe {CHANNEL_ID}")))
    assert "админ" in m.answers[0][0]
    # channel not for sale
    m2 = Message("/paywall subscribe -999", bot=bot)
    run(cmd_paywall(m2, CommandObject(command="paywall", args="subscribe -999")))
    assert "не продаётся" in m2.answers[0][0]
    # unknown username
    m3 = Message("/paywall subscribe nonexistent", bot=bot)
    bot3 = ChannelBot(members={ALICE: "member"})
    run(cmd_paywall(m3, CommandObject(command="paywall", args="subscribe nonexistent")))
    # insufficient funds
    ledger.credit(BOB, 100_000, "deposit")
    ledger.set_paywall_channel(CHANNEL_ID, BOB, 5_000_000)
    m4 = Message("/paywall subscribe nonexistent2", from_id=BOB, bot=ChannelBot())
    run(cmd_paywall(m4, CommandObject(command="paywall", args="subscribe nonexistent2")))


def test_paywall_subscribe_insufficient(ledger):
    ledger.credit(ALICE, 100_000, "deposit")
    ledger.set_paywall_channel(CHANNEL_ID, BOB, 5_000_000)
    bot = ChannelBot(members={ALICE: "left", BOB: "creator", 123456: "administrator"})
    m = Message(f"/paywall subscribe {CHANNEL_ID}", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"subscribe {CHANNEL_ID}")))
    assert "Недостаточно" in m.answers[0][0]
    assert ledger.user_view(ALICE)["balance_micro"] == 100_000


def test_paywall_subscribe_owner_self_blocked(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.set_paywall_channel(CHANNEL_ID, ALICE, 5_000_000)

    class BrokenBot(ChannelBot):
        async def get_chat_member(self, chat_id, user_id):
            raise Exception("api down")  # member check fails -> falls through to ledger

    m = Message(f"/paywall subscribe {CHANNEL_ID}", from_id=ALICE, bot=BrokenBot())
    run(cmd_paywall(m, CommandObject(command="paywall", args=f"subscribe {CHANNEL_ID}")))
    assert "твой канал" in m.answers[0][0]
    assert ledger.user_view(ALICE)["balance_micro"] == 10_000_000
    assert ledger.channel_subscription(CHANNEL_ID, ALICE) is None


def test_paywall_channels_lists_my_subs(ledger):
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.set_paywall_channel(CHANNEL_ID, BOB, 5_000_000)
    bot = ChannelBot(members={BOB: "creator", 123456: "administrator"})
    m = Message("/paywall channels", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args="channels")))
    assert "Paid Channel" in m.answers[0][0]
    assert "5 USDC/30д" in m.answers[0][0]
    m2 = Message("/paywall subscribe " + str(CHANNEL_ID), bot=bot)
    run(cmd_paywall(m2, CommandObject(command="paywall", args="subscribe " + str(CHANNEL_ID))))
    m3 = Message("/paywall channels", bot=bot)
    run(cmd_paywall(m3, CommandObject(command="paywall", args="channels")))
    assert "✓" in m3.answers[0][0]


def test_paywall_owner_notification_uses_the_owner_language(ledger):
    """The seller's receipt was built with a hardcoded 'ru', so an English or Chinese
    owner was told about money they had earned in a language they never picked. The
    buyer's language cannot decide it either — the message goes to the seller."""
    ledger.credit(ALICE, 10_000_000, "deposit")
    ledger.set_setting(BOB, "lang", "en")
    ledger.set_paywall_channel(CHANNEL_ID, BOB, 5_000_000)
    bot = ChannelBot(members={BOB: "creator", 123456: "administrator"})
    m = Message("/paywall subscribe " + str(CHANNEL_ID), bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args="subscribe " + str(CHANNEL_ID))))
    notice = [text for cid, text in bot.sent if cid == BOB]
    assert len(notice) == 1
    assert "subscription to channel" in notice[0]
    assert "подписка" not in notice[0]


def test_paywall_channels_advertise_the_real_period(ledger):
    """The listing line read "30д" whatever the channel actually sold access for, so
    a weekly channel advertised a monthly price."""
    ledger.set_paywall_channel(CHANNEL_ID, BOB, 5_000_000, 7)
    bot = ChannelBot()
    m = Message("/paywall channels", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args="channels")))
    text = m.answers[0][0]
    assert "5 USDC/7д" in text
    assert "30д" not in text


def test_paywall_channels_reads_subs_and_lang_once_whatever_the_channel_count(ledger):
    """/paywall channels asked two things per channel: the subscription row, and a
    settings query for the language. Both are now fixed-cost — the language is read
    once by the dispatcher and passed down, the subscriptions in one bulk read."""

    def channel_statements():
        bot = ChannelBot(members={BOB: "creator", 123456: "administrator"})
        return statements_used(
            ledger,
            lambda: cmd_paywall(
                Message("/paywall channels", bot=bot),
                CommandObject(command="paywall", args="channels"),
            ),
        )[1]

    ledger.credit(ALICE, 20_000_000, "deposit")
    assert ledger.set_paywall_channel(-1001, BOB, 500_000)
    assert ledger.set_paywall_channel(-1002, BOB, 500_000)
    assert ledger.subscribe_channel(-1001, ALICE) == "ok"
    first = channel_statements()
    # BOB stops at the per-owner cap, so the sixth channel belongs to someone else.
    for chat in (-1003, -1004, -1005):
        assert ledger.set_paywall_channel(chat, BOB, 500_000)
    assert ledger.set_paywall_channel(-1006, 2003, 500_000)
    assert ledger.subscribe_channel(-1005, ALICE) == "ok"
    second = channel_statements()
    assert len(second) == len(first), (
        f"/paywall channels cost {len(second) - len(first)} more statements for 4 extra channels"
    )
    assert any("IN (" in q for q in second), "the list reads subscriptions channel by channel"
    assert sum("paywall_subscriptions" in q for q in second) == 1
    assert sum("FROM user_settings" in q for q in second) == 1

    bot = ChannelBot()
    m = Message("/paywall channels", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args="channels")))
    lines = [l for l in m.answers[0][0].split("\n") if l.startswith("•")]
    assert len(lines) == 6
    assert sum("✓" in l for l in lines) == 2  # -1001 and -1005, nobody else's


def test_paywall_channels_pages_and_trims_to_fit(ledger):
    """/paywall channels had the same unbounded render as the post list, and worse:
    every row it builds asks Telegram for that channel's title, so an oversized page
    was a page of round trips ending in a send the server refuses."""
    from bot import config as cfg
    from bot.handlers.paywall import TG_MESSAGE_MAX

    page = cfg.PAYWALL_LIST_MAX
    for i in range(page + 3):
        # one owner each: the per-owner channel cap is far below the page size
        assert ledger.set_paywall_channel(-2000 - i, 4000 + i, 500_000)
    bot = ChannelBot()
    m = Message("/paywall channels", bot=bot)
    run(cmd_paywall(m, CommandObject(command="paywall", args="channels")))
    assert len(m.answers) == 1
    text = m.answers[0][0]
    assert len([l for l in text.split("\n") if l.startswith("•")]) == page
    assert str(page) in text  # the page says how many it shows
    # one get_chat per rendered row, no more
    assert len(bot.chat_calls) == page

    wide = ChannelBot(title="&" * 120)
    m2 = Message("/paywall channels", bot=wide)
    run(cmd_paywall(m2, CommandObject(command="paywall", args="channels")))
    text2 = m2.answers[0][0]
    assert len(text2) <= TG_MESSAGE_MAX
    rows = [l for l in text2.split("\n") if l.startswith("•")]
    assert 1 <= len(rows) < page, "the page was not trimmed to fit"


# ---------- per-user wallets ----------


def test_wallet_creates_and_shows_address(ledger):
    m = Message("/wallet", from_id=ALICE)
    run(cmd_wallet(m))
    assert "0x" in m.answers[0][0]
    addr = ledger.wallet_address(ALICE)
    assert addr and addr.startswith("0x") and len(addr) == 42


def test_wallet_list_slots_and_create_button_are_localized(ledger):
    """/wallet and the post-switch refresh each built this screen from their own
    copy of the same twenty lines, and both copies hardcoded «Слот» and
    «Создать» — so the two screens could (and did) drift, and neither followed
    the user's language."""
    from bot.handlers.wallet import _wallet_list_view

    ledger.set_setting(ALICE, "lang", "en")
    wallets = ledger.get_wallets(ALICE)
    assert not wallets
    run(cmd_wallet(Message("/wallet", from_id=ALICE)))
    wallets = ledger.get_wallets(ALICE)
    text, kb = _wallet_list_view(wallets, "en")
    assert "Slot 1:" in text
    assert not re.search(r"[а-яА-ЯёЁ]", text), text
    labels = [btn.text for row in kb for btn in row]
    assert any(label.startswith("+ Create (") for label in labels), labels

    # The command renders through the same helper, so the list and the
    # post-switch refresh cannot disagree: same lines, same language.
    m = Message("/wallet", from_id=ALICE)
    run(cmd_wallet(m))
    answer = m.answers[-1][0]
    for line in text.splitlines():
        assert line in answer, line


def test_wallet_export_returns_key_and_seed(ledger):
    m = Message("/wallet export", from_id=ALICE)
    run(cmd_wallet(m))
    text = m.answers[0][0]
    assert "0x" in text
    assert "Экспорт приватного ключа" in text  # security notice


def test_wallet_encrypted_at_rest(ledger):
    run(cmd_wallet(Message("/wallet", from_id=ALICE)))
    row = ledger.get_wallet(ALICE)
    from bot import wallets as wmod

    assert wmod.decrypt(row["key_enc"]).startswith("0x")
    assert len(wmod.decrypt(row["seed_enc"]).split()) == 12
    assert row["key_enc"] != wmod.decrypt(row["key_enc"])  # not plaintext


def test_wallet_export_is_stable(ledger):
    run(cmd_wallet(Message("/wallet", from_id=ALICE)))
    first = ledger.get_wallet(ALICE)["address"]
    run(cmd_wallet(Message("/wallet", from_id=ALICE)))
    assert ledger.wallet_address(ALICE) == first  # no regeneration


def test_import_seed_attaches_existing_wallet(ledger):
    from eth_account import Account

    Account.enable_unaudited_hdwallet_features()
    acct, mnemonic = Account.create_with_mnemonic()
    m = Message(f"/import {mnemonic}", from_id=ALICE)
    run(cmd_import(m))
    assert ledger.wallet_address(ALICE).lower() == acct.address.lower()
    row = ledger.get_wallet(ALICE)
    from bot import wallets as wmod

    assert wmod.decrypt(row["key_enc"]).lower() == ("0x" + acct.key.hex()).lower()


def test_import_rejects_bad_seed(ledger):
    m = Message("/import one two three", from_id=ALICE)
    run(cmd_import(m))
    assert "12 или 24" in m.answers[0][0]
    assert ledger.wallet_address(ALICE) is None


def test_import_rejects_taken_wallet(ledger):
    from eth_account import Account

    Account.enable_unaudited_hdwallet_features()
    acct, mnemonic = Account.create_with_mnemonic()
    run(cmd_import(Message(f"/import {mnemonic}", from_id=ALICE)))
    m2 = Message(f"/import {mnemonic}", from_id=BOB)
    run(cmd_import(m2))
    assert "другому пользователю" in m2.answers[0][0]
    assert ledger.wallet_address(BOB) is None


def test_import_rejects_switching_existing_wallet(ledger):
    from eth_account import Account

    Account.enable_unaudited_hdwallet_features()
    run(cmd_wallet(Message("/wallet", from_id=ALICE)))
    acct, mnemonic = Account.create_with_mnemonic()
    m = Message(f"/import {mnemonic}", from_id=ALICE)
    run(cmd_import(m))
    assert "уже есть кошелёк" in m.answers[0][0]
    assert ledger.wallet_address(ALICE) != acct.address


def test_export_owner_only(ledger, monkeypatch):
    from bot import config as cfg

    monkeypatch.setattr(cfg, "ADMIN_TG_ID", BOB)
    m = Message("/export", from_id=ALICE)
    run(cmd_export(m))
    assert "Только владелец" in m.answers[0][0]
    m2 = Message("/export", from_id=BOB)
    run(cmd_export(m2))
    assert "Hot wallet" in m2.answers[0][0]


def test_deposit_has_disclaimer(ledger):
    m = Message("/deposit", from_id=ALICE)
    run(cmd_deposit(m))
    assert m.photos  # QR is sent
    caption = m.photos[0][1]
    assert "Дисклеймер" in caption
    assert "кастодиальный" in caption


# Commands the dispatcher answers but the user menu must not list: /start is
# Telegram's own entry point, the rest are gated on OWNER_ID / ADMIN_TG_ID or the
# oracle role, so autocompleting them would only invite "not authorized".
OPERATOR_COMMANDS = {"start", "agent", "admin", "broadcast", "oc_resolve"}


def test_every_user_command_is_in_the_menu():
    """/oc_buy, /oc_create, /oc_sell, /oc_redeem and /ask worked for weeks without
    ever appearing in Telegram's command list or in the website's command table,
    because the menu is a separate list from the handlers. Enumerate what the
    dispatcher actually answers and compare it with what is published."""
    from aiogram.filters import Command

    from bot.commands_catalog import BOT_COMMAND_SPECS
    from bot.handlers import router

    handled = set()
    for handler in router.message.handlers:
        for flt in (handler.filters or []):
            cb = getattr(flt, "callback", None)
            if isinstance(cb, Command):
                handled.update(
                    (c.command if hasattr(c, "command") else str(c)).lstrip("/")
                    for c in cb.commands
                )
    menu = {name for name, _, _group in BOT_COMMAND_SPECS}
    assert handled - OPERATOR_COMMANDS <= menu
    assert menu <= handled


def test_readme_documents_every_menu_command():
    """A command that ships in the Telegram menu but appears in no README is a
    command nobody but the bot knows about. Checked against the whole file, not a
    fixed section, so the README can be reorganised freely."""
    import re
    from pathlib import Path

    from bot.commands_catalog import BOT_COMMAND_SPECS

    readme = Path(__file__).resolve().parents[1].joinpath("README.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"`/([a-z_]+)", readme))
    missing = sorted(name for name, _, _group in BOT_COMMAND_SPECS if name not in documented)
    assert not missing, f"README never mentions: {missing}"


def test_every_registered_handler_is_the_coroutine_telegram_calls():
    """Extracting a shared helper out of a command once left the router decorator
    attached to the helper: `/oc_create` answered nothing, because aiogram called
    `def _create_hint(lang)` with a Message. The command inventory above cannot
    see that — the filter still names the right command, only the function under
    it is the wrong one. So measure the callable instead: a coroutine, whose first
    parameter is the event aiogram hands it."""
    import asyncio
    import inspect

    from aiogram import types

    from bot.handlers import router

    surfaces = (
        ('message', router.message.handlers, types.Message),
        ('callback_query', router.callback_query.handlers, types.CallbackQuery),
    )
    for kind, group, event in surfaces:
        assert group, f"the router registered no {kind} handlers at all"
        for h in group:
            func = h.callback
            assert asyncio.iscoroutinefunction(func), (
                f"{kind} handler {func.__qualname__} is not a coroutine — "
                f"aiogram cannot await it"
            )
            params = list(inspect.signature(func).parameters.values())
            assert params and params[0].annotation is not inspect.Parameter.empty, (
                f"{kind} handler {func.__qualname__} does not declare the event it answers"
            )
            first = params[0].annotation
            assert isinstance(first, type) and issubclass(first, event), (
                f"{kind} handler {func.__qualname__} is annotated for {first}, "
                f"not {event.__name__}"
            )


def test_every_menu_button_has_a_handler():
    """The main keyboard is assembled from one list and the callback routes from
    another: «Платные посты» shipped callback_data="paywall" while the handler
    listens for "paywall_list", so that button did nothing when tapped. Resolve
    every callback_data in the menu against the router's filters, for all
    languages, because the labels are translated but the data is not."""
    from types import SimpleNamespace

    from bot import i18n
    from bot.handlers import router
    from bot.handlers._common import _menu_kb, _more_kb

    def matches(flt, data):
        try:
            return bool(flt.callback(SimpleNamespace(data=data)))
        except Exception:
            return False

    def handled(data):
        return any(not h.filters or all(matches(f, data) for f in h.filters)
                   for h in router.callback_query.handlers)

    for lang in i18n.LANGS:
        buttons = [btn
                   for keyboard in (_menu_kb(lang), _more_kb(lang))
                   for row in keyboard.inline_keyboard
                   for btn in row]
        assert buttons, lang
        for btn in buttons:
            if btn.callback_data:
                assert handled(btn.callback_data), f"{lang}: {btn.callback_data} has no handler"


def test_every_i18n_key_the_python_code_references_exists():
    """`i18n.t()` raises on a missing key, so a typo is a crash in whichever
    screen hits it — and in the no-model answer path the KeyError was caught by
    a broad `except` and shown to the user as "database unavailable", which is
    how this class of bug hides.

    Three references in bot/handlers/breakthrough.py were dead this way and are
    now pointed at the keys that do exist.
    """
    import re
    from pathlib import Path

    from bot.i18n import STRINGS

    root = Path(__file__).resolve().parents[1]
    pattern = re.compile(r"""i18n\.t\(\s*[^,]+,\s*['"]([a-z0-9_]+)['"]""")
    missing: dict[str, list[str]] = {}
    for package in ("bot", "web", "agent"):
        for source in (root / package).rglob("*.py"):
            if source.name == "i18n.py":
                continue
            keys = set(pattern.findall(source.read_text(encoding="utf-8-sig")))
            dead = sorted(keys - STRINGS.keys())
            if dead:
                missing[source.relative_to(root).as_posix()] = dead
    assert not missing, missing


def test_every_i18n_call_passes_the_placeholders_its_string_needs():
    """`i18n.t()` interpolates on every call, so a missing kwarg is not a blank
    space — it is a KeyError in front of a user. `/subscribe` answered an unknown
    nickname with exactly that: the string says «Не нашёл @{user}», the call passed
    nothing. Placeholders are read from `bot/i18n.py` and the arguments from the
    AST of every call site, so neither side is assumed."""
    import ast
    from pathlib import Path

    from bot import i18n

    root = Path(__file__).resolve().parents[1]
    offenders = []
    for pkg in ("bot", "web", "agent", "deploy", "scripts"):
        for path in sorted((root / pkg).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if fname != "t" or len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
                    continue
                key = node.args[1].value
                if not isinstance(key, str) or key not in i18n.STRINGS:
                    continue
                if any(kw.arg is None for kw in node.keywords):
                    continue  # **kwargs — resolvable only at runtime
                passed = {kw.arg for kw in node.keywords if kw.arg}
                want = {
                    name
                    for text in i18n.STRINGS[key].values()
                    for name in re.findall(r"\{([a-zA-Z_][a-zA-Z0-9_]*)", text)
                }
                missing = want - passed
                if missing:
                    rel = path.relative_to(root).as_posix()
                    offenders.append(f"{rel}:{node.lineno}: t('{key}') needs {sorted(missing)}")
    assert not offenders, "\n".join(offenders)


def test_cmd_subscribe_resolves_the_peer(ledger, monkeypatch):
    """/subscribe had no test at all, which is how it shipped calling a Ledger
    method that does not exist. The nickname in the argument has to become the
    peer's tg_id, and the schedule has to be written for that id."""
    from bot.handlers import _common as common
    from bot.handlers.breakthrough import cmd_subscribe
    from bot.recurring import RecurringPaymentStore

    # A fresh store: the module singleton's asyncio.Lock binds to the loop of the
    # first test that awaits it, and every later `asyncio.run` would fail on it.
    monkeypatch.setattr(common, "recurring", RecurringPaymentStore("."))
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")

    for amount in ("0.0000001", "5.0000001"):
        run(cmd_subscribe(Message(f"/subscribe @bob {amount} daily")))
        assert ledger.recurring_list_for_user(ALICE) == []

    args = "@bob 5 daily"
    m = Message(f"/subscribe {args}")
    run(cmd_subscribe(m))

    text = m.answers[0][0]
    assert "@bob" in text and "5 USDC" in text, text
    rows = ledger.recurring_list_for_user(ALICE)
    assert [int(r["to_tg_id"]) for r in rows] == [BOB]
    assert int(rows[0]["amount_micro"]) == 5_000_000


def test_cmd_subscribe_unknown_nickname_names_it_back(ledger):
    """The reply quotes the nickname, so the call has to pass `user=` — with no
    argument `i18n.t` raised KeyError and an unknown @ghost became a crash."""
    from bot.handlers.breakthrough import cmd_subscribe

    ledger.credit(ALICE, 50_000_000, "deposit")

    args = "@ghost 5 daily"
    m = Message(f"/subscribe {args}")
    run(cmd_subscribe(m))

    assert "ghost" in m.answers[0][0], m.answers
    assert ledger.recurring_list_for_user(ALICE) == []


def test_cmd_subscriptions_shows_the_peer_by_username(ledger, monkeypatch):
    """/subscriptions read the peer row through another Ledger method that never
    existed; the list is only useful if it names who is being paid."""
    from bot.handlers import _common as common
    from bot.handlers.breakthrough import cmd_subscribe, cmd_subscriptions
    from bot.recurring import RecurringPaymentStore

    monkeypatch.setattr(common, "recurring", RecurringPaymentStore("."))
    ledger.credit(ALICE, 50_000_000, "deposit")
    ledger.ensure_user(BOB, "bob")
    run(cmd_subscribe(Message("/subscribe @bob 5 daily")))

    m = Message("/subscriptions")
    run(cmd_subscriptions(m))
    listing = m.answers[0][0]
    assert "@bob" in listing, listing

    # /cancelsub is only reachable if the list prints the id it demands.
    payment_id = ledger.recurring_list_for_user(ALICE)[0]["id"]
    assert payment_id in listing, listing
    from bot.handlers.breakthrough import cmd_cancel_sub

    run(cmd_cancel_sub(Message(f"/cancelsub {payment_id}")))
    assert ledger.recurring_list_for_user(ALICE)[0]["active"] is False



MONEY_FORMATTERS = ("_fmt(", "_usd(")


def test_no_pre_formatted_money_is_handed_a_numeric_placeholder():
    """`_fmt()` returns text ("5", "1,75"), and `"{amount:.2f}"` refuses text with
    `ValueError: Unknown format code 'f'`. `/subscribe` and `/claim` hit exactly
    that: the debit succeeded and the reply raised, so the broad `except` answered
    with a format-hint card and the feature looked broken forever. A placeholder
    that asks for a numeric format never gets a formatter's output."""
    import ast
    from pathlib import Path

    import bot.i18n as i18n

    root = Path(__file__).resolve().parents[1]
    offenders = []
    for pkg in ("bot", "web", "agent", "deploy", "scripts"):
        for path in sorted((root / pkg).rglob("*.py")):
            source = path.read_text(encoding="utf-8-sig")
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if fname != "t" or len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
                    continue
                key = node.args[1].value
                table = i18n.STRINGS.get(key) if isinstance(key, str) else None
                if not table:
                    continue
                numeric = {
                    name for text in table.values()
                    for name, spec in re.findall(r"\{([a-zA-Z_]\w*):([^{}]+)\}", text)
                    if any(code in spec for code in "fedg")
                }
                for kw in node.keywords:
                    if kw.arg not in numeric:
                        continue
                    expr = ast.get_source_segment(source, kw.value) or ""
                    if any(formatter in expr for formatter in MONEY_FORMATTERS):
                        rel = path.relative_to(root).as_posix()
                        offenders.append(f"{rel}:{node.lineno}: t('{key}', {kw.arg}={expr[:40]})")
    assert not offenders, "\n".join(offenders)
USER_TEXT_FIELDS = {"username", "to_username", "name", "full_name", "first_name",
                    "question", "label", "memo", "title", "symbol",
                    "addr", "to_addr", "from_addr", "active_addr"}
ESCAPERS = ("_h(", "_esc(", "esc(", "escape(", "quote_plus(")


def _assignment_hops(tree: ast.Module, source: str) -> dict[str, list[str]]:
    """`name -> every expression assigned to it in this module`, for the hop the
    escaper sometimes takes one line before the call."""
    hops: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = ast.get_source_segment(source, node.value) or ""
            for target in targets:
                if isinstance(target, ast.Name):
                    hops.setdefault(target.id, []).append(value)
    return hops


def _carries_escaper(expr: str, hops: dict[str, list[str]], seen: frozenset = frozenset()) -> bool:
    """Whether an argument expression passes through an escaper, following a bare name
    through its assignments.

    `to_addr = common._h(info['to'] or 'contract creation')` two lines above
    `t(lang, 'tx_info', to_addr=to_addr)` is escaped, and a reader that looked only at the
    argument would report it raw. Every write of that name has to carry the escaper,
    because one raw assignment is enough to make the card unsafe. A name with no
    assignment in the module — a parameter — is not proof of escaping either: that is the
    call site the law is asking to wrap.
    """
    if any(escaper in expr for escaper in ESCAPERS):
        return True
    name = expr.strip()
    if not re.fullmatch(r"[A-Za-z_]\w*", name) or name in seen:
        return False
    writes = hops.get(name)
    if not writes:
        return False
    return all(_carries_escaper(write, hops, seen | {name}) for write in writes)


def test_user_text_reaching_an_html_reply_is_escaped():
    """The bot sends `parse_mode=HTML` on every message, so a nickname or a token
    name with `<`/`&` in it either makes Telegram refuse the message (the action
    already happened) or injects markup into the card. `/subscribe` and
    `/createtoken` interpolated both raw. Any i18n argument that carries user
    text has to pass through the escaper.

    The address keys joined this field set the wave three `addr=` arguments in
    `bot/handlers/onchain.py` were found raw while fourteen other sites in the same tree
    already called the escaper: a convention one law does not read is a convention a
    later handler quietly drops, and `user_wallets.address`/`wallet_links.address` are
    written from flows that were not the ones present when the rule was a habit.
    Measured this wave as 592 `t()` calls and 66 user-text kwargs across `bot/` and `web/`.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    offenders = []
    checked = 0
    for pkg in ("bot", "web"):
        for path in sorted((root / pkg).rglob("*.py")):
            source = path.read_text(encoding="utf-8-sig")
            tree = ast.parse(source, filename=str(path))
            hops = _assignment_hops(tree, source)
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "t"):
                    continue
                for kw in node.keywords:
                    if kw.arg not in USER_TEXT_FIELDS:
                        continue
                    checked += 1
                    expr = ast.get_source_segment(source, kw.value) or ""
                    if _carries_escaper(expr, hops):
                        continue
                    if isinstance(kw.value, ast.Constant):
                        continue  # a literal label, not user text
                    if re.match(r"[A-Za-z_]\w*\.[A-Z_]+\[", expr):
                        continue  # a curated uppercase table, not user text
                    rel = path.relative_to(root).as_posix()
                    offenders.append(f"{rel}:{kw.lineno}: {kw.arg}={expr[:50]}")
    assert checked >= 60, f"only {checked} user-text kwargs read over bot/ and web/ — the scan went blind"
    assert not offenders, "\n".join(offenders)


def test_the_escaping_reader_follows_the_assignment_it_exists_to_trust():
    """The hop rule is held to the shapes the shipped files take, on markup that is not
    those files: a gate that flagged every escaped-by-variable card would be loosened by
    the next person who met it, and the loosening is how the raw sites came back."""
    cases = {
        "direct": "x = common._h(row['address'])",
        "raw": "x = row['address']",
        "second_raw": "x = common._h(row['address'])\nx = row['other']",
        "fstring": "x = f\"{common._h(name)}\"",
    }
    for name, source in cases.items():
        tree = ast.parse(source)
        expr = ast.get_source_segment(source, tree.body[-1].value) or ""
        hops = _assignment_hops(tree, source)
        got = _carries_escaper(expr, hops)
        want = name in ("direct", "fstring")
        assert got is want, f"{name}: {expr!r} read as escaped={got}"

    # A bare name that only appears as a parameter has no assignment to trust.
    source = "def f(addr):\n    return i18n.t(lang, 'k', addr=addr)"
    tree = ast.parse(source)
    hops = _assignment_hops(tree, source)
    assert _carries_escaper("addr", hops) is False, "an unresolvable variable is not proof"

    # One hop through a name that was escaped upstream is proof.
    source = "to_addr = common._h(info['to'])\ncard = i18n.t(lang, 'tx_info', to_addr=to_addr)"
    tree = ast.parse(source)
    hops = _assignment_hops(tree, source)
    assert _carries_escaper("to_addr", hops) is True, "the hop the shipped page takes was lost"

def test_oc_create_hint_names_the_configured_limits(ledger, monkeypatch):
    """/oc_create used to print "Субсидия $10–1000 … метка до 60 символов" as text.
    The numbers a user is refused by come from config, so the card has to follow
    config too."""
    from decimal import Decimal as _Decimal

    from bot import config
    from bot.handlers.onchain import cmd_oc_create

    monkeypatch.setattr(config, "OUTCOME_MARKET_ADDRESS", "0x" + "11" * 20)
    monkeypatch.setattr(config, "MARKET_MIN_SUBSIDY_USDC", _Decimal("17"))
    monkeypatch.setattr(config, "MARKET_MAX_SUBSIDY_USDC", _Decimal("420"))
    monkeypatch.setattr(config, "MAX_OPTION_LEN", 44)

    m = Message("/oc_create")
    run(cmd_oc_create(m))
    text = m.answers[0][0]
    assert "17–420 USDC" in text, text
    assert "44" in text, text
    assert "$" not in text, text


def test_oc_create_refuses_too_many_options(ledger, monkeypatch):
    """Nine options used to be cut to eight in silence: the user's last option
    vanished and the market they got was not the one they asked for."""
    from bot import config
    from bot.handlers.onchain import cmd_oc_create

    monkeypatch.setattr(config, "OUTCOME_MARKET_ADDRESS", "0x" + "11" * 20)
    options = " | ".join(f"Вариант {i}" for i in range(1, 10))
    m = Message(f"/oc_create 10 Вопрос | {options}")
    run(cmd_oc_create(m))

    assert "Формат" in m.answers[0][0], m.answers
    assert ledger.open_amm_markets(limit=20) == []


def test_no_module_defines_the_same_constant_twice():
    """A second module-level assignment to one upper-case name is a second source of one fact,
    and the first one is dead code that keeps being edited.

    `scripts/make_docs_screenshots.py` carried `WEB_SHOTS` and `DEVICE_SCALE` twice this wave:
    the copy the screenshot laws read was the later one, so a mutation of the earlier one
    changed nothing and the law it was supposed to break reported "survived" — the failure mode
    is not a wrong number, it is a gate that cannot be made to fail.

    Measured this wave as 269 module-level literal constants in 84 files, none of them named
    twice. Only `tree.body` is read, and only literals: a name assigned inside `if`/`try` is a
    conditional fallback, and a value computed at runtime (`os.environ.get(...)`, a call) is a
    default, not a duplicated number.
    """
    import ast
    from collections import Counter
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    packages = ("bot", "web", "agent", "deploy", "scripts", "alembic", "functions", "tests")
    offenders: list[str] = []
    constants = files = 0
    for pkg in packages:
        folder = root / pkg
        assert folder.is_dir(), f"{pkg} is gone — the scan cannot read the tree it is scoped to"
        for path in sorted(folder.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            seen: Counter[str] = Counter()
            for node in tree.body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    target, value = node.targets[0], node.value
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    target, value = node.target, node.value
                else:
                    continue
                if not isinstance(target, ast.Name) or not target.id.isupper() or value is None:
                    continue
                if isinstance(value, (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict)):
                    seen[target.id] += 1
            constants += sum(seen.values())
            files += 1 if seen else 0
            offenders += [
                f"{path.relative_to(root).as_posix()}: {name} assigned {count} times"
                for name, count in sorted(seen.items())
                if count > 1
            ]

    assert files >= 60 and constants >= 200, (
        f"only {constants} module-level literals in {files} files were read — the scan is blind"
    )
    assert not offenders, f"{offenders} are a fact written twice in one module, so one copy reads nothing"
