"""The card's style sanitizer: pictures must survive it, script and foreign-scheme URLs must not.

The pattern lives in the built card (JavaScript). It uses only syntax that Python's ``re`` reads the
same way, so the test pulls the literal out of the file and checks it here, without a browser.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CARD = Path(__file__).resolve().parents[1] / "custom_components" / "taskdragon" / "frontend" / "taskdragon-card.js"


def _unsafe_style() -> re.Pattern[str]:
    source = CARD.read_text(encoding="utf-8")
    match = re.search(r"^const UNSAFE_STYLE = /(.+)/([a-z]*);$", source, re.MULTILINE)
    assert match, "UNSAFE_STYLE not found in the built card"
    body, flags = match.groups()
    return re.compile(body, re.IGNORECASE if "i" in flags else 0)


UNSAFE = _unsafe_style()


@pytest.mark.parametrize(
    "style",
    [
        "background-image:url('https://shop.test/photo.jpg')",
        'background-image:url("https://shop.test/photo.jpg")',
        "background-image:url(https://shop.test/photo.jpg)",
        "background-image:url('http://shop.test/photo.jpg')",
        "background-image:url('/api/taskdragon/hoard/photo/1?authSig=x')",
        'background-image:url("/local/people/alex.png")',
        "BACKGROUND-IMAGE:URL('HTTPS://SHOP.TEST/PHOTO.JPG')",
        "color:var(--primary-color);width:40%",
    ],
)
def test_pictures_and_plain_styles_are_kept(style: str) -> None:
    assert not UNSAFE.search(style)


@pytest.mark.parametrize(
    "style",
    [
        "background-image:url('javascript:alert(1)')",
        "background-image:url(javascript:alert(1))",
        "background-image:url('data:image/svg+xml;base64,PHN2Zz4=')",
        "background-image:url(data:image/png;base64,AAAA)",
        "background-image:url('//tracker.test/pixel.gif')",
        "background-image:url( //tracker.test/pixel.gif)",
        "background-image:url('ftp://files.test/x.png')",
        "background-image:url(\\6a avascript:alert(1))",
        "width:expression(alert(1))",
        "background:URL('JavaScript:alert(1)')",
    ],
)
def test_script_and_foreign_urls_are_refused(style: str) -> None:
    assert UNSAFE.search(style)
