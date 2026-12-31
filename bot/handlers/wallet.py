"""Wallet handlers: balance, deposit, link, confirm, import/export, withdraw."""
import html
import logging
import time
from decimal import Decimal

from aiogram import F, types
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from eth_utils import is_address, to_checksum_address

from .. import i18n
from ..chain.network import withdrawal_address_error
from ..ledger import blocked_destination
from . import _common as common

log = logging.getLogger("tipbot.wallet")


async def _notify_aml(bot, tg_id: int, warnings: list[str]) -> None:
    """Send AML flags to the configured admin chat (no-op if unset)."""
    chat_id = common.config.SOLVENCY_ALERT_CHAT_ID
    if not chat_id:
        # The flag has no other recipient and no retry, and nothing else in the
        # request path notices: without this line the only record that the platform
        # saw a sanctioned counterparty is a database row nobody reads.
        log.warning("no alert chat configured, an AML flag for tg_id=%s was not sent", tg_id)
        return
    text = (
        f"<b>AML flag</b> (user <code>{tg_id}</code>):\n"
        + "\n".join(f"• {html.escape(w)}" for w in warnings)
    )
    await bot.send_message(chat_id, text, parse_mode="HTML")


async def _balance_text(tg_id: int) -> str:
    await common.ledger.ensure_user(tg_id, None)
    lang = await common.user_lang(tg_id)
    bal = await common.ledger.balance(tg_id)
    addr = await common.ledger.linked_address(tg_id)
    link_line = i18n.t(lang, 'bal_linked', addr=common._esc(addr)) if addr else i18n.t(lang, 'bal_nolink')
    pos = await common.ledger.user_positions(tg_id)
    bets_line = ''
    if pos:
        stake = sum(p['stake_micro'] for p in pos)
        potential = sum(p['potential_micro'] for p in pos)
        bets_line = i18n.t(lang, 'bal_ingame', n=len(pos), stake=common._fmt(stake), pot=common._fmt(potential))
    fees = await common.ledger.creator_fees(tg_id)
    fees_line = i18n.t(lang, 'bal_fees', fees=common._fmt(fees)) if fees else ''
    bal_str = f'{bal:.6f}'.rstrip('0').rstrip('.')
    return i18n.t(lang, 'menu_balance', bal=bal_str) + f'{link_line}{bets_line}{fees_line}'

async def _deposit_details(tg_id: int, *, deploy: bool = False) -> tuple[str, str | None]:
    """Resolve one address for both the message and its QR code."""
    import asyncio

    from bot import create2

    lang = await common.user_lang(tg_id)
    if create2.is_create2_enabled():
        try:
            if deploy:
                addr = await create2.deploy_proxy(tg_id)
                if addr:
                    await common.ledger.set_create2_proxy(tg_id, addr)
            else:
                registered = await common.ledger.create2_proxy_of(tg_id)
                addr = await asyncio.to_thread(create2.verified_proxy, tg_id) if registered else None
                if addr and registered.lower() != addr.lower():
                    addr = None
        except Exception:
            log.warning("CREATE2 deposit address unavailable", exc_info=True)
            addr = None
        if not addr:
            return i18n.t(lang, 'dep_not_ready'), None
        mid = i18n.t(lang, 'dep_personal_note').lstrip()
    else:
        addr = str(common.base.hot_wallet())
        linked = await common.ledger.linked_address(tg_id)
        mid = i18n.t(lang, 'dep_linked', addr=common._esc(linked)) if linked else i18n.t(lang, 'dep_claim')
    head = i18n.t(lang, 'dep_head')
    public = i18n.t(lang, 'dep_public')
    disc = i18n.t(lang, 'dep_disclaimer')
    return f'{head}\n\n<code>{addr}</code>\n\n{mid}\n{public}\n\n{disc}', addr


async def _deposit_text(tg_id: int) -> str:
    return (await _deposit_details(tg_id))[0]


async def _donate_text(bot, tg_id: int) -> str:
    uname = await common._get_bot_username(bot)
    link = f'https://t.me/{uname}?start=donate_{tg_id}'
    return i18n.t(await common.user_lang(tg_id), 'donate_text', link=link)

@common.router.message(Command('balance'))
async def cmd_balance(message: types.Message) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    await message.answer(await _balance_text(message.from_user.id))

@common.router.message(Command('deposit'))
async def cmd_deposit(message: types.Message) -> None:
    if not await common.require_private(message):
        return
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    text, show_addr = await _deposit_details(message.from_user.id, deploy=True)
    if not show_addr:
        await message.answer(text)
        return
    lang = await common.user_lang(message.from_user.id)
    qr = await common._qr_bytes(show_addr)
    scan = common.config.BASESCAN_URL
    if qr:
        await message.answer_photo(BufferedInputFile(qr, filename='qr.png'), caption=text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=i18n.t(lang, 'deposit_qr_button'), url=f'{scan}/address/' + show_addr)]]))
    else:
        await message.answer(text)

@common.router.message(Command('donate'))
async def cmd_donate(message: types.Message) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    await message.answer(await _donate_text(message.bot, message.from_user.id))

@common.router.message(Command('claim'))
async def cmd_claim(message: types.Message) -> None:
    if not await common.require_private(message):
        return
    lang = await common.user_lang(message.from_user.id)
    parts = message.text.strip().split()
    # aiogram stops on the first match. Both /claim forms share this entry point.
    if len(parts) == 2 and parts[1].startswith("ct_"):
        from .breakthrough import cmd_claim_dividends

        await cmd_claim_dividends(message)
        return
    if len(parts) != 2 or not common.TX_HASH_RE.match(parts[1]):
        await message.answer(i18n.t(lang, 'claim_format_tx'))
        return
    # Enforce the same DEPOSIT_CONFIRM_BLOCKS maturity gate as the scanner:
    # crediting a deposit that may still be reorged mints unbacked balance.
    cutoff = await common.base.deposit_cutoff()
    if cutoff is None:
        await message.answer(i18n.t(lang, 'claim_unavailable'))
        return
    ok, amount_micro, sender, reason = await common.ledger.claim(message.from_user.id, parts[1].lower(), maturity_block=cutoff)
    if not ok:
        if reason == 'not_owner':
            await message.answer(i18n.t(lang, 'confirm_not_owner', addr=common._esc(sender)))
            return
        await message.answer(i18n.t(lang, 'claim_fail'))
        return
    bal = await common.ledger.balance(message.from_user.id)
    await message.answer(i18n.t(lang, 'claim_ok', amount=common._fmt(amount_micro), bal=f'{bal:.6f}'.rstrip('0').rstrip('.')))

@common.router.message(Command('link'))
async def cmd_link(message: types.Message) -> None:
    if not await common.require_private(message):
        return
    lang = await common.user_lang(message.from_user.id)
    parts = message.text.strip().split()
    if len(parts) != 2 or not common.USDC_ADDR_RE.match(parts[1]) or (not is_address(parts[1])):
        await message.answer(i18n.t(lang, 'link_need_address'))
        return
    address = to_checksum_address(parts[1])
    nonce = await common.ledger.new_link_nonce(message.from_user.id, address)
    sign_text = f'Tippy: link {message.from_user.id}:{nonce}'
    await message.answer(i18n.t(lang, 'link_sign_prompt', text=sign_text))

@common.router.message(Command('confirm'))
async def cmd_confirm(message: types.Message) -> None:
    if not await common.require_private(message):
        return
    lang = await common.user_lang(message.from_user.id)
    parts = message.text.strip().split()
    if len(parts) != 2 or not common.SIG_RE.match(parts[1]):
        await message.answer(i18n.t(lang, 'confirm_need_signature'))
        return
    row = await common.ledger.get_link_nonce(message.from_user.id)
    if not row:
        await message.answer(i18n.t(lang, 'confirm_no_nonce'))
        return
    address, nonce = (row['address'], row['nonce'])
    if int(time.time()) - row['created_at'] > common.config.LINK_NONCE_TTL_SECONDS:
        await message.answer(i18n.t(lang, 'confirm_expired', min=str(common.config.LINK_NONCE_TTL_SECONDS // 60)))
        return
    sign_text = f'Tippy: link {message.from_user.id}:{nonce}'
    try:
        recovered = await common.base.recover_signer(sign_text, parts[1])
    except Exception:
        await message.answer(i18n.t(lang, 'confirm_sig_error'))
        return
    if recovered.lower() != address.lower():
        await message.answer(i18n.t(lang, 'confirm_bad_sig'))
        return
    await common.ledger.confirm_link(message.from_user.id, address, nonce)
    # Only auto-claim deposits past DEPOSIT_CONFIRM_BLOCKS: linking a wallet
    # must not become a reorg bypass of the scanner's maturity gate. If the
    # chain is unreachable, the link still works and the scanner credits
    # matured deposits later (/claim also waits for the gate).
    cutoff = await common.base.deposit_cutoff()
    claimed = (
        await common.ledger.claim_for_sender(message.from_user.id, address, maturity_block=cutoff)
        if cutoff is not None else []
    )
    extra = i18n.t(lang, 'confirm_extra', n=len(claimed)) if claimed else ''
    await message.answer(i18n.t(lang, 'confirm_ok', addr=common._esc(address), extra=extra))

@common.router.message(Command('wallet'))
async def cmd_wallet(message: types.Message) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    lang = await common.user_lang(message.from_user.id)
    parts = message.text.strip().split()

    # /wallet export — show address only (key export disabled for security)
    if len(parts) > 1 and parts[1].lower() == 'export':
        if not await common.require_private(message):
            return
        row = await common.ledger.get_active_wallet(message.from_user.id)
        if not row:
            row = await _ensure_wallet(message.from_user.id)
        await message.answer(i18n.t(lang, 'wallet_export_secure', addr=common._h(row['address'])))
        return

    # /wallet new — create new wallet slot
    if len(parts) > 1 and parts[1].lower() == 'new':
        row, err = await common.ledger.create_wallet_slot(message.from_user.id)
        if err == 'wallet_limit_reached':
            await message.answer(i18n.t(lang, 'wallet_limit_reached', max=common.config.MAX_WALLETS_PER_USER))
            return
        if err:
            await message.answer(i18n.t(lang, 'wallet_help'))
            return
        await message.answer(i18n.t(lang, 'wallet_new_ok', addr=common._h(row['address']), slot=row['slot']))
        return

    # /wallet — show all slots
    text, kb = await wallet_screen(message.from_user.id, lang)

    # On-chain identity: show the active wallet's Basename, if it has one.
    try:
        from bot.tip_targets import display_name_for
        bname = await display_name_for(message.from_user.id)
        if bname:
            text += f"\n\n<b>{common._esc(bname)}</b>"
    except Exception:
        pass  # RPC down — wallet view must not break

    await message.answer(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb) if kb else None
    )

@common.router.callback_query(F.data == 'wallet_new')
async def cb_wallet_new(cb: types.CallbackQuery) -> None:
    if not cb.from_user:
        return
    lang = await common.user_lang(cb.from_user.id)
    row, err = await common.ledger.create_wallet_slot(cb.from_user.id)
    if err == 'wallet_limit_reached':
        await cb.answer(i18n.t(lang, 'wallet_limit_reached', max=common.config.MAX_WALLETS_PER_USER), show_alert=True)
        return
    if err:
        await cb.answer()
        return
    await cb.answer(i18n.t(lang, 'wallet_new_ok', addr=common._h(row['address']), slot=row['slot']), show_alert=True)
    # Refresh the wallet list
    await _refresh_wallet_list(cb, cb.from_user.id, lang)

@common.router.callback_query(F.data.startswith('wallet_sel:'))
async def cb_wallet_sel(cb: types.CallbackQuery) -> None:
    if not cb.from_user:
        return
    wallet_id = common._parse_cb_id(cb.data, 'wallet_sel:')
    if wallet_id is None:
        await cb.answer()
        return
    lang = await common.user_lang(cb.from_user.id)
    ok = await common.ledger.set_active_wallet(cb.from_user.id, wallet_id)
    if not ok:
        await cb.answer()
        return
    wallets = await common.ledger.get_wallets(cb.from_user.id)
    active = next((w for w in wallets if w['id'] == wallet_id), None)
    if active:
        await cb.answer(i18n.t(lang, 'wallet_active_switched', slot=active['slot'], addr=common._h(active['address'])), show_alert=True)
    await _refresh_wallet_list(cb, cb.from_user.id, lang)

def _wallet_list_view(wallets: list[dict], lang: str) -> tuple[str, list[list[InlineKeyboardButton]]]:
    """The wallet screen as (text, keyboard rows).

    The /wallet command and the post-switch refresh rendered this from two
    copies of the same 20 lines, so a change to one left the other behind.
    """
    slot_lines = [
        i18n.t(lang, 'wallet_slot_line',
               marker='●' if w['active'] else '○', slot=w['slot'],
               addr=common._esc(w['address']))
        for w in wallets
    ]
    kb: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for w in wallets:
        row.append(InlineKeyboardButton(
            text=common.btn_text(f"{'●' if w['active'] else '○'} {w['slot']}"),
            callback_data=f"wallet_sel:{w['id']}"))
        if len(row) == 5:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    if len(wallets) < common.config.MAX_WALLETS_PER_USER:
        kb.append([InlineKeyboardButton(
            text=i18n.t(lang, 'wallet_new_btn',
                        count=len(wallets), max=common.config.MAX_WALLETS_PER_USER),
            callback_data="wallet_new")])
    active = next((w for w in wallets if w['active']), wallets[0])
    text = i18n.t(lang, 'wallet_list',
                  count=len(wallets),
                  max=common.config.MAX_WALLETS_PER_USER,
                  slots='\n'.join(slot_lines),
                  active_slot=active['slot'],
                  active_addr=common._h(active['address']))
    return text, kb


async def wallet_screen(tg_id: int, lang: str) -> tuple[str, list[list[InlineKeyboardButton]]]:
    """/wallet and the menu's «Кошелёк» button open the same screen: a user with
    no slot yet gets one, because the alternative is an empty message."""
    wallets = await common.ledger.get_wallets(tg_id)
    if not wallets:
        await _ensure_wallet(tg_id)
        wallets = await common.ledger.get_wallets(tg_id)
    return _wallet_list_view(wallets, lang)


async def _refresh_wallet_list(cb: types.CallbackQuery, tg_id: int, lang: str) -> None:
    """Edit the message to show updated wallet list."""
    wallets = await common.ledger.get_wallets(tg_id)
    if not wallets:
        await _ensure_wallet(tg_id)
        wallets = await common.ledger.get_wallets(tg_id)
    text, kb = _wallet_list_view(wallets, lang)
    try:
        await cb.message.edit_text(
            text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb) if kb else None
        )
    except Exception as e:
        log.info("wallet list edit refused for %s: %s", tg_id, e)

@common.router.message(Command('import'))
async def cmd_import(message: types.Message) -> None:
    if not await common.require_private(message):
        return
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    lang = await common.user_lang(message.from_user.id)
    parts = message.text.strip().split()
    if len(parts) < 2:
        await message.answer(i18n.t(lang, 'import_format'))
        return
    seed = ' '.join(parts[1:])
    if not common.wallets.is_valid_seed(seed):
        await message.answer(i18n.t(lang, 'import_bad_seed'))
        return
    try:
        address, key = common.wallets.wallet_from_seed(seed)
    except Exception:
        await message.answer(i18n.t(lang, 'import_seed_error'))
        return
    own = await common.ledger.wallet_address(message.from_user.id)
    if own and own.lower() != address.lower():
        await message.answer(i18n.t(lang, 'import_has_wallet', addr=common._esc(own)))
        return
    if not own and await common.ledger.wallet_address_exists(address):
        await message.answer(i18n.t(lang, 'import_wallet_taken', addr=common._esc(address)))
        return
    await common.ledger.save_wallet(message.from_user.id, address, common.wallets.encrypt(key), common.wallets.encrypt(seed))
    await message.answer(i18n.t(lang, 'import_ok', addr=common._esc(address)))

@common.router.message(Command('export'))
async def cmd_export(message: types.Message) -> None:
    if not await common.require_private(message):
        return
    lang = await common.user_lang(message.from_user.id)
    if message.from_user.id != common.config.ADMIN_TG_ID:
        await message.answer(i18n.t(lang, 'admin_only'))
        return
    await message.answer(i18n.t(lang, 'hot_wallet_admin', addr=common._h(common.base.hot_wallet())))

async def _ensure_wallet(tg_id: int) -> dict:
    """Ensure user has at least one wallet (slot 1)."""
    row = await common.ledger.get_active_wallet(tg_id)
    if row:
        return row
    wallets = await common.ledger.get_wallets(tg_id)
    if wallets:
        return wallets[0]
    row, _err = await common.ledger.create_wallet_slot(tg_id)
    if row:
        return row
    # Fallback: legacy save
    address, key, seed = common.wallets.new_wallet()
    await common.ledger.save_wallet(tg_id, address, common.wallets.encrypt(key), common.wallets.encrypt(seed))
    return await common.ledger.get_wallet(tg_id)

# The ledger blocks known destinations. Other addresses require a fresh RPC check.
_WD_BLOCK_KEY = {
    "usdc": "withdraw_contract",
    "contract": "withdraw_contract",
    "unavailable": "withdraw_check_unavailable",
    "zero": "withdraw_block_zero",
    "hot_wallet": "withdraw_block_hot",
    "vault": "withdraw_block_vault",
    "x402": "withdraw_block_x402",
}


@common.router.message(Command('withdraw'))
async def cmd_withdraw(message: types.Message) -> None:
    if not await common.require_private(message):
        return
    lang = await common.user_lang(message.from_user.id)
    parts = message.text.strip().split()
    if len(parts) != 3 or not common.USDC_ADDR_RE.match(parts[1]) or (not common.AMOUNT_RE.match(parts[2])):
        await message.answer(i18n.t(lang, 'withdraw_format'))
        return
    to_address = parts[1]
    if not is_address(to_address):
        await message.answer(i18n.t(lang, 'withdraw_bad_address'))
        return
    # First-party destinations come before the contract probe: a payout to the
    # hot wallet, vault or x402 pool IS a contract call that succeeds and loses
    # the money, so the RPC answer would only ever confirm the refusal below.
    blocked = blocked_destination(to_address)
    if blocked:
        await message.answer(i18n.t(lang, _WD_BLOCK_KEY.get(blocked, 'withdraw_block_changed')))
        return
    amount = Decimal(parts[2])
    if amount <= 0:
        await message.answer(i18n.t(lang, 'rain_need_positive'))
        return
    if amount < common.config.MIN_WITHDRAW_USDC:
        await message.answer(i18n.t(lang, 'withdraw_min', n=f'{common.config.MIN_WITHDRAW_USDC:.2f}'))
        return
    if await common.ledger.withdrawals_today(message.from_user.id) >= common.config.MAX_WITHDRAWS_PER_DAY:
        await message.answer(i18n.t(lang, 'withdraw_daily_limit', n=str(common.config.MAX_WITHDRAWS_PER_DAY)))
        return
    wait = await common._throttle(message.from_user.id, 'withdraw')
    if wait:
        await message.answer(wait)
        return
    error = await withdrawal_address_error(to_address)
    if error:
        await message.answer(i18n.t(lang, _WD_BLOCK_KEY[error]))
        return
    amount_micro = common._to_micro(amount)
    fee_micro = common.base.withdraw_fee(amount_micro)
    total_micro = amount_micro + fee_micro
    bal = await common.ledger.balance(message.from_user.id)
    if bal < Decimal(total_micro) / Decimal(10 ** common.config.USDC_DECIMALS):
        bal_str = f'{bal:.6f}'.rstrip('0').rstrip('.')
        await message.answer(i18n.t(lang, 'withdraw_balance_short', need=common._fmt(total_micro), fee=common._fmt(fee_micro), bal=bal_str))
        return
    # Nothing has moved yet: /withdraw only stages the payout. A mistyped
    # address is irreversible on-chain, so the debit waits for a deliberate
    # second tap on the summary above.
    token = await common.ledger.stage_withdraw(
        message.from_user.id, to_address, amount_micro, fee_micro
    )
    mins = max(1, common.config.WITHDRAW_CONFIRM_TTL_SECONDS // 60)
    await message.answer(
        i18n.t(lang, 'withdraw_confirm',
               amount=common._fmt(amount_micro), fee=common._fmt(fee_micro),
               total=common._fmt(total_micro), addr=common._esc(to_address),
               after=f'{(bal - Decimal(total_micro) / Decimal(10 ** common.config.USDC_DECIMALS)):.6f}'.rstrip('0').rstrip('.'),
               mins=str(mins)),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=i18n.t(lang, 'withdraw_confirm_btn'),
                                 callback_data=f'wd:y:{token}'),
            InlineKeyboardButton(text=i18n.t(lang, 'withdraw_cancel_btn'),
                                 callback_data=f'wd:n:{token}'),
        ]])
    )


@common.router.callback_query(F.data.startswith('wd:'))
async def cb_withdraw_confirm(cb: types.CallbackQuery) -> None:
    """Second half of /withdraw: the tap that actually debits the balance."""
    if not cb.from_user:
        return
    lang = await common.user_lang(cb.from_user.id)
    _, verdict, token = cb.data.split(':', 2)
    # take_withdraw is the single-use gate: one tap consumes the staged row, so
    # a double-click or a replayed callback cannot reserve the payout twice.
    staged = await common.ledger.take_withdraw(cb.from_user.id, token)
    if staged is None:
        await cb.answer(i18n.t(lang, 'withdraw_confirm_expired'), show_alert=True)
        await _edit_withdraw_prompt(cb, i18n.t(lang, 'withdraw_confirm_expired'))
        return
    if verdict != 'y':
        await cb.answer(i18n.t(lang, 'withdraw_cancelled'))
        await _edit_withdraw_prompt(cb, i18n.t(lang, 'withdraw_cancelled'))
        return
    # The address may have acquired code since the summary was shown.
    error = await withdrawal_address_error(staged['to_address'])
    if error:
        text = i18n.t(lang, _WD_BLOCK_KEY[error])
        await cb.answer(text, show_alert=True)
        await _edit_withdraw_prompt(cb, text)
        return
    amount_micro = int(staged['amount_micro'])
    fee_micro = int(staged['fee_micro'])
    total_micro = amount_micro + fee_micro
    # AML runs where the money actually moves: a staged-then-cancelled request
    # must not age the user's flags.
    warnings = await common.ledger.check_aml_withdraw(
        cb.from_user.id, amount_micro, staged['to_address']
    )
    if warnings:
        try:
            await _notify_aml(cb.message.bot, cb.from_user.id, warnings)
        except Exception as e:  # never block a withdrawal on a notify failure
            logging.getLogger("tipbot.aml").warning("failed to send AML alert: %s", e)
    wd_id, reason = await common.ledger.reserve_withdraw(
        cb.from_user.id, staged['to_address'], amount_micro, fee_micro
    )
    if wd_id is None:
        text = await _withdraw_refusal(cb.from_user.id, lang, reason, total_micro, fee_micro)
        await cb.answer(text, show_alert=True)
        await _edit_withdraw_prompt(cb, text)
        return
    await cb.answer(i18n.t(lang, 'withdraw_queued_short'))
    await _edit_withdraw_prompt(
        cb, i18n.t(lang, 'withdraw_queued',
                   amount=common._fmt(amount_micro), fee=common._fmt(fee_micro))
    )


async def _withdraw_refusal(tg_id: int, lang: str, reason: str,
                            total_micro: int, fee_micro: int) -> str:
    """Name the real reason the payout was refused.

    'cap' and 'blocked' are not balance problems. Telling a funded user they
    are broke sends them off fixing something that is not broken.
    """
    if reason == 'cap':
        return i18n.t(lang, 'withdraw_daily_limit',
                      n=str(common.config.MAX_WITHDRAWS_PER_DAY))
    if reason == 'blocked':
        return i18n.t(lang, 'withdraw_block_changed')
    bal = await common.ledger.balance(tg_id)
    return i18n.t(lang, 'withdraw_balance_short',
                  need=common._fmt(total_micro), fee=common._fmt(fee_micro),
                  bal=f'{bal:.6f}'.rstrip('0').rstrip('.'))


async def _edit_withdraw_prompt(cb: types.CallbackQuery, text: str) -> None:
    """Replace the confirm prompt with its outcome — the receipt or the refusal.

    A screen still showing the confirm button under either is a button the user is
    invited to press again, so when the edit is refused the text goes out as a new
    message instead of vanishing.
    """
    await common.paint_or_send(cb, text, what="withdraw prompt")

@common.router.message(Command('tx'))
async def cmd_tx(message: types.Message) -> None:
    lang = await common.user_lang(message.from_user.id)
    parts = message.text.strip().split()
    if len(parts) != 2 or not common.TX_HASH_RE.match(parts[1]):
        await message.answer(i18n.t(lang, 'tx_format'))
        return
    info = await common.base.tx_info(parts[1])
    if not info:
        await message.answer(i18n.t(lang, 'tx_not_found'))
    else:
        status = '… pending' if info['status'] is None else '✓ confirmed' if info['status'] else '× reverted'
        usdc_line = ''
        if info['value_micro'] is not None:
            usdc_line = f"USDC: <b>{common._fmt(info['value_micro'])} USDC</b> → <code>{common._h(info['usdc_to'])}</code>"
        to_addr = common._h(info['to'] or 'contract creation')
        await message.answer(i18n.t(lang, 'tx_info', from_addr=common._h(info['from']), to_addr=to_addr, status=status, usdc_line=usdc_line, url=f"{common.config.BASESCAN_URL}/tx/{info['hash']}"))
