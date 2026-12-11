/* Workspace for / — drives the bot's full feature set from the browser.
 *
 * Auth is the same signed session cookie the Telegram Mini App gets, so every
 * /api/mini/* endpoint below enforces the same checks, throttles and limits as
 * the chat handlers. Limits are read from /api/info instead of being hardcoded,
 * so the numbers shown here are the numbers the server rejects against.
 */
(function () {
  'use strict';

  var MICRO = 1000000;
  var $ = function (id) { return document.getElementById(id); };
  var info = { limits: {}, fees: {}, x402: {}, smart_wallet_enabled: false, onchain_markets_enabled: false };
  var me = null;
  var state = null;
  var staged = null;      // staged withdrawal, awaiting confirm
  var stagedTimer = null;
  var pick = { trade: null, bet: null, oc: null };
  var createKind = 'market';

  /* ---------- helpers ---------- */

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  // Money is painted with two decimals, counts with none. A formatter that
  // takes its precision as an argument is a formatter a page can misuse:
  // the number it prints is decided by whichever call site forgot the dp.
  function fmtMoney(x) {
    var n = Number(x);
    if (!isFinite(n)) n = 0;
    return n.toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtCount(x) {
    var n = Number(x);
    if (!isFinite(n)) n = 0;
    return n.toLocaleString('ru-RU', { minimumFractionDigits: 0, maximumFractionDigits: 0 });
  }

  // Amounts already carry 6 decimals from the server; trailing zeros dropped.
  function exact(x) {
    return String(x).replace(/(\.\d*?)0+$/, '$1').replace(/\.$/, '');
  }

  // Rates and odds state their own precision, in the page's own separator:
  // min equals max, so a column of odds never mixes "25%" with "24,9%" and the
  // tabular figures under it line up.
  function pctLabel(x) {
    var n = Number(x);
    if (!isFinite(n)) n = 0;
    return n.toLocaleString('ru-RU', { minimumFractionDigits: 1, maximumFractionDigits: 1 }) + '%';
  }

  // tx_log stores created_at as epoch seconds, so it has to be read as a number:
  // slicing it like a timestamp string prints the digits, and new Date(seconds)
  // lands in 1970.
  function fmtDate(sec) {
    var n = Number(sec);
    if (!isFinite(n) || n <= 0) return '';
    return new Date(n * 1000).toLocaleString('ru-RU', {
      day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
    });
  }

  function showError(id, text) {
    var el = $(id);
    if (!el) return;
    el.textContent = text;
    el.className = 'msg err';
  }

  function showOk(id, text) {
    var el = $(id);
    if (!el) return;
    el.textContent = text;
    el.className = 'msg ok';
  }

  function clearMsg(id) {
    var el = $(id);
    if (!el) return;
    el.textContent = '';
    el.className = 'msg';
  }

  function reason(err) {
    return err && (err.error || err.detail) || 'запрос не выполнен';
  }

  // Returns parsed JSON; throws Error(detail) on a non-2xx response. A 401
  // means the session cookie died (SECRET_KEY rotation), so fall back to connect.
  async function api(path, opts) {
    var r = await fetch(path, opts);
    var body = null;
    try { body = await r.json(); } catch (e) {
      if (r.ok) {
        var incomplete = new Error('Ответ операции не получен полностью. Повторите исходный запрос.');
        incomplete.code = 'INCOMPLETE_API_RESPONSE';
        throw incomplete;
      }
    }
    if (r.status === 401) {
      signedOut();
      var expired = new Error('сессия истекла — войдите заново');
      expired.httpStatus = r.status;
      throw expired;
    }
    if (!r.ok) {
      var error = new Error(reason(body));
      error.httpStatus = r.status;
      throw error;
    }
    return body || {};
  }

  /* The money endpoints reserve an Idempotency-Key and answer 400 without one.
     One key per action, bound to the payload that first used it: an unknown
     outcome must replay the original operation, never new parameters under its
     old key. The key is dropped when the server refused the request outright
     and kept while the outcome is uncertain, so a retry replays instead of
     spending twice. Same rule the Mini App follows, same reason. */
  var _idemKeys = {};
  function idemKey(action, path, payload) {
    var serialized = JSON.stringify([path, payload]);
    var pending = _idemKeys[action];
    if (pending && pending.payload !== serialized) {
      var error = new Error('Предыдущая операция не подтверждена. Повторите её исходные параметры; новые не отправлены.');
      error.code = 'IDEMPOTENCY_PAYLOAD_CHANGED';
      throw error;
    }
    if (!pending) pending = _idemKeys[action] = {
      key: crypto.randomUUID(), payload: serialized, uncertain: false, promise: null,
    };
    return pending.key;
  }
  function resetIdem(action) { delete _idemKeys[action]; }

  function post(path, payload, action) {
    var headers = { 'Content-Type': 'application/json' };
    if (action) headers['Idempotency-Key'] = idemKey(action, path, payload);
    var pending = action ? _idemKeys[action] : null;
    if (pending && pending.promise) return pending.promise;
    var request = api(path, {
      method: 'POST',
      headers: headers,
      body: JSON.stringify(payload),
    }).catch(function (error) {
      if (pending && _idemKeys[action] === pending) {
        var refused = error.httpStatus >= 400 && error.httpStatus < 500 && error.httpStatus !== 409;
        if (refused && !pending.uncertain) resetIdem(action);
        else pending.uncertain = true;
      }
      throw error;
    }).finally(function () {
      if (pending) pending.promise = null;
    });
    if (pending) pending.promise = request;
    return request;
  }

  function usd(x) { return fmtMoney(x) + ' USDC'; }

  function num(id) {
    var v = parseFloat($(id).value);
    return isFinite(v) ? v : 0;
  }

  function micro(x) { return Math.floor(x * MICRO); }

  /* ---------- session ---------- */

  function signedOut() {
    me = null;
    state = null;
    $('workspace').hidden = true;
    $('connect').hidden = false;
    $('authArea').innerHTML = '<a class="btn btn-ghost btn-sm" href="#workspace-section">Войти</a>';
  }

  function renderAuthArea() {
    var name = (state && state.username) ? '@' + state.username : '#' + me.tg_id;
    $('authArea').innerHTML =
      '<a class="btn btn-ghost btn-sm" href="#workspace-section">' + esc(name) + '</a>';
  }

  // Inside the Telegram WebView initData is available but no cookie is set yet;
  // exchange it for the session cookie the rest of this file uses.  Returns true
  // only when the exchange ran, so boot() does not fire a second doomed
  // /api/me for an anonymous browser visitor.
  async function telegramAutoAuth() {
    var tg = window.Telegram && window.Telegram.WebApp;
    if (!tg || !tg.initData || !tg.initDataUnsafe || !tg.initDataUnsafe.user) return false;
    if (!/=/g.test(tg.initData)) return false;
    await post('/api/mini/auth', { initData: tg.initData });
    return true;
  }

  async function probeMe() {
    try { me = await api('/api/me'); return true; } catch (e) { return false; }
  }

  /* A widget login that failed is a trip through the browser, not a fetch, so
     /api/auth/telegram sends the visitor back here with one of these codes: a
     JSON error there replaced the whole site with a document nobody reads. The
     words belong to this page — there is no session to take a language from
     yet — and which check failed stays in the server's log. */
  var LOGIN_FAILURES = {
    state: 'Ссылка входа устарела — войди через Telegram заново.',
    failed: 'Telegram не подтвердил вход — попробуй ещё раз.',
    replay: 'Этот вход уже использован — войди через Telegram заново.',
    slow: 'Слишком много попыток входа — подожди немного и попробуй снова.',
  };

  function reportLoginFailure() {
    var q = new URLSearchParams(window.location.search || '');
    var code = q.get('auth');
    if (!code) return;
    var line = LOGIN_FAILURES[code];
    if (line) showError('connectMsg', line);
    // Spent once it is on screen: left in the URL it says the same thing on
    // every reload and makes a shared link look like a broken page.
    q.delete('auth');
    var rest = q.toString();
    if (window.history && history.replaceState) {
      history.replaceState(null, '', location.pathname + (rest ? '?' + rest : '') + location.hash);
    }
  }

  /* `--accent` resolves to a hex, and a hex ignores the alpha a canvas needs. */
  function rgbTriplet(value) {
    var s = (value || '').trim();
    var short = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(s);
    if (short) {
      return [1, 2, 3].map(function (i) { return parseInt(short[i] + short[i], 16); }).join(', ');
    }
    var full = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(s);
    if (full) {
      return [1, 2, 3].map(function (i) { return parseInt(full[i], 16); }).join(', ');
    }
    var rgb = /^rgba?\(([^)]+)\)$/i.exec(s);
    if (rgb) {
      return rgb[1].split(',').slice(0, 3).map(function (v) { return v.trim(); }).join(', ');
    }
    return '';
  }

  /* ---------- Hero canvas: geometric grid with accent pulses ---------- */
  function initHeroCanvas() {
    var canvas = document.getElementById('heroCanvas');
    if (!canvas) return;
    var ctx = canvas.getContext('2d');
    if (!ctx) return;
    
    function resize() {
      canvas.width = canvas.offsetWidth;
      canvas.height = canvas.offsetHeight;
      draw();
    }
    
    function draw() {
      var w = canvas.width, h = canvas.height;
      ctx.clearRect(0, 0, w, h);
      
      var style = getComputedStyle(document.documentElement);
      var borderColor = style.getPropertyValue('--border').trim() || 'rgb(228, 228, 231)';
      var accentRgb = rgbTriplet(style.getPropertyValue('--accent').trim()) || '0, 0, 255';
      
      ctx.strokeStyle = borderColor;
      ctx.lineWidth = 1;
      
      var gridSize = 48;
      for (var x = 0; x <= w; x += gridSize) {
        ctx.beginPath();
        ctx.moveTo(x + 0.5, 0);
        ctx.lineTo(x + 0.5, h);
        ctx.stroke();
      }
      for (var y = 0; y <= h; y += gridSize) {
        ctx.beginPath();
        ctx.moveTo(0, y + 0.5);
        ctx.lineTo(w, y + 0.5);
        ctx.stroke();
      }
      
      ctx.strokeStyle = 'rgb(' + accentRgb + ')';
      ctx.lineWidth = 1;
      var marks = [[0.25, 0.3], [0.75, 0.22], [0.68, 0.78]];
      marks.forEach(function (point) {
        var mx = Math.round(w * point[0]) + 0.5;
        var my = Math.round(h * point[1]) + 0.5;
        ctx.beginPath();
        ctx.moveTo(mx - 5, my); ctx.lineTo(mx + 5, my);
        ctx.moveTo(mx, my - 5); ctx.lineTo(mx, my + 5);
        ctx.stroke();
      });
    }

    window.addEventListener('resize', resize);
    resize();
  }

  async function boot() {
    wireConnect();
    void wireWalletConnect();
    initHeroCanvas();
    wireXIdentity();
    reportLoginFailure();
    // The session cookie is HttpOnly, so the server renders whether there is
    // one: probing /api/me without it only answers 401, which every anonymous
    // visitor used to see as a console error. Inside Telegram the handshake
    // takes the seat instead.
    var ok = document.documentElement.dataset.signedIn === '1' && await probeMe();
    if (!ok) ok = (await telegramAutoAuth()) && await probeMe();
    if (!ok) {
      signedOut();
      return;
    }
    await afterSignIn();
  }

  var workspaceWired = false;
  async function afterSignIn() {
    if (!workspaceWired) {
      wireWorkspace();
      wireCreateOptions();
      workspaceWired = true;
    }
    $('connect').hidden = true;
    $('workspace').hidden = false;
    renderAuthArea();
    await Promise.all([loadInfo(), loadState(), refreshXIdentity()]);
    renderPositions();
  }

  async function loadInfo() {
    try {
      var i = await api('/api/info');
      info.limits = i.limits || {};
      info.fees = i.fees || {};
      info.x402 = i.x402 || {};
      info.smart_wallet_enabled = !!i.smart_wallet_enabled;
      info.onchain_markets_enabled = !!i.onchain_markets_enabled;
      renderLimits();
    } catch (e) { /* hints stay blank rather than showing invented numbers */ }
  }

  /* The bound the ledger refuses with is the bound the field blocks. The
   * markup remembered some of them — `min="0"` on a withdrawal the route
   * rejects under `MIN_WITHDRAW_USDC` — so a panel offered a sum the server
   * then refused, and the number in the HTML was written by a different hand
   * than the one that enforces it. */
  function bindBound(id, source, pairs) {
    var el = $(id);
    if (!el || !source) return;
    pairs.forEach(function (pair) {
      var v = source[pair[1]];
      if (v != null) el[pair[0]] = v;
    });
  }

  function renderLimits() {
    var L = info.limits;
    if (L.max_tip_usdc) {
      $('tipLimit').textContent = 'Максимум за один перевод — ' + usd(L.max_tip_usdc) + '.';
    }
    if (L.max_trade_usdc) {
      $('tradeLimit').textContent = L.min_trade_usdc
        ? 'От ' + fmtMoney(L.min_trade_usdc) + ' до ' + usd(L.max_trade_usdc) + ' за одну сделку.'
        : 'Максимум за одну сделку — ' + usd(L.max_trade_usdc) + '.';
    }
    bindBound('tipAmount', L, [['max', 'max_tip_usdc']]);
    bindBound('tradeAmount', L, [['min', 'min_trade_usdc'], ['max', 'max_trade_usdc']]);
    bindBound('betAmount', L, [['max', 'max_bet_usdc']]);
    bindBound('wdAmount', L, [['min', 'min_withdraw_usdc']]);
    bindBound('newSubsidy', L, [['min', 'min_subsidy_usdc'], ['max', 'max_subsidy_usdc']]);
    bindBound('newHours', L, [['max', 'max_deadline_hours']]);
    bindBound('x402Amount', info.x402, [['min', 'min_usdc'], ['max', 'max_usdc']]);
    if (L.max_bet_usdc) {
      $('betLimit').textContent = 'Максимум на одну ставку — ' + usd(L.max_bet_usdc) + '.';
    }
    var wd = [];
    if (L.min_withdraw_usdc) wd.push('не меньше ' + usd(L.min_withdraw_usdc));
    if (info.fees.withdraw_pct != null) wd.push('комиссия ' + pctLabel(info.fees.withdraw_pct) + ' сверх суммы');
    if (L.max_withdraws_per_day) wd.push(L.max_withdraws_per_day + ' в сутки');
    if (wd.length) $('wdLimits').textContent = 'Вывод: ' + wd.join(', ') + '.';
    if (L.min_subsidy_usdc && L.max_subsidy_usdc) {
      $('subsidyLimits').textContent = 'От ' + usd(L.min_subsidy_usdc) + ' до ' + usd(L.max_subsidy_usdc) +
        ' — эта сумма идёт в ликвидность LMSR и не списывается с баланса сверх неё.';
    }
    if (L.max_deadline_hours && L.default_deadline_hours) {
      $('hoursLimits').textContent = 'До ' + L.max_deadline_hours + ' ч. Пусто — '
        + L.default_deadline_hours + ' ч по умолчанию.';
    }
    amountChips('tipChips', 'tipAmount', [1, 5, 10, 25, 50].filter(function (v) {
      return !L.max_tip_usdc || v <= L.max_tip_usdc;
    }));
    amountChips('wdChips', 'wdAmount', [10, 50, 100, 250], true);
  }

  function amountChips(boxId, targetId, values, plusMax) {
    var box = $(boxId);
    if (!box) return;
    box.innerHTML = '';
    values.forEach(function (v) {
      var b = document.createElement('button');
      b.className = 'amount-chip';
      b.type = 'button';
      b.textContent = fmtCount(v);
      b.dataset.act = 'chip';
      b.dataset.target = targetId;
      b.dataset.value = v;
      box.appendChild(b);
    });
    if (plusMax) {
      var m = document.createElement('button');
      m.className = 'amount-chip';
      m.type = 'button';
      m.textContent = 'всё';
      m.dataset.act = 'withdrawMax';
      box.appendChild(m);
    }
  }

  /* ---------- state ---------- */

  async function loadState() {
    try {
      state = await api('/api/mini/state');
    } catch (e) {
      showError('balanceMsg', 'Не удалось загрузить состояние: ' + e.message);
      return;
    }
    $('wsName').textContent = state.username ? '@' + state.username : 'Пользователь';
    $('wsId').textContent = 'id ' + state.tg_id;
    $('wsBalance').textContent = fmtMoney(state.balance_usdc);
    $('balAvailable').textContent = usd(state.balance_usdc);
    $('depositAddress').textContent = state.deposit_address;
    $('depositQr').src = '/qr?size=220&data=' + encodeURIComponent(state.deposit_address);
    $('linkedAddress').textContent = state.linked_address || 'не привязан';
    renderMarkets();
    renderBets();
    renderOnchain();
    renderHistory();
    markLang();
    renderAuthArea();
    if (info.smart_wallet_enabled) loadSmartWallet();
  }

  function markLang() {
    document.querySelectorAll('[data-act="setLang"]').forEach(function (b) {
      b.classList.toggle('active', b.dataset.lang === state.lang);
    });
  }

  function renderMarkets() {
    fillSelect('tradeMarket', state.markets, 'Рынков с открытым торгом пока нет');
    pick.trade = null;
    renderTradeOptions();
  }

  function renderBets() {
    fillSelect('betPick', state.bets, 'Открытых ставок-пулов пока нет');
    pick.bet = null;
    renderBetOptions();
  }

  function fillSelect(id, rows, emptyLabel) {
    var sel = $(id);
    sel.innerHTML = '';
    if (!rows.length) {
      var o = document.createElement('option');
      o.textContent = emptyLabel;
      o.value = '';
      sel.appendChild(o);
      sel.disabled = true;
      return;
    }
    sel.disabled = false;
    rows.forEach(function (r) {
      var opt = document.createElement('option');
      opt.value = r.id;
      opt.textContent = '#' + r.id + ' · ' + r.question;
      sel.appendChild(opt);
    });
  }

  function optionList(boxId, options, key) {
    var box = $(boxId);
    box.innerHTML = '';
    options.forEach(function (o) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'opt-btn';
      b.dataset.act = 'pick';
      b.dataset.pick = key;
      b.dataset.option = o.index;
      b.dataset.target = boxId;
      var pricePct = o.price_pct != null ? o.price_pct
        : (o.chance_pct != null ? o.chance_pct : null);
      b.innerHTML = '<span class="opt-label">' + esc(o.label) + '</span>' +
        (pricePct != null ? '<span class="opt-price">' + pctLabel(pricePct) + '</span>' : '');
      box.appendChild(b);
    });
  }

  function tradeMarket() {
    var id = parseInt($('tradeMarket').value, 10);
    return (state.markets || []).filter(function (m) { return m.id === id; })[0] || null;
  }

  function renderTradeOptions() {
    var m = tradeMarket();
    pick.trade = null;
    if (!m) { $('tradeOptions').innerHTML = '<div class="empty">нет выбранного рынка</div>'; return; }
    optionList('tradeOptions', m.options, 'trade');
  }

  function betPick() {
    var id = parseInt($('betPick').value, 10);
    return (state.bets || []).filter(function (b) { return b.id === id; })[0] || null;
  }

  function renderBetOptions() {
    var b = betPick();
    pick.bet = null;
    if (!b) { $('betOptions').innerHTML = '<div class="empty">нет выбранной ставки</div>'; return; }
    optionList('betOptions', b.options, 'bet');
    $('betOptions').innerHTML += '';
    var pot = document.createElement('div');
    pot.className = 'hint';
    pot.textContent = 'Пул сейчас: ' + usd(b.pot_usdc);
    $('betOptions').appendChild(pot);
  }

  function ocMarkets() {
    return state.onchain_markets || [];
  }

  function ocMarket() {
    var id = parseInt($('ocMarket').value, 10);
    return ocMarkets().filter(function (m) { return m.id === id; })[0] || null;
  }

  function renderOnchain() {
    var rows = ocMarkets();
    fillSelect('ocMarket', rows, 'Ончейн-рынков пока нет');
    pick.oc = null;
    var box = $('ocOptions');
    var m = ocMarket();
    if (!m) { box.innerHTML = '<div class="empty">нет выбранного рынка</div>'; return; }
    optionList('ocOptions', m.options, 'oc');
    $('ocMsg').textContent = '';
  }

  // Labels, sign and the counterparty reference come from /api/mini/state, which
  // builds them from tx_log via bot/tx_view: amounts there are always positive,
  // so a renderer that guesses the sign from the number shows a withdrawal as
  // income.
  function renderHistory() {
    var box = $('historyList');
    var rows = state.history || [];
    if (!rows.length) {
      box.innerHTML = '<div class="empty">Операций пока нет — пополни баланс через кошелёк ниже</div>';
      return;
    }
    box.innerHTML = rows.map(function (r) {
      var sub = [r.ref || '', r.note || ''].filter(Boolean).join(' — ');
      return '<div class="row"><span class="row-k">' + esc(r.label || r.kind) +
        (sub ? ' <span class="hint">' + esc(sub) + '</span>' : '') +
        '<br><span class="hint">' + esc(fmtDate(r.created_at)) + '</span></span>' +
        '<b class="row-v ' + (r.incoming ? 'pos' : 'neg') + '">' + (r.incoming ? '+' : '−') + fmtMoney(r.amount_usdc) + '</b></div>';
    }).join('');
  }

  // Positions ride on /api/me, so the fetch and the render are split: boot
  // already has a fresh `me` and only needs to paint, while a bet must pull
  // the new position from the server first.
  async function loadPositions() {
    try {
      me = await api('/api/me');
    } catch (e) { return; }
    renderPositions();
  }

  function renderPositions() {
    var box = $('positionsList');
    var rows = (me && me.positions) || [];
    if (!rows.length) {
      box.innerHTML = '<div class="empty">Позиций по рынкам пока нет</div>';
      return;
    }
    box.innerHTML = rows.map(function (p) {
      var win = p.value_usdc - p.cost_usdc;
      return '<div class="row"><span class="row-k">#' + esc(p.market_id) + ' '
        + esc(p.question) + ' <span class="hint">→ ' + esc(p.option) + '</span></span>' +
        '<b class="row-v">' + fmtMoney(p.value_usdc) +
        ' <span class="hint ' + (win >= 0 ? 'pos' : 'neg') + '">' +
        (win >= 0 ? '+' : '') + fmtMoney(win) + '</span></b></div>';
    }).join('');
  }

  async function loadSmartWallet() {
    var box = $('smartWalletBox');
    try {
      var w = await api('/api/mini/smartwallet');
      if (!w.enabled) { box.hidden = true; return; }
      box.hidden = false;
      $('swStatus').textContent = w.deployed ? 'развёрнут' : 'ещё не развёрнут';
      $('swAddress').textContent = w.address;
      $('swBalance').textContent = usd(w.balance_usdc);
      $('swHint').textContent = w.paymaster_sponsored
        ? 'Газ оплачивает paymaster — комиссия за транзакцию с вас не берётся.'
        : 'Газ оплачивает ваш кошелёк.';
    } catch (e) {
      box.hidden = true;   // unreachable origin or no data — nothing to show
    }
  }

  /* ---------- actions ---------- */

  async function sendTip() {
    var to = $('tipTo').value.trim();
    var amount = num('tipAmount');
    if (!to) return showError('tipMsg', 'Укажите получателя.');
    if (amount <= 0) return showError('tipMsg', 'Сумма должна быть больше нуля.');
    clearMsg('tipMsg');
    try {
      var r = await post('/api/mini/tip', { to: to.replace(/^@/, ''), amount: amount }, 'tip');
      resetIdem('tip');
      showOk('tipMsg', 'Отправлено ' + usd(amount) + ' → ' + to + '. Остаток: ' + usd(r.new_balance));
      $('tipAmount').value = '';
      await refreshBalance(r.new_balance);
    } catch (e) { showError('tipMsg', e.message); }
  }

  async function stageWithdraw() {
    var address = $('wdAddress').value.trim();
    var amount = num('wdAmount');
    if (!address) return showError('wdMsg', 'Укажите адрес получателя.');
    if (amount <= 0) return showError('wdMsg', 'Сумма должна быть больше нуля.');
    clearMsg('wdMsg');
    try {
      staged = await post('/api/mini/withdraw', { address: address, amount: amount });
      $('wdRvAmount').textContent = exact(staged.amount) + ' USDC';
      $('wdRvFee').textContent = exact(staged.fee) + ' USDC';
      $('wdRvTotal').textContent = exact(staged.total) + ' USDC';
      $('wdRvAfter').textContent = exact(staged.balance_after) + ' USDC';
      $('wdRvAddr').textContent = staged.address;
      $('wdReview').hidden = false;
      countdownTtl(staged.expires_in);
      showOk('wdMsg', 'Предложение зафиксировано. Проверьте сумму и подтвердите.');
    } catch (e) { showError('wdMsg', e.message); }
  }

  function countdownTtl(seconds) {
    var left = seconds | 0;
    clearInterval(stagedTimer);
    var paint = function () {
      $('wdRvTtl').textContent = left > 0
        ? Math.floor(left / 60) + ':' + String(left % 60).padStart(2, '0')
        : 'истекло';
    };
    paint();
    stagedTimer = setInterval(function () {
      left -= 1;
      paint();
      if (left <= 0) {
        clearInterval(stagedTimer);
        dropStaged('Время подтверждения вышло — оформите вывод заново.');
      }
    }, 1000);
  }

  function dropStaged(msg) {
    clearInterval(stagedTimer);
    staged = null;
    $('wdReview').hidden = true;
    if (msg) showError('wdMsg', msg);
  }

  async function confirmWithdraw(go) {
    if (!staged) return;
    var token = staged.token;
    clearMsg('wdMsg');
    try {
      var r = await post('/api/mini/withdraw/confirm', { token: token, confirm: go });
      dropStaged(null);
      if (r.cancelled) {
        showOk('wdMsg', 'Вывод отменён, средства не списаны.');
      } else {
        showOk('wdMsg', 'Вывод #' + r.withdraw_id + ' поставлен в очередь на '
          + exact(r.amount) + ' USDC (комиссия ' + exact(r.fee) + '). Остаток: ' + usd(r.new_balance));
      }
      await refreshBalance(r.new_balance);
      await loadState();
    } catch (e) {
      dropStaged(null);
      showError('wdMsg', e.message);
    }
  }

  // Fee is ceil(amount * pct), charged on top, so "всё" steps down until the
  // total fits the balance exactly — the same inequality the server checks.
  function withdrawMax() {
    var bal = micro(state ? state.balance_usdc : 0);
    var pct = (info.fees.withdraw_pct || 0) / 100;
    var a = Math.floor(bal / (1 + pct));
    while (a > 0 && a + Math.max(1, Math.ceil(a * pct)) > bal) a -= 1;
    $('wdAmount').value = (a / MICRO).toFixed(6).replace(/0+$/, '').replace(/\.$/, '');
  }

  async function buyShares() {
    var m = tradeMarket();
    var amount = num('tradeAmount');
    if (!m) return showError('tradeMsg', 'Выберите рынок.');
    if (pick.trade == null) return showError('tradeMsg', 'Выберите исход.');
    if (amount <= 0) return showError('tradeMsg', 'Сумма должна быть больше нуля.');
    clearMsg('tradeMsg');
    try {
      var r = await post('/api/mini/trade', {
        market_id: m.id, option: pick.trade, amount: amount,
      }, 'trade');
      resetIdem('trade');
      showOk('tradeMsg', 'Куплено долей по рынку #' + m.id + '. Новый баланс: ' + usd(r.new_balance));
      $('tradeAmount').value = '';
      await refreshBalance(r.new_balance);
      await Promise.all([loadState(), loadPositions()]);
    } catch (e) { showError('tradeMsg', e.message); }
  }

  async function placeBet() {
    var b = betPick();
    var amount = num('betAmount');
    if (!b) return showError('betMsg', 'Выберите ставку.');
    if (pick.bet == null) return showError('betMsg', 'Выберите вариант.');
    if (amount <= 0) return showError('betMsg', 'Сумма должна быть больше нуля.');
    clearMsg('betMsg');
    try {
      var r = await post('/api/mini/betplace', { bet_id: b.id, option: pick.bet, amount: amount }, 'betplace');
      resetIdem('betplace');
      showOk('betMsg', 'Ставка принята в пул #' + b.id + '. Баланс: ' + usd(r.new_balance));
      $('betAmount').value = '';
      await refreshBalance(r.new_balance);
      await loadState();
    } catch (e) { showError('betMsg', e.message); }
  }

  async function createItem() {
    var question = $('newQuestion').value.trim();
    var options = optionValues().filter(Boolean);
    var hours = parseFloat($('newHours').value) || null;
    if (question.length < 5) return showError('createMsg', 'Вопрос короче 5 символов.');
    if (options.length < 2) return showError('createMsg', 'Нужно минимум 2 варианта.');
    clearMsg('createMsg');
    try {
      var payload = { kind: createKind, question: question, options: options, hours: hours };
      if (createKind === 'market') payload.subsidy_usdc = num('newSubsidy');
      // The server names the action it guards, and the key is kept per action:
      // creating a market and creating a bet are two different attempts.
      var action = createKind === 'market' ? 'create_market' : 'create_bet';
      var r = await post('/api/mini/create', payload, action);
      resetIdem(action);
      showOk('createMsg', 'Создано: #' + r.id + '. Обновляю списки.');
      $('newQuestion').value = '';
      await loadState();
      window.dispatchEvent(new CustomEvent('tippy:created'));
    } catch (e) { showError('createMsg', e.message); }
  }

  async function smartBuy() {
    var m = ocMarket();
    var shares = parseInt($('ocShares').value, 10);
    var maxCost = num('ocMaxCost');
    if (!m) return showError('ocMsg', 'Выберите ончейн-рынок.');
    if (pick.oc == null) return showError('ocMsg', 'Выберите исход.');
    if (!(shares > 0)) return showError('ocMsg', 'Долей должно быть больше нуля.');
    if (!(maxCost > 0)) return showError('ocMsg', 'Укажите максимальную цену.');
    clearMsg('ocMsg');
    try {
      var r = await post('/api/mini/smartbuy', {
        market_id: m.id, outcome: pick.oc, shares: shares, max_cost_usdc: maxCost,
      }, 'smartbuy');
      resetIdem('smartbuy');
      showOk('ocMsg', 'Транзакция отправлена: ' + r.tx_hash.slice(0, 18) + '…');
    } catch (e) { showError('ocMsg', e.message); }
  }

  async function setLang(lang) {
    clearMsg('balanceMsg');
    try {
      var r = await post('/api/mini/lang', { lang: lang });
      state.lang = r.lang;
      markLang();
      showOk('balanceMsg', 'Язык сообщений бота: ' + r.lang);
    } catch (e) { showError('balanceMsg', e.message); }
  }

  async function refreshBalance(v) {
    if (typeof v === 'number') {
      $('wsBalance').textContent = fmtMoney(v);
      $('balAvailable').textContent = usd(v);
      if (state) state.balance_usdc = v;
    }
  }

  async function copyText(targetId) {
    var text = $(targetId).textContent.trim();
    if (!text || text === 'загрузка…') return;
    try {
      await navigator.clipboard.writeText(text);
      showOk('balanceMsg', 'Скопировано в буфер обмена.');
    } catch (e) {
      showError('balanceMsg', 'Браузер не дал доступ к буферу — выделите адрес вручную.');
    }
  }

  /* ---------- create-form option rows ---------- */

  function optionValues() {
    return Array.prototype.map.call(
      document.querySelectorAll('#newOptions input'), function (i) { return i.value.trim(); });
  }

  function optionRow(value) {
    var div = document.createElement('div');
    div.className = 'opt-row';
    var input = document.createElement('input');
    input.className = 'input';
    input.maxLength = 64;
    input.placeholder = 'Вариант';
    input.value = value || '';
    div.appendChild(input);
    if (document.querySelectorAll('#newOptions .opt-row').length >= 2) {
      var rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'btn btn-ghost btn-sm';
      rm.setAttribute('aria-label', 'Удалить вариант');
      rm.innerHTML = '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>';
      rm.dataset.act = 'removeOption';
      div.appendChild(rm);
    }
    return div;
  }

  function refreshOptionRows() {
    var rows = document.querySelectorAll('#newOptions .opt-row');
    $('newOptions').querySelectorAll('[data-act="removeOption"]').forEach(function (b) {
      b.style.visibility = rows.length > 2 ? 'visible' : 'hidden';
    });
    var add = document.querySelector('[data-act="addOption"]');
    if (add) add.hidden = rows.length >= 4;
  }

  function wireCreateOptions() {
    $('newOptions').innerHTML = '';
    ['Да', 'Нет'].forEach(function (v) { $('newOptions').appendChild(optionRow(v)); });
    refreshOptionRows();
  }

  function addOptionRow() {
    if (document.querySelectorAll('#newOptions .opt-row').length >= 4) return;
    $('newOptions').appendChild(optionRow(''));
    refreshOptionRows();
  }

  function removeOptionRow(btn) {
    if (document.querySelectorAll('#newOptions .opt-row').length <= 2) return;
    var row = btn.closest('.opt-row');
    if (row) row.remove();
    refreshOptionRows();
  }

  /* ---------- connect ---------- */

  var xFlow = new URLSearchParams(location.search).get('x_link') || '';
  var xWalletRequired = xFlow === 'wallet_required';

  function wireXIdentity() {
    async function startX(mode, button, message) {
      button.disabled = true;
      try {
        var result = await post('/api/auth/x/start', { mode: mode });
        var url = new URL(result.authorization_url);
        if (url.origin !== 'https://x.com' || url.pathname !== '/i/oauth2/authorize') {
          throw new Error('Не удалось открыть авторизацию X.');
        }
        location.assign(url.href);
      } catch (error) {
        showError(message, error.message || 'Не удалось открыть авторизацию X.');
      } finally {
        button.disabled = false;
      }
    }
    $('xWalletStart').addEventListener('click', function () { startX('login', this, 'connectMsg'); });
    $('xLinkStart').addEventListener('click', function () { startX('link', this, 'xLinkMsg'); });
    if (xFlow && !xWalletRequired) clearXFlowUrl();
    if (xWalletRequired) {
      $('walletLoginButton').textContent = 'Подписать вход кошельком';
      showOk('connectMsg', 'X подтверждён. Теперь подпишите вход привязанным кошельком.');
    }
    if (xFlow === 'linked') showOk('xLinkMsg', 'Аккаунт X привязан.');
    if (['expired', 'cancelled', 'provider_error', 'wallet_changed', 'conflict'].includes(xFlow)) {
      var note = xFlow === 'conflict' ? 'Аккаунт X уже связан с другим профилем или кошелёк изменился.'
        : 'Не удалось подтвердить X. Начните заново.';
      showError('connectMsg', note);
      showError('xLinkMsg', note);
    }
    void refreshXIdentity();
  }

  function clearXFlowUrl() {
    var url = new URL(location.href);
    url.searchParams.delete('x_link');
    history.replaceState(history.state, '', url.href);
  }

  async function refreshXIdentity() {
    try {
      var result = await api('/api/auth/x/status');
      if (!result.enabled) return;
      $('xWalletStart').hidden = false;
      $('xLinkRow').hidden = false;
      if (result.linked || !me?.linked_address) $('xLinkStart').hidden = true;
      else $('xLinkStart').hidden = false;
      $('xLinkLabel').textContent = result.linked ? 'Аккаунт X привязан' : 'Аккаунт X';
    } catch (_) {
      // Optional feature: it must not block Telegram or standard wallet login.
    }
  }

  async function wireWalletConnect() {
    var settings;
    try {
      settings = await api('/api/walletconnect/config');
    } catch (_) {
      return;
    }
    if (!settings.project_id) return;
    var button = $('wcOpen');
    var qr = $('wcQr');
    var canvas = $('wcCanvas');
    var cancel = $('wcCancel');
    var attempt = null;
    button.hidden = false;
    cancel.addEventListener('click', function () {
      if (attempt) attempt.abort();
      qr.hidden = true;
      button.focus();
    });
    button.addEventListener('click', async function () {
      if (attempt || walletLoginPending) return;
      var controller = new AbortController();
      attempt = controller;
      button.disabled = true;
      var target;
      var deadline = setTimeout(function () { controller.abort(); }, 90000);
      try {
        showOk('connectMsg', 'Создаю QR-код подключения…');
        var adapter = await import('/walletconnect.bundle.js');
        var cancelled = new Promise(function (_, reject) {
          if (controller.signal.aborted) reject(new Error('Cancelled'));
          else controller.signal.addEventListener('abort', function () { reject(new Error('Cancelled')); }, { once: true });
        });
        target = await Promise.race([cancelled, adapter.connectWallet({
          projectId: settings.project_id, chainId: settings.chain_id,
          canvas: canvas, signal: controller.signal,
          onReady: function () { qr.hidden = false; cancel.focus(); },
        })]);
        clearTimeout(deadline);
        qr.hidden = true;
        await walletLogin(target);
      } catch (error) {
        if (controller.signal.aborted) clearMsg('connectMsg');
        else showError('connectMsg', 'Мобильный кошелёк не подключился. Проверьте сеть Base и попробуйте ещё раз.');
      } finally {
        clearTimeout(deadline);
        qr.hidden = true;
        canvas.getContext('2d')?.clearRect(0, 0, canvas.width, canvas.height);
        button.disabled = false;
        attempt = null;
        if (target) void target.close();
      }
    });
  }

  var announcedWallets = new Map();
  var walletLoginPending = false;
  var walletDiscoveryTimer = 0;

  function walletProvider(candidate) {
    return candidate && typeof candidate.request === 'function';
  }

  function walletChoices() {
    var choices = Array.from(announcedWallets.values());
    var injected = window.ethereum;
    var legacy = Array.isArray(injected?.providers) && injected.providers.length
      ? injected.providers.slice(0, 20)
      : [injected];
    legacy.forEach(function (provider) {
      if (!walletProvider(provider) || choices.some(function (entry) { return entry.provider === provider; })) return;
      var name = provider.isCoinbaseWallet ? 'Coinbase Wallet'
        : provider.isMetaMask ? 'MetaMask' : 'Кошелёк в браузере';
      choices.push({ name: name, provider: provider });
    });
    return choices;
  }

  function hideWalletPicker(restoreFocus) {
    $('walletPicker').hidden = true;
    $('walletLoginButton').setAttribute('aria-expanded', 'false');
    if (restoreFocus) $('walletLoginButton').focus();
  }

  function showWalletPicker(choices, focusFirst) {
    var picker = $('walletPicker');
    var list = $('walletChoices');
    var oldFocus = document.activeElement;
    var previous = Array.from(list.children).findIndex(function (button) { return button === oldFocus; });
    list.replaceChildren();
    choices.forEach(function (entry, index) {
      var choice = document.createElement('button');
      choice.type = 'button';
      choice.className = 'btn btn-ghost btn-full';
      var duplicate = choices.some(function (other, i) { return i !== index && other.name === entry.name; });
      // Provider labels are text only. Never parse or load the announced icon.
      choice.textContent = entry.name + (duplicate ? ' (' + (index + 1) + ')' : '');
      choice.addEventListener('click', function () { walletLogin(entry.provider); });
      list.appendChild(choice);
    });
    picker.hidden = false;
    $('walletLoginButton').setAttribute('aria-expanded', 'true');
    if (focusFirst || previous >= 0) list.children[Math.min(Math.max(previous, 0), choices.length - 1)]?.focus();
  }

  function wireConnect() {
    $('walletLoginButton').addEventListener('click', openWalletLogin);
    $('walletPickerCancel').addEventListener('click', function () { hideWalletPicker(true); });
    $('walletPicker').addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        hideWalletPicker(true);
      }
    });
    window.addEventListener('eip6963:announceProvider', function (event) {
      var entry = event.detail;
      var uuid = entry?.info?.uuid;
      var name = entry?.info?.name;
      if (typeof uuid !== 'string' || !uuid || uuid.length > 80 ||
          typeof name !== 'string' || !name.trim() || !walletProvider(entry.provider) ||
          announcedWallets.has(uuid) || announcedWallets.size >= 20) return;
      if (Array.from(announcedWallets.values()).some(function (wallet) { return wallet.provider === entry.provider; })) return;
      announcedWallets.set(uuid, { name: name.trim().slice(0, 80), provider: entry.provider });
      if (walletDiscoveryTimer) {
        window.clearTimeout(walletDiscoveryTimer);
        walletDiscoveryTimer = 0;
        clearMsg('connectMsg');
        showWalletPicker(walletChoices(), true);
      } else if (!$('walletPicker').hidden && !walletLoginPending) {
        showWalletPicker(walletChoices(), false);
      }
    });
    window.dispatchEvent(new Event('eip6963:requestProvider'));
  }

  function openWalletLogin() {
    if (walletLoginPending || walletDiscoveryTimer) return;
    clearMsg('connectMsg');
    window.dispatchEvent(new Event('eip6963:requestProvider'));
    var choices = walletChoices();
    if (announcedWallets.size || choices.length > 1) return showWalletPicker(choices, true);
    if (choices.length === 1) return walletLogin(choices[0].provider);
    walletDiscoveryTimer = window.setTimeout(function () {
      walletDiscoveryTimer = 0;
      showError('connectMsg', 'EVM-кошелёк не найден — откройте сайт в браузере с кошельком или войдите через Telegram.');
    }, 180);
  }

  async function walletLogin(provider) {
    if (walletLoginPending) return;
    walletLoginPending = true;
    var trigger = $('walletLoginButton');
    trigger.setAttribute('aria-busy', 'true');
    hideWalletPicker(false);
    clearMsg('connectMsg');
    showOk('connectMsg', 'Подтвердите вход в окне кошелька.');
    try {
      var accounts = await provider.request({ method: 'eth_requestAccounts' });
      var addr = accounts[0];
      if (!addr) throw new Error('кошелёк не вернул адрес');
      var nonceBytes = window.crypto.getRandomValues(new Uint8Array(16));
      var nonce = Array.prototype.map.call(nonceBytes, function (b) {
        return b.toString(16).padStart(2, '0');
      }).join('');
      var message = 'Tippy login\nAddress: ' + addr + '\nNonce: ' + nonce
        + '\nExpires: ' + Math.floor(Date.now() / 1000 + 600);
      var signature = await provider.request({
        method: 'personal_sign', params: [message, addr],
      });
      await post(xWalletRequired ? '/api/auth/x/wallet' : '/api/auth/wallet', { address: addr, message: message, signature: signature });
      if (!(await probeMe())) throw new Error('Сеанс не открылся. Попробуйте ещё раз или войдите через Telegram.');
      showOk('connectMsg', 'Кошелёк подтверждён, загружаю кабинет.');
      if (xWalletRequired) clearXFlowUrl();
      xWalletRequired = false;
      await afterSignIn();
    } catch (e) {
      showError('connectMsg', Number(e?.code) === 4001 ? 'Запрос отклонён в кошельке.' : (e?.message || 'Не удалось войти через кошелёк.'));
      trigger.focus();
    } finally {
      walletLoginPending = false;
      trigger.removeAttribute('aria-busy');
    }
  }

  async function logout() {
    try { await fetch('/logout', { method: 'POST' }); } catch (e) { /* cookie cleared server-side anyway */ }
    signedOut();
  }

  /* ---------- tabs & delegation (CSP blocks inline handlers) ---------- */

  function switchTab(name) {
    document.querySelectorAll('.tab').forEach(function (t) {
      t.classList.toggle('active', t.dataset.tab === name);
    });
    document.querySelectorAll('.panel').forEach(function (p) {
      p.hidden = p.id !== 'panel-' + name;
    });
  }

  function pickOption(btn) {
    var key = btn.dataset.pick;
    var box = $(btn.dataset.target);
    box.querySelectorAll('.opt-btn').forEach(function (b) { b.classList.remove('selected'); });
    btn.classList.add('selected');
    pick[key] = parseInt(btn.dataset.option, 10);
  }

  function wireWorkspace() {
    $('tradeMarket').addEventListener('change', renderTradeOptions);
    $('betPick').addEventListener('change', renderBetOptions);
    $('ocMarket').addEventListener('change', renderOnchain);

    document.addEventListener('click', function (e) {
      var el = e.target.closest('[data-act]');
      if (!el) return;
      var act = el.dataset.act;
      if (act === 'toggleTheme') return;      // handled by the theme script
      if (!me) return;
      if (act === 'tab') return switchTab(el.dataset.tab);
      if (act === 'pick') return pickOption(el);
      if (act === 'chip') {
        $(el.dataset.target).value = el.dataset.value;
        document.querySelectorAll('#' + el.parentNode.id + ' .amount-chip').forEach(function (c) {
          c.classList.remove('active');
        });
        el.classList.add('active');
        return;
      }
      if (act === 'withdrawMax') return withdrawMax();
      if (act === 'sendTip') return sendTip();
      if (act === 'stageWithdraw') return stageWithdraw();
      if (act === 'confirmWithdraw') return confirmWithdraw(true);
      if (act === 'cancelWithdraw') return confirmWithdraw(false);
      if (act === 'buyShares') return buyShares();
      if (act === 'placeBet') return placeBet();
      if (act === 'createMarket') return createItem();
      if (act === 'createKind') {
        createKind = el.dataset.kind;
        document.querySelectorAll('[data-act="createKind"]').forEach(function (b) {
          b.classList.toggle('active', b === el);
        });
        $('subsidyField').hidden = createKind !== 'market';
        return;
      }
      if (act === 'addOption') return addOptionRow();
      if (act === 'removeOption') return removeOptionRow(el);
      if (act === 'smartBuy') return smartBuy();
      if (act === 'setLang') return setLang(el.dataset.lang);
      if (act === 'copy') return copyText(el.dataset.target);
      if (act === 'refreshState') return loadState();
      if (act === 'logout') return logout();
    });

    var enter = function (fn) {
      return function (e) { if (e.key === 'Enter') { e.preventDefault(); fn(); } };
    };
    $('tipAmount').addEventListener('keydown', enter(sendTip));
    $('tipTo').addEventListener('keydown', enter(sendTip));
    $('wdAmount').addEventListener('keydown', enter(stageWithdraw));
    $('wdAddress').addEventListener('keydown', enter(stageWithdraw));
    $('tradeAmount').addEventListener('keydown', enter(buyShares));
    $('betAmount').addEventListener('keydown', enter(placeBet));
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  // Scroll-reveal: elements with `.reveal` or `.reveal-stagger` animate in when
  // they enter the viewport. Inspired by base.org's scroll-triggered entrances.
  // The observer is set up immediately so it works regardless of sign-in state.
  (function initScrollReveal() {
    if (!('IntersectionObserver' in window)) {
      // Fallback: show everything immediately if IntersectionObserver is not supported.
      document.querySelectorAll('.reveal, .reveal-stagger').forEach(function (el) {
        el.classList.add('is-visible');
      });
      return;
    }
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          observer.unobserve(entry.target);
        }
      });
    }, { threshold: 0.1, rootMargin: '0px 0px -40px 0px' });
    document.querySelectorAll('.reveal, .reveal-stagger').forEach(function (el) {
      observer.observe(el);
    });
  })();

  // Counter animation: elements with `.counter` and `data-target` animate from 0
  // to their target value when they scroll into view. Inspired by base.org's
  // animated statistics.
  (function initCounterAnimation() {
    function animateCounter(element) {
      var target = parseInt(element.getAttribute('data-target'), 10);
      if (isNaN(target)) return;
      var duration = 2000;
      var startTime = performance.now();
      
      function update(currentTime) {
        var elapsed = currentTime - startTime;
        var progress = Math.min(elapsed / duration, 1);
        var current = Math.floor(progress * target);
        element.textContent = current;
        if (progress < 1) {
          requestAnimationFrame(update);
        } else {
          element.textContent = target;
        }
      }
      requestAnimationFrame(update);
    }
    
    if (!('IntersectionObserver' in window)) {
      document.querySelectorAll('.counter').forEach(function (el) {
        animateCounter(el);
      });
      return;
    }
    
    var counterObserver = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          animateCounter(entry.target);
          counterObserver.unobserve(entry.target);
        }
      });
    }, { threshold: 0.1 });
    
    document.querySelectorAll('.counter').forEach(function (el) {
      counterObserver.observe(el);
    });
  })();
})();
