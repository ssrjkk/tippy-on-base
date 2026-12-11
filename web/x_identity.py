"""Opt-in X authorization for an already verified Tippy wallet profile."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from bot import config
from bot.ledger import async_ledger as ledger
from web.auth import COOKIE_NAME, WalletLogin, _session_response, parse_session, verify_wallet
from web.refusals import LoginRejected

AUTHORIZE_URL = 'https://x.com/i/oauth2/authorize'
TOKEN_URL = 'https://api.x.com/2/oauth2/token'
IDENTITY_URL = 'https://api.x.com/2/users/me'
COOKIE = 'tippy_x_link'
PROOF_COOKIE = 'tippy_x_wallet_proof'
PREFIX = '/api/auth/x'
CALLBACK = PREFIX + '/callback'
TTL = 300
router = APIRouter(prefix=PREFIX)


@dataclass(frozen=True)
class Settings:
    client_id: str
    client_secret: str
    redirect_uri: str
    origin: str


def settings() -> Settings | None:
    client_id = os.environ.get('X_OAUTH_CLIENT_ID', '').strip()
    client_secret = os.environ.get('X_OAUTH_CLIENT_SECRET', '').strip()
    redirect_uri = os.environ.get('X_OAUTH_REDIRECT_URI', '').strip()
    try:
        url = urlsplit(redirect_uri)
        if (not client_id or not client_secret or url.scheme != 'https' or not url.hostname
                or url.username or url.password or url.path != CALLBACK or url.query or url.fragment):
            return None
    except ValueError:
        return None
    return Settings(client_id, client_secret, redirect_uri, f'https://{url.netloc}')


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _seal(data: dict) -> str:
    body = _b64(json.dumps(data, separators=(',', ':')).encode('ascii'))
    mac = hmac.digest(config.SECRET_KEY.encode(), ('x-link:' + body).encode('ascii'), 'sha256').hex()
    return f'{body}.{mac}'


def _unseal(token: str) -> dict:
    if not token or not token.isascii() or len(token) > 1900:
        return {}
    try:
        body, received = token.rsplit('.', 1)
        expected = hmac.digest(config.SECRET_KEY.encode(), ('x-link:' + body).encode('ascii'), 'sha256').hex()
        if not hmac.compare_digest(received, expected):
            return {}
        data = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        return data if isinstance(data, dict) and 0 <= time.time() - data['ts'] <= TTL else {}
    except (ValueError, TypeError, KeyError):
        return {}


def _session(request: Request) -> tuple[int | None, str]:
    cookie = request.cookies.get(COOKIE_NAME, '')
    return parse_session(cookie if cookie.isascii() else None), hashlib.sha256(cookie.encode()).hexdigest()


def _result(status: str) -> RedirectResponse:
    response = RedirectResponse(f'/?x_link={status}#workspace-section', status_code=303)
    response.delete_cookie(COOKIE, path=PREFIX, secure=True, httponly=True, samesite='lax')
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


async def _identity(app: Settings, code: str, verifier: str) -> str:
    async with httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False) as client:
        access = await client.post(
            TOKEN_URL, auth=(app.client_id, app.client_secret),
            data={'grant_type': 'authorization_code', 'client_id': app.client_id, 'code': code,
                  'redirect_uri': app.redirect_uri, 'code_verifier': verifier},
        )
        access.raise_for_status()
        token = access.json().get('access_token')
        if not isinstance(token, str) or not token or len(token) > 2048:
            raise ValueError('X did not return a token')
        result = await client.get(IDENTITY_URL, headers={'Authorization': f'Bearer {token}'})
        result.raise_for_status()
        user_id = result.json().get('data', {}).get('id')
        if not (isinstance(user_id, str) and 1 <= len(user_id) <= 20 and user_id.isascii()
                and user_id.isdecimal() and not user_id.startswith('0')):
            raise ValueError('X did not return a stable identity')
        return user_id


@router.get('/status')
async def status(request: Request):
    tg_id, _ = _session(request)
    enabled = settings() is not None
    return {'enabled': enabled, 'linked': enabled and tg_id is not None and await ledger.has_x_identity(tg_id)}


class XStart(BaseModel):
    mode: str = 'link'


@router.post('/start')
async def start(request: Request, body: XStart):
    mode = body.mode
    app = settings()
    if app is None:
        raise HTTPException(404, 'X is not configured.')
    if request.headers.get('Origin') != app.origin:
        raise HTTPException(403, 'Invalid origin.')
    tg_id, browser = _session(request)
    if mode not in {'link', 'login'}:
        raise HTTPException(400, 'Invalid X action.')
    wallet = None
    if mode == 'link':
        if tg_id is None:
            raise HTTPException(401, 'Sign in before linking X.')
        wallet = await ledger.linked_address(tg_id)
        if not wallet:
            raise HTTPException(409, 'Link a wallet in Telegram before linking X.')
    elif tg_id is not None:
        raise HTTPException(409, 'Sign out first to use X and wallet sign-in.')
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = _b64(hashlib.sha256(verifier.encode('ascii')).digest())
    url = AUTHORIZE_URL + '?' + urlencode({
        'response_type': 'code', 'client_id': app.client_id, 'redirect_uri': app.redirect_uri,
        'scope': 'tweet.read users.read', 'state': state, 'code_challenge': challenge,
        'code_challenge_method': 'S256',
    })
    r = JSONResponse({'authorization_url': url})
    r.set_cookie(COOKIE, _seal({
        'ts': int(time.time()), 'state': state, 'verifier': verifier,
        'tg': tg_id, 'browser': browser, 'wallet': wallet, 'mode': mode,
    }), max_age=TTL, path=PREFIX, secure=True, httponly=True, samesite='lax')
    return r


@router.get('/callback')
async def callback(request: Request, state: str = '', code: str = '', error: str = ''):
    app = settings()
    if app is None:
        raise HTTPException(404, 'X is not configured.')
    tg_id, browser = _session(request)
    attempt = _unseal(request.cookies.get(COOKIE, ''))
    if not (attempt and state and state.isascii()
            and hmac.compare_digest(state, attempt['state'])
            and attempt['browser'] == browser and attempt['tg'] == tg_id):
        return _result('expired')
    if (config.LOGIN_NONCE_TTL_SECONDS < TTL
            or not await ledger.consume_login_nonce(f'x-link:{state}')):
        return _result('expired')
    if error or not (0 < len(code) <= 2048):
        return _result('cancelled')
    linking = attempt['mode'] == 'link'
    if linking and (tg_id is None or (await ledger.linked_address(tg_id) or '').lower() != attempt['wallet'].lower()):
        return _result('wallet_changed')
    try:
        x_id = await _identity(app, code, attempt['verifier'])
    except (httpx.HTTPError, TypeError, AttributeError, ValueError):
        return _result('provider_error')
    if not linking:
        response = _result('wallet_required')
        response.set_cookie(PROOF_COOKIE, _seal({
            'ts': int(time.time()), 'state': secrets.token_urlsafe(32),
            'identity': x_id, 'purpose': 'wallet-proof',
        }), max_age=TTL, path=PREFIX, secure=True, httponly=True, samesite='strict')
        return response
    if not await ledger.bind_x_identity(tg_id, attempt['wallet'], x_id):
        return _result('conflict')
    return _result('linked')


@router.post('/wallet')
async def wallet_proof(request: Request, body: WalletLogin):
    app = settings()
    if app is None:
        raise HTTPException(404, 'X is not configured.')
    if request.headers.get('Origin') != app.origin:
        raise HTTPException(403, 'Invalid origin.')
    data = _unseal(request.cookies.get(PROOF_COOKIE, ''))
    if data.get('purpose') != 'wallet-proof':
        raise HTTPException(403, 'X verification expired. Start again.')
    try:
        tg_id = await verify_wallet(body)
    except LoginRejected:
        raise HTTPException(403, 'Wallet signature rejected.') from None
    if not await ledger.x_identity_matches(tg_id, body.address, data['identity']):
        raise HTTPException(403, 'This X account is not linked to this wallet.')
    if (config.LOGIN_NONCE_TTL_SECONDS < TTL
            or not await ledger.consume_login_nonce(f"x-wallet:{data['state']}")):
        raise HTTPException(403, 'X verification expired. Start again.')
    response = _session_response(request, tg_id)
    response.delete_cookie(PROOF_COOKIE, path=PREFIX, secure=True, httponly=True, samesite='strict')
    return response
