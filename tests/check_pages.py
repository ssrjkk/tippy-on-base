"""Self-contained offline browser QA for Tippy Pages (run with Python + Playwright)."""

from __future__ import annotations

import hashlib
import io
import os
import sys
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy import build_pages  # noqa: E402

ORIGIN = "https://tippy-test.invalid"
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".png": "image/png",
}


def archive():
    out = io.BytesIO()
    build_pages.build(out)
    return out.getvalue()


def check(browser, width, height, files):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        is_mobile=width < 500,
        has_touch=width < 500,
        locale="en-US",
        service_workers="block",
        reduced_motion="reduce",
        offline=True,
    )
    errors = []
    requests = []

    def route(r):
        u = urlsplit(r.request.url)
        path = u.path.lstrip("/") + ("index.html" if u.path.endswith("/") else "")
        if u.hostname != "tippy-test.invalid" or r.request.method != "GET" or path not in files:
            errors.append(("unexpected request", r.request.method, r.request.url))
            r.abort()
            return
        requests.append(path)
        r.fulfill(status=200, content_type=TYPES[Path(path).suffix], body=files[path])

    context.route("**/*", route)
    page = context.new_page()
    page.set_default_timeout(4500)
    page.on("pageerror", lambda e: errors.append(("JS", str(e))))
    page.on("console", lambda m: errors.append(("console", m.text)) if m.type == "error" else None)
    loc = page.locator

    def layout(where):
        page.evaluate("() => document.fonts.ready")
        overflow = page.evaluate("() => document.documentElement.scrollWidth - innerWidth")
        assert overflow <= 0, (where, width, overflow)
        assert not errors, (where, errors)

    def inside(sel):
        box = loc(sel).bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 0.1, (width, sel, box)
        assert box["y"] >= 0 and box["y"] + box["height"] <= height + 0.1, (height, sel, box)
        assert box["height"] >= 44, (sel, box)
        return round(box["y"] + box["height"])

    def state(phase, *balances):
        values = page.eval_on_selector_all(
            "output", "els=>Object.fromEntries(els.map(e=>[e.id,e.textContent]))"
        )
        cents = {k: int(Decimal(v.removesuffix(" USDC")) * 100) for k, v in values.items()}
        assert loc("#status").text_content() == phase
        actual = tuple(cents[i] for i in ("sender", "balance", "held", "wallet", "fees"))
        assert (
            actual == balances and sum(actual) == 1000 and cents["balance"] == cents["receiver"]
        ), (phase, actual, balances)
        layout(phase)

    page.goto(ORIGIN + "/")
    loc("#statusX402Text").get_by_text("В демо счета x402 не выставляются.").wait_for(
        state="attached"
    )
    assert "Пример счёта" in loc("#x402Bounds").text_content()
    assert all(e not in loc("#x402Bounds").text_content() for e in ("404", "503"))
    assert loc("#x402Ask").is_disabled()
    assert "DEMO DATA" in loc("body").inner_text()
    layout("landing")
    loc('a[href="/review/"]:visible').first.click()
    page.wait_for_url(ORIGIN + "/review/")
    layout("landing-to-review")
    loc('header a[href="/app/"]').click()
    page.wait_for_url(ORIGIN + "/app/")
    loc("#appModeLabel").get_by_text("Demo · read only", exact=False).wait_for(state="attached")
    for action in ("openTipSheet", "openWithdrawSheet"):
        assert loc(f'[data-act="{action}"]').is_disabled()
    cta = 'a[data-i18n="demo_review"]:visible'
    layout("wallet")
    app_bottom = inside(cta)
    loc('[data-act="openDepositSheet"]').click()
    assert "Deposits are unavailable" in loc("#modalContent").inner_text()
    assert not loc("#depAddr").count()
    page.keyboard.press("Escape")
    for lang, label in (("ru", "Демо чаевых"), ("zh", "模拟打赏"), ("en", "Simulate a tip")):
        loc('.tab-item[data-tab="3"]').click()
        loc(f'button[data-lang="{lang}"]').click()
        assert label in loc(cta).inner_text()
        layout("more-" + lang)
        loc('.tab-item[data-tab="0"]').click()
        assert label in loc(cta).inner_text()
        layout("wallet-" + lang)
    loc(cta).click()
    page.wait_for_url(ORIGIN + "/review/")
    state("Preview", 1000, 0, 0, 0, 0)
    assert loc("#retry").is_disabled() and loc("#withdraw").is_disabled()
    tip_bottom = inside("#send")

    def payment(v):
        loc("#payoutAmounts").get_by_text(v, exact=True).click()

    loc("#tip").get_by_role("button", name="5", exact=True).click()
    assert loc("#cmd").inner_text() == "/tip 5"
    loc("#send").click()
    state("Preview", 500, 500, 0, 0, 0)
    loc("#retry").click()
    state("Preview", 500, 500, 0, 0, 0)
    assert "No second debit" in loc("#msg").inner_text()
    loc("#next").click()
    payment("8")
    assert loc("#withdraw").is_disabled()
    assert "3.08 USDC" in loc("#payoutMsg").inner_text()
    payment("4")
    loc("#withdraw").click()
    state("Pending", 500, 96, 404, 0, 0)
    assert loc("#withdraw").is_hidden() and loc("#payoutAmounts .amount:enabled").count() == 0
    inside("#confirm")
    inside("#fail")
    loc("#fail").click()
    state("Refunded", 500, 500, 0, 0, 0)
    loc("#again").click()
    assert loc('#payoutAmounts .amount[aria-pressed="true"]').inner_text() == "4"
    loc("#withdraw").click()
    state("Pending", 500, 96, 404, 0, 0)
    loc("#confirm").click()
    state("Confirmed", 500, 96, 0, 400, 4)
    loc("#retry").click()
    state("Confirmed", 500, 96, 0, 400, 4)
    loc("#send").click()
    loc("#send").click()
    state("Confirmed", 0, 596, 0, 400, 4)
    assert "zero" in loc("#msg").inner_text()
    loc("#resetPayout").click()
    state("Preview", 1000, 0, 0, 0, 0)
    loc("#tip").get_by_role("button", name="0.50", exact=True).click()
    loc("#send").click()
    assert loc("#withdraw").is_disabled()
    state("Preview", 950, 50, 0, 0, 0)
    loc("#reset").click()
    loc("#send").click()
    loc("#withdraw").click()
    state("Pending", 800, 99, 101, 0, 0)
    loc("#reset").click()
    state("Preview", 1000, 0, 0, 0, 0)
    context.close()
    assert not errors, errors
    print(
        f"PASS {width}x{height} CTA bottoms app {app_bottom}px and review {tip_bottom}px, {len(requests)} local requests, no errors or egress",
        flush=True,
    )


def main():
    payload = archive()
    assert payload == archive(), "Build not reproducible"
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python tests/check_pages.py Tippy-Pages.zip")
    assert payload == Path(sys.argv[1]).read_bytes(), "Archive differs from current build"
    with ZipFile(io.BytesIO(payload)) as z:
        assert z.testzip() is None
        files = {n: z.read(n) for n in z.namelist()}
    print("ZIP", len(files), len(payload), hashlib.sha256(payload).hexdigest(), flush=True)
    chrome = os.environ.get("CHROME_PATH")
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chrome, headless=True)
        try:
            for size in [(320, 640), (360, 800), (390, 844), (1366, 768)]:
                check(browser, *size, files)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
