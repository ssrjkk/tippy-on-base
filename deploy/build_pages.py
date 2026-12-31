"""Build the offline-data Cloudflare Pages demo using only public assets."""

import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent
STATIC = HERE.parent / "web" / "static"
ASSETS = [
    "chain.js",
    "fonts.css",
    "hero-pointer.js",
    "icon.png",
    "miniapp-hero.png",
    "og-card.png",
    "site.js",
    "splash.png",
    "style.css",
    "theme.js",
    "tippy-brand.png",
]


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Expected one template marker: {old!r}")
    return text.replace(old, new)


def page(name):
    text = (STATIC / name).read_text(encoding="utf-8")
    return once(text, 'data-signed-in="__SIGNED_IN__"', 'data-signed-in="0"')


def landing():
    html = page("index.html").replace("tippy-egi.pages.dev", "tippy-on-base.pages.dev")
    for old, new in (
        (
            'href="#workspace-section">Войти</a></span>',
            'lang="en" href="/review/" aria-label="Try a tip in English">EN demo ↗</a></span>',
        ),
        (
            '<a href="/app">Mini App</a>',
            '<a href="/app/">Mini App</a><a href="/review/" lang="en">Try a tip in English →</a>',
        ),
        (
            "<b>Public API</b><span>Проверяемые данные</span>",
            "<b>Демо</b><span>Без реальных денег</span>",
        ),
        ("Что работает на этом инстансе", "Компоненты проекта"),
        ("Топ чаевых", "Топ чаевых · пример"),
        ("Дневной объём USDC через бота", "Пример дневного объёма USDC"),
        ("Метрики сети", "Демонстрационные метрики"),
        ("Транзакций", "Демо-транзакций"),
        (
            "The onchain social economy and prediction terminal in Telegram.",
            "Explore sample balances and markets. No wallet required.",
        ),
    ):
        html = once(html, old, new)
    for start, replacement in (
        (
            "Статус читается",
            "Демо работает в браузере. Сервер, кошельки и контракты здесь не подключены.",
        ),
        ("Значения читаются", "Пример настроек. В демо операции с деньгами отключены."),
        ("Тот же список", "Примеры команд Telegram. Нажмите, чтобы скопировать команду."),
        ("Кнопка ниже отправляет", "В демо доступен только пример запроса."),
    ):
        (original,) = re.findall(start + r"[^<]*(?:<code>[^<]*</code>[^<]*)?(?=</p>)", html)
        html = once(html, original, replacement)
    (description,) = re.findall(r'<meta name="description" .*?/>', html)
    return once(
        html,
        description,
        '<meta name="description" content="Демо Tippy. Чаевые и рынки прогнозов в Telegram на Base. Все суммы смоделированы." />',
    )


def demo(text):
    (marker,) = re.findall(r"const DEMO_MODE = new URLSearchParams[^;]+;", text)
    return once(text, marker, "const DEMO_MODE = true;")


def app():
    html = demo(page("app.html"))
    (meta,) = re.findall(r'<meta name="fc:miniapp" .*', html)
    html = once(html, meta, "")
    # Leave translation placeholders intact for the Mini App's runtime formatter.
    html = once(
        html,
        '<h1 class="header-logo">',
        '<h1 style="margin:0"><a class="header-logo" href="/" aria-label="Tippy · На главную" style="text-decoration:none;color:inherit">',
    )
    html = once(
        html, "<small>ON BASE</small></span></h1>", "<small>ON BASE</small></span></a></h1>"
    )
    # Keep the wallet read-only. The simulator is in English, but its entry
    # points should follow the language the visitor selected in the Mini App.
    labels = {
        "en": "Simulate a tip and withdrawal →",
        "ru": "Демо чаевых и вывода · EN →",
        "zh": "模拟打赏和提现 · 英文版 →",
    }
    for lang, label in labels.items():
        marker = f"{lang}: {{ demo_mode:"
        html = once(html, marker, f'{lang}: {{ demo_review: "{label}", demo_mode:')
    review = 'href="/review/" hreflang="en" data-i18n="demo_review"'
    wallet_card = '<div class="card sw-card" id="smartWalletCard" hidden>'
    html = once(
        html,
        wallet_card,
        f'<a class="btn btn-primary btn-full gap-top" {review}>{labels["en"]}</a>\n      ' + wallet_card,
    )
    html = once(
        html,
        'href="https://t.me/TippyOnBaseBot" target="_blank" rel="noopener"',
        review,
    )
    html = once(html, "@TippyOnBaseBot", labels["en"])
    return once(html, "__PUBLIC_URL__", "https://tippy-on-base.pages.dev")


def dashboard():
    js = demo((STATIC / "app.js").read_text(encoding="utf-8"))
    js = once(js, '#authArea a, a[href="/app"]', 'a[href="/app/"]')
    js = once(
        js,
        '/^[01]$/.test(document.documentElement.dataset.signedIn) ? "/app?demo=1" : "/app.html?demo=1"',
        '"/app/"',
    )
    return once(js, 'link.textContent = "Демо Mini App"', 'link.textContent = "Открыть Mini App"')


def build(output):
    files = {
        "index.html": landing().encode(),
        "app/index.html": app().encode(),
        "review/index.html": (HERE / "review.html").read_bytes(),
        "app.js": dashboard().encode(),
        "_redirects": b"/app.html /app/ 302\n/demo / 302\n",
        "_headers": b"/*\n  X-Content-Type-Options: nosniff\n  Referrer-Policy: no-referrer\n  Cache-Control: no-cache\n",
    }
    fonts = set(
        re.findall(r"fonts/[a-z0-9-]+\.woff2", (STATIC / "fonts.css").read_text(encoding="utf-8"))
    )
    if not fonts:
        raise ValueError("Missing local fonts")
    for name in [*ASSETS, *fonts]:
        files[name] = (STATIC / name).read_bytes()
    with ZipFile(output, "w") as archive:
        for name, content in sorted(files.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            archive.writestr(entry, content, compress_type=ZIP_DEFLATED)
    with ZipFile(output) as archive:
        if archive.testzip() or set(archive.namelist()) != set(files):
            raise ValueError("Incomplete demo archive")


if __name__ == "__main__":
    build("Tippy-Pages.zip")
