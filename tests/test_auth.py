"""Web login tests: Telegram widget HMAC + wallet signature + sessions.

No mocks of crypto: Telegram params are signed with the real algorithm
(HMAC-SHA256 keyed by SHA256(bot token)), wallet logins use a real
eth_account keypair and real EIP-191 recovery.
"""

import hashlib
import hmac
import os
import time

import pytest
from eth_account import Account
from fastapi.testclient import TestClient

from web import auth
from web.server import app


@pytest.fixture()
def client(ledger):
    return TestClient(app)


def tg_signed(tg_id: int, username: str = "alice", auth_date: int | None = None) -> dict:
    """Build a Telegram Login Widget payload with the REAL algorithm."""
    params = {
        "id": str(tg_id),
        "first_name": "Alice",
        "username": username,
        "auth_date": str(auth_date or int(time.time())),
        "photo_url": "https://t.me/i/userpic/320/alice.jpg",
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hashlib.sha256(os.environ["BOT_TOKEN"].encode()).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return params


# ---------- session tokens ----------


def test_session_roundtrip():
    tok = auth.make_session(4242)
    assert auth.parse_session(tok) == 4242


def test_session_tamper_rejected():
    tok = auth.make_session(4242)
    payload, sig = tok.rsplit(".", 1)
    assert auth.parse_session(f"{payload}{'A' if sig[0] != 'A' else 'B'}{sig[1:]}") is None
    assert auth.parse_session(tok + "x") is None
    assert auth.parse_session(None) is None
    assert auth.parse_session("") is None


def test_session_expiry():
    tok = auth.make_session(7, ttl=-1)
    assert auth.parse_session(tok) is None


# ---------- telegram login ----------


def test_telegram_login_creates_user_and_cookie(client, ledger):
    # The login-state cookie comes from /login; without it the callback is 403.
    client.get("/login")
    r = client.get(
        "/api/auth/telegram",
        params=tg_signed(3001),
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/#workspace-section"
    cookie = r.cookies.get(auth.COOKIE_NAME)
    assert cookie and auth.parse_session(cookie) == 3001
    assert ledger.user_exists(3001)


def test_telegram_login_blob_is_single_use(client, ledger):
    """Telegram keeps a signed callback valid for TG_AUTH_DATE_TTL (24h), so a
    captured URL — browser history, an extension, a shoulder — would mint
    sessions for that tg_id in the attacker's own browser for a whole day. The
    (id, auth_date) nonce is what refuses the second browser; a real user whose
    page re-renders the widget arrives with a new auth_date and is never hit."""
    params = tg_signed(3001)
    client.get("/login")
    first = client.get("/api/auth/telegram", params=params, follow_redirects=False)
    assert first.status_code == 303

    replay = TestClient(app)
    replay.get("/login")          # its own, valid login-state cookie
    again = replay.get("/api/auth/telegram", params=params, follow_redirects=False)
    assert again.status_code == 303
    assert again.headers["location"] == "/?auth=replay"
    assert not again.content, "the replay answer became a body again"

    # A fresh blob for the same user (what a real reload produces) still works.
    # The auth_date must actually differ — tg_signed() defaults to now(), and two
    # calls inside one second would build the identical blob this test rejects.
    client.get("/login")
    fresh = client.get(
        "/api/auth/telegram", params=tg_signed(3001, auth_date=int(time.time()) - 5),
        follow_redirects=False,
    )
    assert fresh.status_code == 303


def test_telegram_login_requires_login_state(client):
    # No /login-state cookie: cross-site GET cannot forge a session. It gets the
    # landing back with a reason, not a JSON document.
    r = client.get(
        "/api/auth/telegram",
        params=tg_signed(3333),
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/?auth=state"
    assert not r.content


def test_telegram_login_bad_hash(client):
    client.get("/login")
    params = tg_signed(3002)
    params["hash"] = "0" * 64
    r = client.get("/api/auth/telegram", params=params, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/?auth=failed"


def test_telegram_login_stale_auth_date(client):
    client.get("/login")
    old = int(time.time()) - 3 * 24 * 3600
    r = client.get(
        "/api/auth/telegram",
        params=tg_signed(3003, auth_date=old),
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/?auth=failed"


def test_telegram_login_future_auth_date(client):
    client.get("/login")
    future = int(time.time()) + 3600
    r = client.get(
        "/api/auth/telegram",
        params=tg_signed(3004, auth_date=future),
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/?auth=failed"


def test_login_page_redirects_to_the_cabinet(client):
    """``/login`` is a bookmark from before the cabinet moved onto ``/``.

    It must still hand out the login-state cookie, otherwise an old link
    dead-ends: the widget callback rejects requests without that cookie.
    """
    r = client.get("/login", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/#workspace-section"
    assert r.cookies.get(auth.LOGIN_STATE_COOKIE)


def test_me_page_redirects_to_the_cabinet(client):
    r = client.get("/me", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/#workspace-section"


def test_landing_page_hosts_the_widget_and_its_state(client):
    """Login must work on ``/`` itself, not only after a hop to /login.

    The callback rejects requests without the login-state cookie, so the page
    that renders the widget has to issue that cookie. / does both.
    """
    r = client.get("/")
    assert r.status_code == 200
    assert 'id="tg-widget"' in r.text
    assert r.cookies.get(auth.LOGIN_STATE_COOKIE)


def test_csp_frames_the_telegram_login_widget(client, monkeypatch):
    """The widget draws its button inside an oauth.telegram.org iframe.

    ``frame-src`` unset means the frame falls back to ``default-src 'self'`` and
    the browser blocks it — the login button would stay an empty box, so the
    origin has to be framed explicitly.
    """
    csp = client.get("/").headers["content-security-policy"]
    assert "frame-src 'self' https://oauth.telegram.org;" in csp

    from web import server

    assert "connect-src 'self';" in csp
    assert client.get("/api/walletconnect/config").json() == {}
    monkeypatch.setattr(server, "walletconnect_config", lambda: {"project_id": "ac" * 16, "chain_id": 84532})
    landing = client.get("/").headers["content-security-policy"]
    assert "connect-src 'self' wss://relay.walletconnect.org https://sepolia.base.org;" in landing
    assert "connect-src 'self';" in client.get("/app").headers["content-security-policy"]


def test_telegram_login_with_state_from_landing_page(ledger):
    state = TestClient(app).get("/").cookies[auth.LOGIN_STATE_COOKIE]
    c = TestClient(app)
    c.cookies.set(auth.LOGIN_STATE_COOKIE, state)
    r = c.get("/api/auth/telegram", params=tg_signed(3005), follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/#workspace-section"
    assert auth.parse_session(r.cookies.get(auth.COOKIE_NAME)) == 3005
    assert ledger.user_exists(3005)



def test_the_login_limiter_sends_the_browser_back_too():
    """The stricter limiter sits in front of `/api/auth/*`, so the eleventh tap
    on the Telegram button used to end on
    `{"detail": "too many login attempts, try again later"}` — the same replaced
    site this file is about. The XHR path (wallet connect) keeps a body, because
    that is what the landing paints into the card under the button, and it now
    paints it in the language the page answers in.
    """
    from web import server

    server._auth_rl_state.clear()
    try:
        for attempt in range(server.AUTH_RATE_LIMIT):
            c = TestClient(app)
            c.get("/login")
            r = c.get("/api/auth/telegram", params=tg_signed(4200 + attempt),
                      follow_redirects=False)
            assert r.status_code == 303, r.status_code
        late = TestClient(app)
        late.get("/login")
        r = late.get("/api/auth/telegram", params=tg_signed(4300), follow_redirects=False)
        assert r.status_code == 303, r.text[:120]
        assert r.headers["location"] == "/?auth=slow"
        assert not r.content

        w = TestClient(app).post("/api/auth/wallet", json={
            "address": "0x" + "00" * 20, "message": "Tippy login", "signature": "0x00"})
        assert w.status_code == 429, w.text[:120]
        detail = w.json()["detail"]
        assert any(0x400 <= ord(ch) <= 0x4FF for ch in detail), detail
        assert "too many" not in detail.lower(), detail
    finally:
        server._auth_rl_state.clear()
def test_a_widget_login_never_leaves_the_browser_on_a_json_page():
    """`/api/auth/telegram` is not an endpoint a bundle fetches — it is where
    the Telegram widget sends the *browser*. Every refusal there used to be a
    `{"detail": ...}` document: no title, no theme, no way back, and it replaced
    the site for anyone whose login did not verify. All six ways the callback can
    say no are measured here, and each has to answer the same way — the landing,
    plus a fixed reason code for it to render.
    """
    def call(with_state: bool, params: dict):
        c = TestClient(app)
        if with_state:
            c.get("/login")
        return c.get("/api/auth/telegram", params=params, follow_redirects=False)

    signed = tg_signed(4101)
    tampered = dict(signed, hash="0" * 64)
    stale = tg_signed(4102, auth_date=int(time.time()) - 3 * 24 * 3600)
    future = tg_signed(4103, auth_date=int(time.time()) + 3600)
    no_hash = {k: v for k, v in signed.items() if k != "hash"}

    cases = {
        "no login state": call(False, signed),
        "bad signature": call(True, tampered),
        "stale auth_date": call(True, stale),
        "auth_date in the future": call(True, future),
        "no hash at all": call(True, no_hash),
    }
    assert call(True, signed).status_code == 303      # the first use mints a session
    cases["blob already used"] = call(True, signed)   # ... the second is a replay

    for name, r in cases.items():
        assert r.status_code == 303, f"{name}: {r.status_code} {r.text[:120]!r}"
        location = r.headers["location"]
        assert location.startswith("/?auth="), f"{name}: landed on {location!r}"
        assert not r.content, f"{name}: a body came with the redirect: {r.content[:120]!r}"


# ---------- wallet login ----------


def _wallet_message(address: str) -> str:
    nonce = hashlib.sha256(address.encode()).hexdigest()[:32]
    return (
        f"Tippy login\nAddress: {address}\nNonce: {nonce}\n"
        f"Expires: {int(time.time()) + 300}"
    )


def test_wallet_login_linked_account(client, ledger):
    acct = Account.from_key("0x" + "22" * 32)
    address = acct.address
    # Link the wallet through the REAL bot flow (nonce -> confirm).
    nonce = ledger.new_link_nonce(3101, address)
    assert ledger.confirm_link(3101, address, nonce)

    msg = _wallet_message(address)
    sig = acct.sign_message(
        __import__("eth_account.messages", fromlist=["encode_defunct"]).encode_defunct(text=msg)
    ).signature.to_0x_hex()

    r = client.post(
        "/api/auth/wallet",
        json={"address": address, "message": msg, "signature": sig},
    )
    assert r.status_code == 200, r.text
    assert auth.parse_session(r.cookies.get(auth.COOKIE_NAME)) == 3101


def test_wallet_login_replay_rejected(client, ledger, monkeypatch):
    """The same signed (message, signature) must not mint a session twice."""
    acct = Account.from_key("0x" + "66" * 32)
    address = acct.address
    nonce = ledger.new_link_nonce(3104, address)
    assert ledger.confirm_link(3104, address, nonce)

    msg = _wallet_message(address)
    sig = acct.sign_message(
        __import__("eth_account.messages", fromlist=["encode_defunct"]).encode_defunct(text=msg)
    ).signature.to_0x_hex()

    r1 = client.post(
        "/api/auth/wallet",
        json={"address": address, "message": msg, "signature": sig},
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/api/auth/wallet",
        json={"address": address, "message": msg, "signature": sig},
    )
    assert r2.status_code == 403
    assert "уже использован" in r2.json()["detail"]

    # A contract uses its own linked identity, not an owner address recovered
    # from a personal_sign signature. A refused check must not consume nonce.
    from types import SimpleNamespace
    from unittest.mock import Mock

    from eth_account.messages import defunct_hash_message
    from web3 import Web3

    from bot.chain import core

    contract_address = Web3.to_checksum_address('0x' + '12' * 20)
    nonce = ledger.new_link_nonce(3105, contract_address)
    assert ledger.confirm_link(3105, contract_address, nonce)
    message = _wallet_message(contract_address)
    payload = {'address': contract_address, 'message': message, 'signature': '0x1234'}
    contract = Mock()
    check = contract.functions.isValidSignature.return_value.call
    eth = Mock(chain_id=auth.config.EXPECTED_CHAIN_ID, **{'get_code.return_value': b''})
    eth.contract.return_value = contract
    monkeypatch.setattr(core, 'w3', SimpleNamespace(eth=eth))

    assert client.post('/api/auth/wallet', json=payload).status_code == 403
    contract.functions.isValidSignature.assert_not_called()
    eth.get_code.return_value = b'\x01'
    eth.chain_id = 1
    assert client.post('/api/auth/wallet', json=payload).status_code == 403
    contract.functions.isValidSignature.assert_not_called()
    eth.chain_id = auth.config.EXPECTED_CHAIN_ID
    check.return_value = b'\x00' * 4
    assert client.post('/api/auth/wallet', json=payload).status_code == 403
    check.return_value = bytes.fromhex('1626ba7e')
    result = client.post('/api/auth/wallet', json=payload)
    assert result.status_code == 200
    assert auth.parse_session(result.cookies.get(auth.COOKIE_NAME)) == 3105
    eth.get_code.assert_called_with(contract_address)
    contract.functions.isValidSignature.assert_called_with(
        defunct_hash_message(text=message), bytes.fromhex('1234')
    )
    assert client.post('/api/auth/wallet', json=payload).status_code == 403


def test_wallet_login_unlinked_wallet(client):
    acct = Account.from_key("0x" + "33" * 32)
    msg = _wallet_message(acct.address)
    sig = acct.sign_message(
        __import__("eth_account.messages", fromlist=["encode_defunct"]).encode_defunct(text=msg)
    ).signature.to_0x_hex()
    r = client.post(
        "/api/auth/wallet",
        json={"address": acct.address, "message": msg, "signature": sig},
    )
    assert r.status_code == 404
    assert "ни к кому не привязан" in r.json()["detail"] and "t.me/" in r.json()["detail"]


def test_wallet_login_wrong_signer(client, ledger):
    acct = Account.from_key("0x" + "44" * 32)
    impostor = Account.from_key("0x" + "45" * 32)
    nonce = ledger.new_link_nonce(3102, acct.address)
    ledger.confirm_link(3102, acct.address, nonce)

    msg = _wallet_message(acct.address)
    bad_sig = impostor.sign_message(
        __import__("eth_account.messages", fromlist=["encode_defunct"]).encode_defunct(text=msg)
    ).signature.to_0x_hex()
    r = client.post(
        "/api/auth/wallet",
        json={"address": acct.address, "message": msg, "signature": bad_sig},
    )
    assert r.status_code == 403


def test_wallet_login_expired_message(client, ledger):
    acct = Account.from_key("0x" + "55" * 32)
    nonce = ledger.new_link_nonce(3103, acct.address)
    ledger.confirm_link(3103, acct.address, nonce)

    msg = (
        f"Tippy login\nAddress: {acct.address}\nNonce: deadbeef\n"
        f"Expires: {int(time.time()) - 10}"
    )
    sig = acct.sign_message(
        __import__("eth_account.messages", fromlist=["encode_defunct"]).encode_defunct(text=msg)
    ).signature.to_0x_hex()
    r = client.post(
        "/api/auth/wallet",
        json={"address": acct.address, "message": msg, "signature": sig},
    )
    assert r.status_code == 403


# ---------- /api/me ----------


def test_me_requires_auth(client):
    assert client.get("/api/me").status_code == 401


def test_me_returns_positions_and_balance(client, ledger):
    ledger.credit(3201, 50_000_000, "deposit")
    market_id = ledger.create_market(3201, "Q?", ["Yes", "No"], 10_000_000)
    ledger.buy_shares(market_id, 3201, 0, 5_000_000)

    client.cookies.set(auth.COOKIE_NAME, auth.make_session(3201))
    r = client.get("/api/me")
    assert r.status_code == 200
    me = r.json()
    assert abs(me["balance_usdc"] - 35.0) < 1e-6  # 50 - 10 subsidy - 5 trade
    assert len(me["positions"]) == 1
    pos = me["positions"][0]
    assert pos["market_id"] == market_id
    assert pos["option"] == "Yes"
    assert pos["shares"] > 0
    assert me["bot_link"].startswith("https://t.me/")


def test_me_unknown_user_rejected(client):
    client.cookies.set(auth.COOKIE_NAME, auth.make_session(999999))
    assert client.get("/api/me").status_code == 401
