"""主題顏色：三處（app.css、settings.THEMES、app.js）要一致，每套的文字對比要過 WCAG AA。"""
import re
from pathlib import Path

import pytest

from meeting_local import settings, webapp

WEB = Path(webapp.__file__).parent / "web"
CSS = (WEB / "app.css").read_text(encoding="utf-8")
JS = (WEB / "app.js").read_text(encoding="utf-8")
BLOCK = re.compile(r'^(?::root, )?\[data-theme="(\w+)"\] \{(.*?)^\}', re.M | re.S)
PALETTES = {name: dict(re.findall(r"--([\w-]+): (#[0-9a-f]{6});", body)) for name, body in BLOCK.findall(CSS)}


def lum(color: str) -> float:
    ch = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_same_themes_in_css_python_and_js():
    js = re.findall(r"\['(\w+)', '", re.search(r"const THEMES = \[(.*)\];", JS).group(1))
    assert list(PALETTES) == list(settings.THEMES) == js
    assert settings.DEFAULTS["theme"] == js[0]


def test_every_theme_defines_the_same_variables():
    want = set(PALETTES["forest"])
    for name, pal in PALETTES.items():
        assert set(pal) == want, name
        assert pal["bg"] == settings.THEMES[name], name  # 視窗底色和網頁底色不同會閃一下


def test_no_hardcoded_colors_outside_palettes():
    rest = BLOCK.sub("", CSS)
    assert re.findall(r"#[0-9a-fA-F]{3,6}\b", rest) == ["#fff"]  # 只剩 HTML 預覽框的白底
    used = set(re.findall(r"var\(--([\w-]+)\)", rest + JS))
    assert used - set(PALETTES["forest"]) == {"mono"}


TEXT = [(fg, bg) for fg in ("fg", "fg2", "fg3", "muted", "mint", "sun") for bg in ("bg", "side", "card", "card2", "hover")]
TEXT += [("warn-fg", "warn-bg"), ("warn-fg2", "warn-bg"), ("warn-fg", "bg"), ("on-teal", "teal"), ("on-mint", "mint"),
         ("on-coral", "coral"), ("on-mark", "mark"), ("sun", "sun-bg"), ("fg3", "well"), ("link-hover", "bg")]


@pytest.mark.parametrize("name", list(settings.THEMES))
def test_text_contrast_is_readable(name):
    pal = PALETTES[name]
    bad = {f"{a} on {b}": round(contrast(pal[a], pal[b]), 2) for a, b in TEXT if contrast(pal[a], pal[b]) < 4.5}
    assert not bad


def test_theme_setting_roundtrip_and_rejects_unknown(tmp_path):
    p = tmp_path / "s.json"
    assert settings.load(p)["theme"] == "forest"  # 更新上來的人畫面不變
    settings.save({"theme": "paper"}, p)
    assert settings.load(p)["theme"] == "paper"
    settings.save({"theme": "nope"}, p)
    assert settings.load(p)["theme"] == "paper"
    p.write_text('{"theme": ["x"]}', encoding="utf-8")
    assert settings.load(p)["theme"] == "forest"
