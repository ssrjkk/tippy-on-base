import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "web" / "static" / "app.html"


def helper_source() -> str:
    text = APP.read_text(encoding="utf-8")
    start = text.index("function errMsg(")
    end = text.index("// ─── Tip ───")
    return text[start:end]


def run_node(body: str) -> None:
    result = subprocess.run(
        ["node", "-"], input=body, text=True, encoding="utf-8",
        cwd=ROOT, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def script(test_body: str) -> str:
    helpers = json.dumps(helper_source())
    return f"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const crypto = require('node:crypto').webcrypto;
const ctx = {{ crypto, t: key => key, errMsg: data => data?.detail || 'error', Response }};
vm.createContext(ctx); vm.runInContext({helpers}, ctx);
(async () => {{ {test_body} }})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""


def test_miniapp_payment_helpers_preserve_key_and_payload():
    run_node(script("""
const calls = [];
ctx.fetch = async (path, options) => {
  calls.push(options.headers['Idempotency-Key']);
  if (calls.length === 1) throw new Error('reply lost');
  if (calls.length === 2) return Response.json({ detail: 'throttled' }, { status: 429 });
  return Response.json({ ok: true });
};
const payload = { to: 'alice', amount: 1 };
await assert.rejects(() => ctx.moneyPost('/api/mini/tip', payload, 'tip'));
await assert.rejects(() => ctx.moneyPost('/api/mini/tip', { to: 'bob', amount: 2 }, 'tip'),
  { code: 'IDEMPOTENCY_PAYLOAD_CHANGED' });
await assert.rejects(() => ctx.moneyPost('/api/mini/tip', payload, 'tip'));
await ctx.moneyPost('/api/mini/tip', payload, 'tip');
assert.equal(calls.length, 3);
assert.equal(calls[1], calls[0]);
assert.equal(calls[2], calls[0]);
"""))


def test_miniapp_payment_helpers_deduplicate_inflight_request():
    run_node(script("""
let finish, calls = 0;
ctx.fetch = () => { calls += 1; return new Promise(resolve => { finish = resolve; }); };
const payload = { to: 'alice', amount: 1 };
const first = ctx.moneyPost('/api/mini/tip', payload, 'tip');
const second = ctx.moneyPost('/api/mini/tip', payload, 'tip');
assert.equal(calls, 1);
assert.equal(first, second);
finish(Response.json({ ok: true }));
await Promise.all([first, second]);
"""))


def test_miniapp_money_routes_all_use_the_shared_helper():
    text = APP.read_text(encoding="utf-8")
    block = text[text.index("function errMsg("):text.index("// ─── Language ───")]
    routes = re.findall(r"moneyPost\('(/api/mini/[^']+)'", block)
    assert routes == ["/api/mini/tip", "/api/mini/create", "/api/mini/create"]
    assert "moneyPost(isMarket ? '/api/mini/trade' : '/api/mini/betplace', body, action)" in block
    assert "moneyHeaders(" not in block


def test_withdraw_sheets_keep_the_current_prompt_and_respect_the_balance():
    text = APP.read_text(encoding="utf-8")
    limits = text[text.index("function balanceKnown("):text.index("function rowFrame(")]
    stage = text[text.index("async function stageWithdraw("):text.index("function showWithdrawConfirm(")]
    run_node(limits + stage + """
const assert = require('node:assert/strict');
const FEES = { withdraw_pct: 1 }, STATE = { tg_id: 7 };
for (const micro of [0, 1, 2, 1009999, 1010000, 2019999, 2020000, 3465300]) {
  STATE.balance_usdc = micro / 1e6;
  const amount = maxSpendable();
  const total = n => n ? n + Math.max(1, Math.ceil(n / 100)) : 0;
  assert.ok(total(amount) <= micro && total(amount + 1) > micro, { micro, amount });
}
let _wdBusy = false, DEMO_MODE = false, shown = 0, visible = true, finish;
const fields = { wdAddr: { value: 'A' }, wdAmt: { value: '1' },
  modalOverlay: { classList: { contains: () => visible } } };
const document = { getElementById: id => fields[id] };
const fetch = () => new Promise(resolve => { finish = resolve; });
function showWithdrawConfirm() { shown++; }
(async () => {
  for (const change of ['close', 'edit', 'reopen', 'keep']) {
    visible = true;
    const pending = stageWithdraw();
    if (change === 'close') visible = false;
    if (change === 'edit') fields.wdAmt.value = '2';
    if (change === 'reopen') fields.wdAddr = { value: 'A' };
    finish(Response.json({ ok: true, staged: true }));
    await pending;
    assert.equal(shown, change === 'keep' ? 1 : 0, change);
    assert.equal(_wdBusy, false);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
""")

    confirm = text[text.index("async function confirmWithdraw("):text.index("// ─── Market / Bet Detail")]
    run_node(confirm + """
const assert = require('node:assert/strict');
let _wdBusy = false, DEMO_MODE = false, closed = 0, status, message;
const button = { dataset: { token: 'one' } };
const document = { querySelector: () => button };
const errMsg = d => d.detail, t = key => key;
function toast(text) { message = text; }
function closeModalForce() { closed++; }
let headers = { 'X-Withdrawal-Confirmation': 'closed' };
const fetch = async () => Response.json({ detail: 'address check failed' }, { status, headers });
(async () => {
  for (status of [400, 410, 503]) {
    closed = 0;
    await confirmWithdraw('one', true);
    assert.equal(closed, 1);
    assert.equal(message, 'address check failed');
    assert.equal(_wdBusy, false);
    await confirmWithdraw('old', true);
    assert.equal(closed, 1);
  }
  headers = {};
  for (status of [429, 503, 400]) {
    await confirmWithdraw('one', true);
    assert.equal(closed, 1, 'an upstream error did not consume the token');
  }
  status = 200;
  await confirmWithdraw('one', false);
  assert.equal(closed, 2);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


def test_dashboard_withdrawal_matches_the_current_quote():
    text = APP.with_name("site.js").read_text(encoding="utf-8")
    helpers = text[text.index("async function stageWithdraw("):text.index("async function buyShares(")]
    run_node(helpers + """
const assert = require("node:assert/strict");
const MICRO = 1e6, info = {fees: {withdraw_pct: 1}}, state = {balance_usdc: 1.009999};
const micro = n => Math.round(n * MICRO), me = {tg_id: 1};
const fields = {wdAddress: {value: 'A'}, wdAmount: {value: '1'}, wdReview: {hidden: true}};
const $ = id => fields[id] ??= {}, num = id => Number($(id).value);
const exact = String, clearMsg = () => {}, showOk = () => {}, showError = () => {};
let staged = null, stagedTimer, withdrawalBusy = false, finish, fail, requests = 0;
const post = () => new Promise((resolve, reject) => {
  requests++; finish = resolve; fail = reject;
});
(async () => {
  withdrawMax();
  assert.equal($('wdAmount').value, '0.999999');
  const quote = {ok: true, staged: true, token: 'x', address: 'A', expires_in: 10};
  let pending = stageWithdraw();
  $('wdAmount').value = '2';
  finish(quote);
  await pending;
  assert.equal(staged, null);
  pending = stageWithdraw();
  finish(quote);
  await pending;
  assert.equal(staged.token, 'x');
  pending = confirmWithdraw(true);
  await confirmWithdraw(true);
  assert.equal(requests, 3);
  fail(new Error('offline'));
  await pending;
  assert.equal(staged.token, 'x');
  pending = confirmWithdraw(true);
  fail(Object.assign(new Error('expired'), {confirmationClosed: true}));
  await pending;
  assert.equal(staged, null);
  assert.equal($('wdReview').hidden, true);
})().catch(error => { console.error(error); process.exitCode = 1; })
  .finally(() => clearInterval(stagedTimer));
""")


def test_deposit_sheet_only_offers_the_service_address_outside_demo():
    text = APP.read_text(encoding="utf-8")
    dashboard = APP.with_name("app.js").read_text(encoding="utf-8")
    data = dashboard[dashboard.index("const DEMO_DATA ="):dashboard.index("function demoPayload(")]
    state = text[text.index("const DEMO_STATE ="):text.index("let currentTab =")]
    run_node(data + state + """
const assert = require('node:assert/strict');
assert.deepEqual(DEMO_INFO.x402, DEMO_DATA.info.x402);
for (const [app, site] of [[DEMO_STATE.markets, DEMO_DATA.predictions], [DEMO_STATE.bets, DEMO_DATA.markets]]) {
  assert.equal(app.length, site.length);
  for (const [i, item] of app.entries()) {
    const card = site[i];
    for (const key of ['id', 'question', 'status', 'traders', 'pot_usdc']) assert.equal(item[key], card[key]);
    assert.ok(Math.abs(item.close_at - card.close_at) <= 1);
    assert.deepEqual(item.options.map(o => [o.label, o.price_pct ?? o.chance_pct]),
                     card.options.map(o => [o.label, o.price_pct ?? o.probability]));
  }
}
""")
    sheet = text[text.index("function openDepositSheet("):text.index("function copyAddr(")]
    run_node(sheet + """
const assert = require('node:assert/strict');
const t = x => x, esc = t, rowFrame = t, infoRow = t;
const contractRow = () => '', explorerLink = contractRow;
const STATE = {}, INFO = {}, LIMITS = {};
let html, DEMO_MODE = false;
function openModal(body) { html = body; }
function assertNoAddress() {
  openDepositSheet();
  assert.doesNotMatch(html, /qr[?]data=|copyAddr/);
}
assertNoAddress();
STATE.linked_address = '0x' + '1'.repeat(40);
assertNoAddress();
STATE.deposit_address = '0x' + '2'.repeat(40);
openDepositSheet();
assert.ok(html.includes('/qr?data=' + STATE.deposit_address));
assert.ok(html.includes('data-addr="' + STATE.deposit_address + '"'));
DEMO_MODE = true;
assertNoAddress();
""")
