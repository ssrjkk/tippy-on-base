"""X association and two-factor wallet entry, with real DB and fake provider."""
import secrets
import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi.testclient import TestClient

from web import auth, server, x_identity

BASE = 'https://tippy-test.invalid'
AUTH = '/api/auth/x/'
ORIGIN = {'Origin': BASE}


def _browser(tg_id=None):
    browser = TestClient(server.app, base_url=BASE, follow_redirects=False)
    if tg_id is not None:
        browser.cookies.set(auth.COOKIE_NAME, auth.make_session(tg_id))
    return browser


def _start(browser, mode):
    r = browser.post(AUTH + 'start', json={'mode': mode}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    url = urlsplit(r.json()['authorization_url'])
    params = parse_qs(url.query)
    assert (url.scheme, url.netloc) == ('https', 'x.com')
    assert params['code_challenge_method'] == ['S256'] and len(params['code_challenge'][0]) == 43
    assert 'code_verifier' not in params and 'offline.access' not in params['scope'][0]
    return params['state'][0]


def _callback(browser, state):
    result = browser.get(AUTH + 'callback', params={'state': state, 'code': 'synthetic'})
    assert result.status_code == 303, result.text
    return parse_qs(urlsplit(result.headers['location']).query)['x_link'][0]


def _wallet_payload(account):
    message = (f'Tippy login\nAddress: {account.address}\nNonce: {secrets.token_hex(16)}\n'
               f'Expires: {int(time.time()) + 600}')
    signature = account.sign_message(encode_defunct(text=message)).signature.to_0x_hex()
    return {'address': account.address, 'message': message, 'signature': signature}


def test_x_wallet_requires_both_factors_and_existing_link(ledger, monkeypatch):
    """A provider identity alone, an unrelated wallet, or a different browser never logs in."""
    monkeypatch.setattr(server, '_RL_DISABLED', True)
    monkeypatch.setenv('X_OAUTH_CLIENT_ID', 'local-client')
    monkeypatch.setenv('X_OAUTH_CLIENT_SECRET', 'local-only')
    monkeypatch.setenv('X_OAUTH_REDIRECT_URI', BASE + AUTH + 'callback')
    provider = AsyncMock(return_value='12345678901')
    monkeypatch.setattr(x_identity, '_identity', provider)
    owner, other = Account.create(), Account.create()
    for tg_id, account in ((883001, owner), (883002, other)):
        ledger.ensure_user(tg_id, None)
        assert ledger.confirm_link(tg_id, account.address, ledger.new_link_nonce(tg_id, account.address))

    linked = _browser(883001)
    assert linked.post(AUTH + 'start', headers={'Origin': 'https://elsewhere.invalid'}, json={}).status_code == 403
    assert _browser().post(AUTH + 'start', headers=ORIGIN, json={}).status_code == 401
    state = _start(linked, 'link')
    assert _callback(_browser(883001), state) == 'expired'
    provider.assert_not_called()
    assert _callback(linked, state) == 'linked'
    assert linked.get(AUTH + 'status').json() == {'enabled': True, 'linked': True}
    assert _callback(linked, state) == 'expired'
    second = _browser(883002)
    assert _callback(second, _start(second, 'link')) == 'conflict'

    login = _browser()
    assert _callback(login, _start(login, 'login')) == 'wallet_required'
    assert auth.COOKIE_NAME not in login.cookies
    assert login.post(AUTH + 'wallet', json=_wallet_payload(other), headers=ORIGIN).status_code == 403
    assert auth.COOKIE_NAME not in login.cookies
    success = login.post(AUTH + 'wallet', json=_wallet_payload(owner), headers=ORIGIN)
    assert success.status_code == 200, success.text
    assert success.json()['tg_id'] == 883001
    assert login.post(AUTH + 'wallet', json=_wallet_payload(owner), headers=ORIGIN).status_code == 403
