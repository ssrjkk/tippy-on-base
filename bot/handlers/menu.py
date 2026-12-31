"""Menu / onboarding / settings handlers."""
import html
import logging

from aiogram import F, types
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from .. import i18n, tip_targets
from ..fees import win_fee_pct_label
from . import _common as common
from .bets import _bets_text, _market_detail_text
from .paywall import _paywall_list_text
from .stats import _history_text, _stats_text, _top_text
from .wallet import _balance_text, _deposit_text, _donate_text

log = logging.getLogger("tipbot.menu")


async def _lang(tg_id: int) -> str:
    return i18n.norm((await common.ledger.get_settings(tg_id)).get('lang'))

async def _fmt_balance(tg_id: int) -> str:
    bal = await common.ledger.balance(tg_id)
    return f'{bal:.6f}'.rstrip('0').rstrip('.')

def _public_site() -> str | None:
    from web.mini import public_base_url

    url = public_base_url()
    return url if url.startswith("https://") and url.removeprefix("https://") else None


def _about_text(lang: str) -> str:
    text = f"{i18n.t(lang, 'about_title')}\n\n{i18n.t(lang, 'about_body')}"
    site = _public_site()
    if site:
        url = html.escape(site)
        text += f'\n\n<b>{i18n.t(lang, "about_website")}</b>: <a href="{url}">{url.removeprefix("https://")}</a>'
    return text


@common.router.message(Command('about'))
async def cmd_about(message: types.Message) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    lang = await _lang(message.from_user.id)
    await message.answer(_about_text(lang), reply_markup=common._menu_kb(lang), disable_web_page_preview=False)

@common.router.message(Command('app'))
async def cmd_app(message: types.Message) -> None:
    lang = await _lang(message.from_user.id)
    site = _public_site()
    if not site:
        await message.answer(i18n.t(lang, 'app_unavailable'), reply_markup=common._menu_kb(lang))
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=i18n.t(lang, 'app_open'), web_app=WebAppInfo(url=site + '/app'))
    ]])
    await message.answer(i18n.t(lang, 'app_description'), reply_markup=kb)

@common.router.callback_query(F.data == 'about')
async def cb_about(cb: types.CallbackQuery) -> None:
    user = cb.from_user
    if not user:
        return
    lang = await _lang(user.id)
    await common._edit_menu(cb, _about_text(lang), common._menu_kb(lang))
    await cb.answer()

@common.router.message(Command('language'))
async def cmd_language(message: types.Message) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    lang = await _lang(message.from_user.id)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=i18n.LANG_NAME[code], callback_data=f'setlang:{code}')] for code in i18n.LANGS])
    await message.answer(i18n.t(lang, 'lang_title'), reply_markup=kb)

@common.router.callback_query(F.data.startswith('setlang:'))
async def cb_setlang(cb: types.CallbackQuery) -> None:
    user = cb.from_user
    if not user:
        return
    parts = cb.data.split(':', 1)
    if len(parts) != 2:
        await cb.answer()
        return
    code = parts[1]
    if code not in i18n.LANGS:
        await cb.answer()
        return
    await common.ledger.set_setting(user.id, 'lang', code)
    await common._edit_menu(cb, f"{i18n.t(code, 'lang_set', name=i18n.LANG_NAME[code])}\n\n{i18n.t(code, 'menu_balance', bal=await _fmt_balance(user.id))}", common._menu_kb(code))
    await cb.answer()

@common.router.message(Command('start', 'help'))
async def cmd_start(message: types.Message, command: CommandObject) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    args = command.args
    if command.command == 'start' and args:
        m = common.DONATE_LINK_RE.match(args)
        if m:
            await _donate_landing(message, int(m.group(1)))
            return
        m = common.BET_LINK_RE.match(args)
        if m:
            await _send_market_deep_link(message, int(m.group(1)))
            return
        m = common.PAYWALL_LINK_RE.match(args)
        if m:
            await _send_paywall_deep_link(message, int(m.group(1)))
            return
    if command.command == 'start':
        name = message.from_user.username or f'id{message.from_user.id}'
        lang = await _lang(message.from_user.id)
        bal = await common.ledger.balance(message.from_user.id)
        bal_s = f'{bal:.6f}'.rstrip('0').rstrip('.')
        welcome = f"{i18n.t(lang, 'start_hi', name=common._h(name))}\n\n{i18n.t(lang, 'start_intro')}\n\n{i18n.t(lang, 'menu_balance', bal=bal_s)}\n\n{i18n.t(lang, 'start_try')}"
        await message.answer(welcome, reply_markup=common._menu_kb(lang))
        return
    lang = await _lang(message.from_user.id)
    await message.answer(common.help_text(lang), reply_markup=common._menu_kb(lang))

@common.router.message(Command('menu'))
async def cmd_menu(message: types.Message) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    lang = await _lang(message.from_user.id)
    await message.answer(i18n.t(lang, 'menu_balance', bal=await _fmt_balance(message.from_user.id)), reply_markup=common._menu_kb(lang))

async def _donate_landing(message: types.Message, target_id: int) -> None:
    creator = await common.ledger.username_of(target_id) or await tip_targets.display_name_for(target_id) or f'id{target_id}'
    addr = common.base.hot_wallet()
    lang = await _lang(message.from_user.id)
    caption = i18n.t(lang, 'donate_support', user=common._h(creator), addr=common._h(addr))
    qr = await common._qr_bytes(addr)
    if qr:
        await message.answer_photo(BufferedInputFile(qr, filename='qr.png'), caption=caption, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=i18n.t(lang, 'btn_donate_page'), callback_data='donate')]]))
    else:
        await message.answer(caption)
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)

async def _send_market_deep_link(message: types.Message, bet_id: int) -> None:
    """?start=bet_<id> from a shared market page: show the market + bet buttons.

    Turns the web dashboard into an onboarding funnel — anyone who opens a
    shared market link lands here and can place a bet in two taps.
    """
    view = await common.ledger.market_view(bet_id)
    if not view:
        await message.answer(i18n.t(await _lang(message.from_user.id), 'deep_link_market_not_found'))
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=common.btn_text(f"{o['index'] + 1}) {o['label'][:22]} — {o['probability']}%"), callback_data=f"betq:{bet_id}:{o['index']}")] for o in view['options']] + [[InlineKeyboardButton(text=i18n.t(await _lang(message.from_user.id), 'btn_all_markets_v2'), callback_data='bets')]])
    lang = await _lang(message.from_user.id)
    await message.answer(i18n.t(lang, 'deep_link_market') + '\n\n' + await _market_detail_text(view, message.from_user.id), reply_markup=kb)

async def _send_paywall_deep_link(message: types.Message, item_id: int) -> None:
    """?start=paywall_<id> from a shared Farcaster Frame / page: show the paid
    post with a one-tap buy button — the Frame funnel lands here."""
    item = await common.ledger.paywall_item(item_id)
    if item is None:
        await message.answer(i18n.t(await _lang(message.from_user.id), 'deep_link_paywall_not_found'))
        return
    lang = await _lang(message.from_user.id)
    price = common._fmt(int(item['price_micro']))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=i18n.t(lang, 'paywall_buy_btn', price=price),
                              callback_data=f'paywall_buy:{item_id}')],
        [InlineKeyboardButton(text=i18n.t(lang, 'paywall_all_btn'), callback_data='paywall_list')]])
    await message.answer(i18n.t(lang, 'deep_link_paywall') + '\n\n'
                         + i18n.t(lang, 'paywall_card', title=html.escape(item['title']), price=price),
                         reply_markup=kb)

@common.router.callback_query(F.data.startswith('paywall_buy:'))
async def cb_paywall_buy(cb: types.CallbackQuery) -> None:
    """One-tap purchase from a shared deep link (Farcaster Frame funnel)."""
    try:
        item_id = int(cb.data.split(':', 1)[1])
    except Exception:
        await cb.answer()
        return
    item = await common.ledger.paywall_item(item_id)
    lang = await _lang(cb.from_user.id)
    if item is None:
        await common._edit_menu(cb, i18n.t(lang, 'paywall_post_not_found'))
        return
    res = await common.ledger.buy_paywall(cb.from_user.id, item_id)
    content = html.escape(item['content'] or '')
    if res == 'ok':
        await common._edit_menu(cb, i18n.t(lang, 'paywall_bought_for', amount=common._fmt(int(item['price_micro'])), content=content))
    elif res == 'dup':
        await common._edit_menu(cb, i18n.t(lang, 'paywall_already_bought', content=content))
    elif res == 'self':
        await common._edit_menu(cb, i18n.t(lang, 'paywall_own_post'))
    else:
        await common._edit_menu(cb, i18n.t(lang, 'paywall_insufficient', amount=common._fmt(int(item['price_micro']))))
    await cb.answer()

@common.router.callback_query(F.data.in_({'bal', 'dep', 'top', 'hist', 'bets', 'donate', 'stats',
                                          'settings', 'betcreate', 'paywall_list', 'tip', 'ask',
                                          'wallet', 'miniapp', 'menu_more'}))
async def on_menu(cb: types.CallbackQuery) -> None:
    user = cb.from_user
    if not user:
        return
    lang = await _lang(user.id)
    # A screen edited over the menu without a keyboard of its own has to carry
    # the way back, or the menu is gone until the user retypes /menu.
    back = InlineKeyboardMarkup(inline_keyboard=[[common._back_row(lang)]])
    if cb.data == 'bal':
        await common._edit_menu(cb, await _balance_text(user.id), back)
    elif cb.data == 'dep':
        if getattr(getattr(cb.message, 'chat', None), 'type', None) != 'private':
            await cb.answer(i18n.t(lang, 'private_chat_only'), show_alert=True)
            return
        await common._edit_menu(cb, await _deposit_text(user.id), back)
    elif cb.data == 'top':
        await common._edit_menu(cb, await _top_text(user.id), back)
    elif cb.data == 'hist':
        await common._edit_menu(cb, await _history_text(user.id), back)
    elif cb.data == 'bets':
        text, kb = await _bets_text(user.id)
        await common._edit_menu(cb, text, kb)
    elif cb.data == 'donate':
        await common._edit_menu(cb, await _donate_text(cb.message.bot, user.id), back)
    elif cb.data == 'stats':
        await common._edit_menu(cb, await _stats_text(user.id), back)
    elif cb.data == 'settings':
        text, kb = await _settings_kb_text(user.id)
        await common._edit_menu(cb, text, kb)
    elif cb.data == 'menu_more':
        await common._edit_menu(cb, i18n.t(lang, 'menu_balance', bal=await _fmt_balance(user.id)),
                                common._more_kb(lang))
    elif cb.data == 'tip':
        # The button used to answer a paragraph about /tip; the chips flow is the
        # same one /tip with no arguments opens.
        from .tips import amount_kb
        amounts = amount_kb().inline_keyboard
        rows = [*amounts, [common._back_row(lang)]]
        prompt = i18n.t(lang, 'tip_pick_amount') if amounts else i18n.t(lang, 'tip_need_amount')
        await common._edit_menu(cb, prompt,
                                InlineKeyboardMarkup(inline_keyboard=rows))
    elif cb.data == 'ask':
        await common._edit_menu(cb, i18n.t(lang, 'hint_ask'), back)
    elif cb.data == 'wallet':
        from .wallet import wallet_screen
        text, rows = await wallet_screen(user.id, lang)
        await common._edit_menu(cb, text,
                                InlineKeyboardMarkup(inline_keyboard=[*rows, [common._back_row(lang)]]))
    elif cb.data == 'miniapp':
        site = _public_site()
        if not site:
            await common._edit_menu(cb, i18n.t(lang, 'app_unavailable'), back)
            await cb.answer()
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=i18n.t(lang, 'btn_mini_app'), web_app=WebAppInfo(url=site + '/app'))],
            [common._back_row(lang)]])
        await common._edit_menu(cb, i18n.t(lang, 'app_mini_description'), kb)
    elif cb.data == 'betcreate':
        await common._edit_menu(cb, i18n.t(lang, 'betcreate_hint_v2', pct=win_fee_pct_label(),
                                             default=common._default_deadline_label()), back)
    elif cb.data == 'paywall_list':
        text = await _paywall_list_text(lang, cb.from_user.id)
        if text is None:
            text = i18n.t(lang, 'paywall_empty')
        await common._edit_menu(cb, text, back)
    await cb.answer()

async def _settings_kb_text(tg_id: int) -> tuple[str, InlineKeyboardMarkup]:
    lang = await _lang(tg_id)
    s = await common.ledger.get_settings(tg_id)
    react = i18n.t(lang, 'on') if s['reaction_tips'] else i18n.t(lang, 'off')
    notif = i18n.t(lang, 'on') if s['notify_deposits'] else i18n.t(lang, 'off')
    text = f"{i18n.t(lang, 'set_title')}\n\n{i18n.t(lang, 'set_react', state=react)}\n\n{i18n.t(lang, 'set_notif', state=notif)}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=common.btn_text(i18n.t(lang, 'on') if s['reaction_tips'] else i18n.t(lang, 'off')), callback_data='set:react')], [InlineKeyboardButton(text=common.btn_text(i18n.t(lang, 'on') if s['notify_deposits'] else i18n.t(lang, 'off')), callback_data='set:notif')], [InlineKeyboardButton(text=i18n.t(lang, 'btn_lang', name=i18n.LANG_NAME[lang]), callback_data='set:lang')], [InlineKeyboardButton(text=i18n.t(lang, 'btn_back'), callback_data='menu')]])
    return (text, kb)

@common.router.message(Command('settings'))
async def cmd_settings(message: types.Message) -> None:
    await common.ledger.ensure_user(message.from_user.id, message.from_user.username)
    text, kb = await _settings_kb_text(message.from_user.id)
    await message.answer(text, reply_markup=kb)

@common.router.callback_query(F.data.startswith('set:'))
async def cb_settings(cb: types.CallbackQuery) -> None:
    user = cb.from_user
    if not user:
        return
    _, key = cb.data.split(':')
    if key == 'lang':
        lang = await _lang(user.id)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=i18n.LANG_NAME[code], callback_data=f'setlang:{code}')] for code in i18n.LANGS] + [[InlineKeyboardButton(text=i18n.t(lang, 'btn_back'), callback_data='settings')]])
        await common._edit_menu(cb, i18n.t(lang, 'lang_title'), kb)
        await cb.answer()
        return
    if key == 'react':
        cur = (await common.ledger.get_settings(user.id))['reaction_tips']
        await common.ledger.set_setting(user.id, 'reaction_tips', not cur)
    elif key == 'notif':
        cur = (await common.ledger.get_settings(user.id))['notify_deposits']
        await common.ledger.set_setting(user.id, 'notify_deposits', not cur)
    else:
        await cb.answer()
        return
    text, kb = await _settings_kb_text(user.id)
    await common._edit_menu(cb, text, kb)
    await cb.answer()

@common.router.callback_query(F.data == 'menu')
async def cb_menu(cb: types.CallbackQuery) -> None:
    user = cb.from_user
    if not user:
        return
    lang = await _lang(user.id)
    await common._edit_menu(cb, i18n.t(lang, 'menu_balance', bal=await _fmt_balance(user.id)), common._menu_kb(lang))
    await cb.answer()

@common.router.message(Command('broadcast'))
async def cmd_broadcast(message: types.Message) -> None:
    if common.config.ADMIN_TG_ID is None or message.from_user.id != common.config.ADMIN_TG_ID:
        await message.answer(i18n.t(await _lang(message.from_user.id), 'broadcast_admin_only'))
        return
    parts = message.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(i18n.t(await _lang(message.from_user.id), 'broadcast_format'))
        return
    sent = 0
    for row in await common.ledger.all_users():
        try:
            await message.bot.send_message(row['tg_id'], parts[1], parse_mode=None)
            sent += 1
        except Exception as e:
            log.info("broadcast never reached %s: %s", row['tg_id'], e)
    await message.answer(i18n.t(await _lang(message.from_user.id), 'broadcast_sent', n=sent))
