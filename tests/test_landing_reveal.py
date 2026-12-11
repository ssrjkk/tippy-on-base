"""Regression guard for readable Tippy landing content before JavaScript runs."""
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "web" / "static"


def test_landing_reveals_are_readable_without_javascript():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert re.search(r'class="[^"]*\breveal\b', html)
    assert 'reveal-stagger' in html
    assert 'reveal-observed' not in html

    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    hidden = {
        selector.strip()
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if ".reveal" in selector and re.search(r"\bopacity:\s*0\s*;", body)
    }
    assert hidden == {
        ".reveal.reveal-observed",
        ".reveal-stagger.reveal-observed > *",
    }
