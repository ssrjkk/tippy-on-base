"""Telegram Mini App backend: authenticated actions from inside Telegram.

The app opens in a Telegram webview; the client sends ``Telegram.WebApp.initData``
to ``POST /api/mini/auth``, which verifies the WebAppData HMAC (the official
algorithm from https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app),
then issues the same signed session cookie the dashboard uses. All further
``/api/mini/*`` calls are authorized by that cookie only.
"""
import asyncio
import hashlib
import hmac
import json as _json
import logging
import os
import re
import time
import urllib.parse
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from bot import base, config, i18n
from bot.chain.network import withdrawal_address_error
from bot.ledger import IdempotencyDuplicate, blocked_destination
from bot.ledger import async_ledger as ledger
from bot.pct import as_pct, share
from bot.tx_view import rows_view
from web.auth import COOKIE_NAME, SESSION_TTL_SECONDS, make_session, parse_session, secure_request
from web.refusals import refuse, refuse_protocol

router = APIRouter()
log = logging.getLogger('web.mini')
MICRO = 10 ** config.USDC_DECIMALS
# How long a signed initData blob may still mint a session. Telegram's own
# ceiling is a day; a day is also how long a stolen blob stays replayable, and
# unlike the login widget this flow must stay replayable-by-design — the webview
# re-POSTs the SAME initData on every reload, so a single-use nonce here would
# lock a legitimate user out until they reopen the app from the chat. The
# window is therefore cut to an hour instead: still generous for one app
# session, 24x shorter for an attacker.
INIT_DATA_TTL = 3600
INIT_DATA_FUTURE_SKEW = 300
# Rows the Mini App's wallet tab carries. The client cannot tell a short history
# from a truncated one, so /state answers history_truncated alongside them and
# the cap lives in exactly one place.
HISTORY_ROWS = 10

def verify_init_data(init_data: str, request: Request | None = None) -> int:
    """Validate Telegram Mini App initData, return tg_id.

    `request` only carries a language; identity is what this function
    establishes, so the refusal arrives in the product default.
    """
    if not init_data or '=' not in init_data:
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'missing initData')
    # Telegram signs decoded query values, without re-serializing embedded JSON.
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, errors='strict')
    except ValueError:
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'malformed initData') from None
    data = dict(pairs)
    if len(data) != len(pairs):
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'duplicate initData field')
    received_hash = data.pop('hash', '')
    if not received_hash:
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'missing hash')
    check_string = '\n'.join(f'{k}={data[k]}' for k in sorted(data))
    secret = hmac.new(b'WebAppData', config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not received_hash.isascii() or not hmac.compare_digest(expected, received_hash):
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'bad signature')
    try:
        auth_date = int(data.get('auth_date', '0'))
    except ValueError:
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'bad auth_date') from None
    if auth_date > int(time.time()) + INIT_DATA_FUTURE_SKEW:
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'auth_date in the future')
    if time.time() - auth_date > INIT_DATA_TTL:
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'stale initData')
    try:
        user = _json.loads(data['user'])
        return int(user['id'])
    except (KeyError, IndexError, ValueError, TypeError):
        raise refuse_protocol(request, 403, 'api_miniapp_login_failed', 'missing user') from None

class InitAuth(BaseModel):
    initData: str

async def _user(request: Request) -> int:
    tg_id = parse_session(request.cookies.get(COOKIE_NAME))
    if tg_id is None:
        raise HTTPException(401, 'not logged in')
    await ledger.ensure_user(tg_id, None)
    # Read once here, reused by every refusal this request raises and by
    # /state's own rendering: the money endpoints would otherwise ask the
    # settings table again per rejection, in the middle of a failed action.
    request.state.lang = i18n.norm((await ledger.get_settings(tg_id)).get('lang'))
    return tg_id

def _fmt(micro: int) -> float:
    return float(Decimal(micro) / Decimal(MICRO))


def _to_micro(amount: Decimal) -> int:
    """Convert Decimal USDC amount to micro-units with exact arithmetic.

    Truncate toward zero — identical to the Telegram-path converter
    (bot/handlers/_common.py:_to_micro). Keeping both truncating prevents a
    1-micro-unit drift between the Mini App and the bot for amounts with more
    than 6 decimals.
    """
    return int(amount * MICRO)


def _cap_micro(usdc: float) -> int:
    """USDC-decimal cap (config) in micro units, capped at 0."""
    return max(0, round(usdc * MICRO))


_money_last: dict[tuple[int, str], float] = {}


def _throttle(request: Request, tg_id: int, action: str) -> None:
    """Per-user cooldown for money actions, mirroring the Telegram handlers.

    The Mini App otherwise bypasses MONEY_CMD_COOLDOWN_SECONDS (it only had the
    per-IP limiter), letting one user hammer money endpoints far faster than a
    legit human could. Returns HTTP 429 when a money action is on cooldown.
    Disabled under TESTING=1 (same as the web rate limiter) so test clients
    that reuse one tg_id across cases are not throttled.
    """
    if os.environ.get('TESTING') == '1':
        return
    cooldown = config.MONEY_CMD_COOLDOWN_SECONDS
    if cooldown <= 0:
        return
    key = (tg_id, action)
    now = time.time()
    last = _money_last.get(key, 0.0)
    if now - last < cooldown:
        raise refuse(request, 429, 'api_cooldown', seconds=int(cooldown - (now - last)) + 1)
    if len(_money_last) > 100_000:
        cutoff = now - 3600
        for k in [k for k, v in _money_last.items() if v < cutoff]:
            _money_last.pop(k, None)
    _money_last[key] = now


def _idempotency_hash(tg_id: int, action: str, raw_key: str) -> str:
    """Hash user_id:action:key into a fixed-length DB key."""
    return hashlib.sha256(f'{tg_id}:{action}:{raw_key}'.encode()).hexdigest()


# Actions whose effect cannot be rolled back with the database transaction (an
# on-chain buy). Everything else lets the money primitive reserve the key inside
# its own transaction, which is what makes 'pending' mean 'in flight, right now'.
_IRREVERSIBLE_ACTIONS = frozenset({'smartbuy'})


class _IdempotencyContext:
    """Idempotency for money POSTs.

        async with _idempotent(request, 'tip', tg_id) as op:
            if not await ledger.transfer(..., idem=op.key):
                raise refuse(request, 400, 'api_insufficient')
            return await op.reply({'ok': True, 'new_balance': ...})

    For a ledger action the key is NOT reserved here: the money primitive
    inserts the reservation inside its own transaction (`idem=op.key`), so
    balances and reservation commit together. A duplicate therefore raises
    IdempotencyDuplicate from inside the money call and the handler replays the
    stored answer — there is no window where the money moved while the key still
    read `pending`, which is how the old pre-commit flow could spend twice after
    the key expired.

    `smartbuy` is the exception: its effect is an on-chain transaction that
    cannot be rolled back with the database, so the key is reserved durably
    BEFORE the broadcast and a lingering `pending` row stays as an alarm rather
    than being forgotten by an expiry sweep.
    """
    __slots__ = ('_replied', 'action', 'key', 'request', 'tg_id')

    def __init__(self, request: Request, action: str, tg_id: int):
        self.request = request
        self.action = action
        self.tg_id = tg_id
        raw_key = request.headers.get('Idempotency-Key', '').strip()
        if not raw_key:
            raise refuse(request, 400, 'api_retry')
        self.key = (_idempotency_hash(tg_id, action, raw_key), tg_id)
        self._replied = False

    async def __aenter__(self) -> "_IdempotencyContext":
        if self.action in _IRREVERSIBLE_ACTIONS:
            existing = await ledger.reserve_idempotency(self.key[0], self.tg_id, self.action)
            if existing is not None:
                raise IdempotencyDuplicate(self.action, self.key[0], existing)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None and self.action in _IRREVERSIBLE_ACTIONS and not self._replied:
            # The broadcast never happened (validation, balance, crash before
            # send): free the key so the user can try again with a fresh attempt.
            await ledger.rollback_idempotency(self.key[0])
        return False

    async def reply(self, payload: dict, result_id: str | None = None) -> dict:
        """Record the answer for a later replay. Presentation only: the money has
        already committed, so a failure here must not fail the request."""
        self._replied = True
        try:
            await ledger.complete_idempotency(self.key[0], result_id, _json.dumps(payload))
        except Exception:
            log.warning("idempotency response not stored for %s", self.action, exc_info=True)
        return payload


def _idempotent(request: Request, action: str, tg_id: int) -> _IdempotencyContext:
    return _IdempotencyContext(request, action, tg_id)

@router.post('/api/mini/auth', tags=['auth'])
async def mini_auth(body: InitAuth, request: Request):
    tg_id = verify_init_data(body.initData, request)
    username = None
    try:
        fields = dict(urllib.parse.parse_qsl(body.initData, keep_blank_values=True))
        u = _json.loads(fields['user'])
        username = u.get('username')
    except Exception:
        pass
    await ledger.ensure_user(tg_id, username)
    resp = JSONResponse({'ok': True, 'tg_id': tg_id})
    resp.set_cookie(COOKIE_NAME, make_session(tg_id), max_age=SESSION_TTL_SECONDS,
                    httponly=True, samesite='lax',
                    secure=secure_request(request))
    return resp

@router.get('/api/mini/state', tags=['users'])
async def mini_state(request: Request) -> dict:
    """Everything the main screen needs, in one call."""
    tg_id = await _user(request)
    markets = []
    market_rows = await ledger.open_markets(6)
    market_views = await ledger.bulk_amm_market_views([int(m['id']) for m in market_rows])
    for m in market_rows:
        view = market_views.get(int(m['id']))
        if view:
            # status and winner travel with the question because the card that lists
            # a market has to say what state it is in, and the only derivation of
            # that state (web/static/chain.js) reads these two fields plus close_at.
            # A list that published none of them could only paint 'open' forever.
            markets.append({'id': view['id'], 'question': view['question'], 'close_at': view['close_at'], 'status': view['status'], 'winner': view['winner'], 'traders': view['traders'], 'options': [{'index': o['index'], 'label': o['label'], 'price_pct': o['price_pct']} for o in view['options']]})
    bets = []
    bet_rows = await ledger.bets_by_status('open', 6)
    # Same reason as bulk_amm_market_views above: bet_totals() per row was one
    # query per market on the app's hottest endpoint. chance_pct is the view's
    # own `share(pool, pot)`, not a second expression for the same ratio: this
    # endpoint and /api/bets used to divide the same pot in two float orderings
    # that could round apart, and the number is shown to the user.
    for view in await ledger.bulk_market_views([int(b['id']) for b in bet_rows]):
        pot = view['pot']
        bets.append({'id': view['id'], 'question': view['question'], 'close_at': view['close_at'], 'status': view['status'], 'winner': view['winner'], 'expired': view['expired'], 'creator': int(view['creator']['id']), 'pot_usdc': _fmt(pot), 'options': [{'index': o['index'], 'label': o['label'], 'pool_usdc': _fmt(o['pool']), 'chance_pct': share(o['pool'], pot)} for o in view['options']]})
    lang = request.state.lang
    history = await rows_view(await ledger.history(tg_id, HISTORY_ROWS), lang, ledger)
    from bot import tip_targets
    top_rows = await ledger.leaderboard(5)
    nameless = [int(r['tg_id']) for r in top_rows if not r['username']]
    basenames = await tip_targets.display_names_for(nameless)
    top = [
        {
            'username': r['username'] or basenames.get(int(r['tg_id'])) or f"id{r['tg_id']}",
            # '@' belongs to a Telegram username and to nothing else: the same
            # slot can hold a Basename or an `id<n>` fallback, and the Mini App
            # used to prefix '@' to whichever of the three it got.
            'handle': f"@{r['username']}" if r['username']
                      else (basenames.get(int(r['tg_id'])) or f"id{r['tg_id']}"),
            'total_usdc': _fmt(r['total_micro']),
        }
        for r in top_rows
    ]
    from bot import onchain_market as om
    onchain = await om.market_views(8)
    # Who this user tips most often, as chips in the tip sheet. `to` is the exact
    # string /api/mini/tip accepts, so a chip can never address nobody.
    recent_ids = await ledger.recent_tip_targets(tg_id, 6)
    recent_names = await ledger.usernames_bulk(recent_ids)
    recent_tips = [{'label': recent_names[i] or f'id{i}', 'to': recent_names[i] or str(i)}
                   for i in recent_ids]
    return {'recent_tips': recent_tips,
            'tg_id': tg_id, 'username': await ledger.username_of(tg_id), 'balance_usdc': float(await ledger.balance(tg_id)), 'deposit_address': str(base.hot_wallet()), 'linked_address': await ledger.linked_address(tg_id), 'lang': lang, 'markets': markets, 'bets': bets, 'onchain_markets': onchain, 'history': history, 'history_truncated': len(history) >= HISTORY_ROWS, 'top': top}

def _smart_wallet_enabled() -> bool:
    """True when the ERC-4337 stack is fully configured (factory + paymaster)."""
    return (
        config.SMART_WALLET_ENABLED
        and bool(config.SMART_WALLET_FACTORY_ADDRESS)
        and bool(config.SMART_WALLET_PAYMASTER_ADDRESS)
    )

@router.get('/api/mini/smartwallet', tags=['wallet'])
async def mini_smartwallet(request: Request) -> dict:
    """P2: the user's deterministic SmartAccount (ERC-4337) and on-chain USDC.

    Returns the counterfactual address, whether it is deployed, the on-chain
    USDC balance (0 when not deployed), and the paymaster sponsorship flag.
    A stack this origin has not configured (`SMART_WALLET_ENABLED`, or the
    factory/paymaster addresses missing) is a state of the deployment, not a
    failure of this request: the answer is `200 {'enabled': False}` and the
    client hides the card. It used to answer 503, which made every signed-in
    page load carry a server error — and a page load that always errors is a
    page load whose errors nobody reads any more. An *action* that cannot be
    performed still refuses: `POST /api/mini/smartbuy` answers 503, because
    there the visitor asked for something and got nothing.
    """
    tg_id = await _user(request)
    if not _smart_wallet_enabled():
        return {'enabled': False}
    from bot import smart_wallet as sw

    address = await asyncio.to_thread(sw.predict_address, tg_id)
    deployed = await asyncio.to_thread(sw.is_deployed, tg_id)
    balance_micro = await asyncio.to_thread(sw.smart_balance, tg_id) if deployed else 0
    nonce = await asyncio.to_thread(sw.smart_nonce, tg_id) if deployed else 0
    return {
        'enabled': True,
        'address': address,
        'deployed': deployed,
        'balance_usdc': _fmt(balance_micro),
        'nonce': nonce,
        'paymaster_sponsored': True,
        'deposit_address': address,
    }

class SmartBuyBody(BaseModel):
    market_id: int
    outcome: int = Field(ge=0)
    shares: int = Field(gt=0, le=10**9)
    max_cost_usdc: Decimal = Field(gt=0, allow_inf_nan=False)

@router.post('/api/mini/smartbuy', tags=['wallet'])
async def mini_smartbuy(body: SmartBuyBody, request: Request) -> dict:
    """P2: gasless on-chain buy from the user's SmartAccount.

    Builds a single sponsored UserOp that does USDC.approve(market) +
    market.buy(...) via executeBatch, sponsored by the VerifyingPaymaster.
    Requires the smart wallet stack enabled AND the user's SmartAccount
    deployed (it must already hold USDC).
    """
    tg_id = await _user(request)
    _throttle(request, tg_id, 'smartbuy')
    if not _smart_wallet_enabled():
        raise refuse(request, 503, 'api_smart_disabled')
    from bot import smart_wallet as sw

    # Server-side market validation BEFORE signing a sponsored UserOp: raw
    # market_id/outcome values would otherwise burn the paymaster's gas on a
    # revert (internal re: turns a failed buy into a fee the operator pays).
    m = await ledger.get_onchain_market(body.market_id)
    if not m:
        raise refuse(request, 400, 'api_oc_not_found')
    options = _json.loads(m['options'])
    if body.outcome < 0 or body.outcome >= len(options):
        raise refuse(request, 400, 'api_bad_outcome')
    from bot import onchain_market as om
    try:
        info = await om.get_market_info(body.market_id)
    except Exception:
        raise refuse(request, 503, 'api_chain_unreadable') from None
    if info.get('resolved') or info.get('cancelled') or info.get('disputed'):
        raise refuse(request, 400, 'api_market_settled')

    if not await asyncio.to_thread(sw.is_deployed, tg_id):
        raise refuse(request, 400, 'api_smart_undeployed')

    # The account must actually hold enough USDC to cover the spend.
    balance_micro = await asyncio.to_thread(sw.smart_balance, tg_id)
    max_cost_micro = _to_micro(body.max_cost_usdc)
    if balance_micro < max_cost_micro:
        raise refuse(request, 400, 'api_smart_balance')

    async with _idempotent(request, 'smartbuy', tg_id) as op:
        tx_hash = await sw.smart_buy(
            tg_id, body.market_id, body.outcome, body.shares, max_cost_micro
        )
        return await op.reply({'ok': True, 'tx_hash': tx_hash}, result_id=tx_hash)

class TipBody(BaseModel):
    to: str = Field(min_length=1, max_length=32)
    amount: Decimal = Field(gt=0, allow_inf_nan=False)
# The ledger's failure words, as the user has to act on them: each maps to
# the sentence the screen shows, and an unlisted status falls to the generic
# refusal instead of echoing an internal code back at the visitor.
_ERR_MSG = {'closed': 'api_market_closed', 'deadline': 'api_deadline_passed',
            'badopt': 'api_no_such_option', 'balance': 'api_insufficient'}
_MARKET_FAIL = {'balance': 'api_subsidy_insufficient', 'subsidy': 'api_subsidy_too_small'}

@router.post('/api/mini/tip', tags=['users'])
async def mini_tip(body: TipBody, request: Request) -> dict:
    tg_id = await _user(request)
    _throttle(request, tg_id, 'tip')
    micro = _to_micro(body.amount)
    if micro <= 0:
        raise refuse(request, 400, 'api_amount_positive')
    max_micro = _cap_micro(config.MAX_TIP_USDC)
    if micro > max_micro:
        raise refuse(request, 400, 'api_cap_tip', cap=_fmt(max_micro))
    to = body.to.strip().lstrip('@')
    # Basenames first (name.base.eth -> on-chain address -> tg_id), then the
    # Telegram-username path, then a raw numeric tg_id.
    from bot import tip_targets
    target, bn_err = await tip_targets.resolve_tip_target(to)
    if bn_err:
        raise refuse(request, 404, 'api_basename_unknown', to=to)
    if target is None:
        target = await ledger.find_by_username(to)
    if target is None and to.isdigit():
        target = int(to)
    if target is None or not await ledger.user_exists(target):
        # Never mint a phantom user for a mistyped id: transfer() would create
        # one and the funds would be locked there forever (and inflate the
        # public Proof-of-Reserves liabilities).
        raise refuse(request, 404, 'api_user_not_found', to=to)
    if target == tg_id:
        raise refuse(request, 400, 'api_tip_self')
    async with _idempotent(request, 'tip', tg_id) as op:
        if not await ledger.transfer(tg_id, target, micro, idem=op.key):
            raise refuse(request, 400, 'api_insufficient')
        return await op.reply({'ok': True, 'new_balance': float(await ledger.balance(tg_id))})

class TradeBody(BaseModel):
    market_id: int
    option: int = Field(ge=0)
    amount: Decimal = Field(gt=0, allow_inf_nan=False)

@router.post('/api/mini/trade', tags=['markets'])
async def mini_trade(body: TradeBody, request: Request) -> dict:
    tg_id = await _user(request)
    _throttle(request, tg_id, 'trade')
    micro = _to_micro(body.amount)
    if micro <= 0:
        raise refuse(request, 400, 'api_amount_positive')
    if micro < config.MARKET_MIN_TRADE_MICRO:
        raise refuse(request, 400, 'api_amount_dust', min=_exact(config.MARKET_MIN_TRADE_MICRO))
    max_micro = _cap_micro(config.MARKET_MAX_TRADE_USDC)
    if micro > max_micro:
        raise refuse(request, 400, 'api_cap_trade', cap=_fmt(max_micro))
    async with _idempotent(request, 'trade', tg_id) as op:
        status, info = await ledger.buy_shares(body.market_id, tg_id, body.option, micro, idem=op.key)
        if status == 'toosmall':
            # The floor was already refused above, so the ledger reaching this
            # path with `toosmall` means the curve priced one share above what
            # was offered. `api_error_generic` used to answer that here.
            raise refuse(request, 400, 'api_amount_one_share')
        if status != 'ok':
            raise refuse(request, 400, _ERR_MSG.get(status, 'api_error_generic'))
        bal = float(await ledger.balance(tg_id))
        pos = await ledger.user_market_position(body.market_id, tg_id) or {}
        return await op.reply({'ok': True, 'info': info, 'new_balance': bal, 'position': pos})

class BetPlaceBody(BaseModel):
    bet_id: int
    option: int = Field(ge=0)
    amount: Decimal = Field(gt=0, allow_inf_nan=False)

@router.post('/api/mini/betplace', tags=['markets'])
async def mini_betplace(body: BetPlaceBody, request: Request) -> dict:
    tg_id = await _user(request)
    _throttle(request, tg_id, 'betplace')
    micro = _to_micro(body.amount)
    if micro <= 0:
        raise refuse(request, 400, 'api_amount_positive')
    max_micro = _cap_micro(config.MAX_BET_USDC)
    if micro > max_micro:
        raise refuse(request, 400, 'api_cap_bet', cap=_fmt(max_micro))
    async with _idempotent(request, 'betplace', tg_id) as op:
        res = await ledger.place_bet(body.bet_id, tg_id, body.option, micro, idem=op.key)
        if res != 'ok':
            raise refuse(request, 400, _ERR_MSG.get(res, 'api_error_generic'))
        return await op.reply({'ok': True, 'new_balance': float(await ledger.balance(tg_id))})

_ADDR_RE = re.compile(r'^0x[a-fA-F0-9]{40}$')

# Refusal copy keyed by the reason blocked_destination() / reserve_withdraw()
# actually returned — the same taxonomy the Telegram handler shows.
_WD_BLOCK_MSG = {
    'usdc': 'api_wd_contract',
    'zero': 'api_wd_zero',
    'hot_wallet': 'api_wd_bot_wallet',
    'vault': 'api_wd_vault',
    'x402': 'api_wd_x402',
}

_WD_REFUSAL = {'cap': 'api_wd_cap', 'blocked': 'api_wd_refused', 'balance': 'api_insufficient'}


async def _require_withdraw_wallet(request: Request, address: str) -> None:
    error = await withdrawal_address_error(address)
    if error == 'contract':
        raise refuse(request, 400, 'api_wd_contract')
    if error:
        raise refuse(request, 503, 'withdraw_check_unavailable')


def _exact(micro: int) -> str:
    """Exact USDC string for the summary the user confirms — no rounding,
    so the numbers on screen are the numbers the ledger debits."""
    d = Decimal(micro) / Decimal(MICRO)
    s = f'{d:.6f}'.rstrip('0').rstrip('.')
    return s if s else '0'


class WithdrawStageBody(BaseModel):
    address: str
    amount: Decimal = Field(gt=0, allow_inf_nan=False)


class WithdrawConfirmBody(BaseModel):
    token: str
    confirm: bool = True


@router.post('/api/mini/withdraw', tags=['users'])
async def mini_withdraw(body: WithdrawStageBody, request: Request) -> dict:
    """Step 1 of a Mini App payout: stage it, move nothing.

    Mirrors the /withdraw handler exactly (same checks, same order, same
    ledger calls), so a withdrawal started in the Mini App and one started in
    chat cannot behave differently. The debit happens only on the confirm
    call, and the staged row is single-use.
    """
    tg_id = await _user(request)
    addr = body.address.strip()
    if not _ADDR_RE.match(addr):
        raise refuse(request, 400, 'api_address_invalid')
    from eth_utils import is_address
    if not is_address(addr):
        raise refuse(request, 400, 'api_address_invalid')
    # First-party destinations burn the money; refused before the RPC probe.
    blocked = blocked_destination(addr)
    if blocked:
        raise refuse(request, 400, _WD_BLOCK_MSG.get(blocked, 'api_wd_refused'))
    micro = _to_micro(body.amount)
    if micro <= 0:
        raise refuse(request, 400, 'api_amount_positive')
    min_micro = _cap_micro(config.MIN_WITHDRAW_USDC)
    if micro < min_micro:
        raise refuse(request, 400, 'api_wd_minimum', min=_exact(min_micro))
    if await ledger.withdrawals_today(tg_id) >= config.MAX_WITHDRAWS_PER_DAY:
        raise refuse(request, 400, 'api_wd_daily_limit', limit=config.MAX_WITHDRAWS_PER_DAY)
    _throttle(request, tg_id, 'withdraw')
    await _require_withdraw_wallet(request, addr)
    fee_micro = base.withdraw_fee(micro)
    total_micro = micro + fee_micro
    bal = Decimal(await ledger.balance(tg_id))
    if bal < Decimal(total_micro) / Decimal(MICRO):
        raise refuse(request, 400, 'api_wd_shortfall',
                     need=_exact(total_micro), have=_exact(int(bal * MICRO)))
    token = await ledger.stage_withdraw(tg_id, addr, micro, fee_micro)
    after_micro = int(bal * MICRO) - total_micro
    return {
        'ok': True,
        'staged': True,
        'token': token,
        'address': addr,
        'amount': _exact(micro),
        'fee': _exact(fee_micro),
        'total': _exact(total_micro),
        'balance_after': _exact(max(0, after_micro)),
        'expires_in': config.WITHDRAW_CONFIRM_TTL_SECONDS,
    }


@router.post('/api/mini/withdraw/confirm', tags=['users'])
async def mini_withdraw_confirm(body: WithdrawConfirmBody, request: Request) -> dict:
    """Step 2: the tap that actually debits. Either verdict consumes the
    staged token, so a replayed request can never reserve a second payout."""
    tg_id = await _user(request)
    staged = await ledger.take_withdraw(tg_id, body.token)
    # After take_withdraw, a refusal retires this user's prompt. A rate
    # limit or transport error before the handler carries no such verdict.
    try:
        if staged is None:
            raise refuse(request, 410, 'api_wd_expired')
        if not body.confirm:
            return {'ok': False, 'cancelled': True,
                    'new_balance': float(await ledger.balance(tg_id))}
        amount_micro = int(staged['amount_micro'])
        fee_micro = int(staged['fee_micro'])
        to_address = staged['to_address']
        await _require_withdraw_wallet(request, to_address)
        # AML persists its own flags; the notify path is the bot's, so log here.
        warnings = await ledger.check_aml_withdraw(tg_id, amount_micro, to_address)
        if warnings:
            log.warning('AML flags on Mini App withdrawal for %s: %s', tg_id, warnings)
        wd_id, reason = await ledger.reserve_withdraw(tg_id, to_address, amount_micro, fee_micro)
        if wd_id is None:
            raise refuse(request, 400, _WD_REFUSAL.get(reason, 'api_error_generic'))
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), 'X-Withdrawal-Confirmation': 'closed'}
        raise
    return {
        'ok': True,
        'queued': True,
        'withdraw_id': wd_id,
        'amount': _exact(amount_micro),
        'fee': _exact(fee_micro),
        'new_balance': float(await ledger.balance(tg_id)),
    }

@router.get('/api/mini/onchain/{market_id}', tags=['markets'])
async def mini_onchain_market(market_id: int, request: Request) -> dict:
    """On-chain market detail for the Mini App: registry labels, live prices,
    contract state AND the viewer's own ERC-1155 balances (read from their
    active wallet, auth required) so the UI can show personal positions."""
    tg_id = await _user(request)
    from bot import onchain_market as om
    m = await ledger.get_onchain_market(market_id)
    if not m:
        raise refuse(request, 404, 'api_oc_not_found')
    options = _json.loads(m['options'])
    prices = await om.market_prices(market_id, len(options))
    info = await om.get_market_info(market_id)
    w = await ledger.get_active_wallet(tg_id)
    balances: list[int] = []
    if w:
        def _bals():
            c = om._market_contract(om._w3())
            cs = om.Web3.to_checksum_address(w['address'])
            return [c.functions.balanceOf(cs, market_id * 256 + i).call() for i in range(len(options))]

        balances = await asyncio.to_thread(_bals)
    return {
        'id': market_id,
        'question': m['question'],
        'close_at': m['close_at'],
        'wallet_address': w['address'] if w else None,
        'resolved': bool(info['resolved']),
        'cancelled': bool(info['cancelled']),
        'disputed': bool(info['disputed']),
        'winner': info['winning_outcome'],
        'escrow_micro': int(info['escrow_micro']),
        'options': [
            {
                'index': i,
                'label': o,
                'price_pct': as_pct(prices[i]),
                'shares': balances[i] if i < len(balances) else 0,
            }
            for i, o in enumerate(options)
        ],
    }


class CreateBody(BaseModel):
    kind: Literal['market', 'bet']
    question: str
    options: list[str]
    hours: float | None = None
    subsidy_usdc: Decimal = Field(default=Decimal("10.0"), gt=0, allow_inf_nan=False)

def _parse_deadline(hours: float | None) -> int | None:
    if not hours or hours <= 0:
        return None
    return int(time.time() + hours * 3600)

@router.post('/api/mini/create', tags=['markets'])
async def mini_create(body: CreateBody, request: Request) -> dict:
    tg_id = await _user(request)
    _throttle(request, tg_id, 'create')
    question = body.question.strip()
    options = [o.strip() for o in body.options if o.strip()]
    if len(question) < 5 or len(options) < 2:
        raise refuse(request, 400, 'api_question_short')
    if len(options) > 4 or max(len(o) for o in options) > 64:
        raise refuse(request, 400, 'api_options_limit')
    if len(question) > 200:
        raise refuse(request, 400, 'api_question_long')
    # A deadline past the ceiling is refused, never truncated: a creator who asked
    # for 60 days and got a market that closes in 30 has money locked on a clock
    # they did not choose, and the receipt would say it was created.
    if body.hours and body.hours > config.MARKET_MAX_DEADLINE_HOURS:
        raise refuse(request, 400, 'api_deadline_long', max=config.MARKET_MAX_DEADLINE_HOURS)
    close_at = _parse_deadline(body.hours)
    if body.kind == 'market':
        subsidy_micro = _to_micro(body.subsidy_usdc)
        min_micro = _cap_micro(config.MARKET_MIN_SUBSIDY_USDC)
        max_micro = _cap_micro(config.MARKET_MAX_SUBSIDY_USDC)
        if subsidy_micro < min_micro:
            raise refuse(request, 400, 'api_subsidy_min', min=_fmt(min_micro))
        if subsidy_micro > max_micro:
            raise refuse(request, 400, 'api_subsidy_max', max=_fmt(max_micro))
        async with _idempotent(request, 'create_market', tg_id) as op:
            mid = await ledger.create_market(
                tg_id, question, options, subsidy_micro, close_at=close_at, idem=op.key
            )
            # create_market answers with the id OR with a failure word — passing
            # 'balance' through used to report a market that was never created.
            if isinstance(mid, str):
                raise refuse(request, 400, _MARKET_FAIL.get(mid, 'api_error_generic'))
            return await op.reply({'ok': True, 'id': mid}, result_id=str(mid))
    if body.kind == 'bet':
        async with _idempotent(request, 'create_bet', tg_id) as op:
            bid = await ledger.create_bet(tg_id, question, options, close_at=close_at, idem=op.key)
            return await op.reply({'ok': True, 'id': bid}, result_id=str(bid))

class LangBody(BaseModel):
    lang: Literal['ru', 'en', 'zh']

@router.post('/api/mini/lang', tags=['users'])
async def mini_lang(body: LangBody, request: Request) -> dict:
    tg_id = await _user(request)
    await ledger.set_setting(tg_id, 'lang', body.lang)
    return {'ok': True, 'lang': body.lang}

# The one share image the bundle has, at the path the bundle serves it from:
# ``pages_build_output_dir`` is ``web/static``, so the URL a crawler fetches has
# no ``/static/`` in it. A picture that 404s is a card the platform draws
# without one, so every absolute card — og:image, twitter:image,
# fc:miniapp.imageUrl (spelled in the template), fc:frame:image — names this
# file, and test_no_share_image_points_at_a_path_the_bundle_does_not_have
# resolves each one against the directory.
SHARE_IMAGE = "/og-card.png"


def public_base_url() -> str:
    """https://host part where the Mini App lives (used for WebApp buttons).

    Prefers MINI_APP_URL (dedicated, works in polling mode too), then
    WEBHOOK_URL. Falls back to a http://HOST:PORT that Telegram will reject,
    logging a clear warning so the misconfiguration is obvious.
    """
    for cand in (config.MINI_APP_URL, config.WEBHOOK_URL):
        if cand:
            base = '/'.join(str(cand).split('/')[:3]).rstrip('/')
            if base.startswith(('http://', 'https://')):
                return base
    log.warning(
        'MINI_APP_URL / WEBHOOK_URL not set — WebApp '
        'button will use http://%s:%s, which Telegram rejects (https required). '
        'Set MINI_APP_URL=https://your-public-host', config.WEB_HOST, config.WEB_PORT)
    return f'http://{config.WEB_HOST}:{config.WEB_PORT}'
