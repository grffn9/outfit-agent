"""The shared look: token contrast, item tags, and the static files behind Access."""

from __future__ import annotations

import re
from datetime import date

import pytest
from starlette.testclient import TestClient

from outfit_agent import serve, theme, web
from outfit_agent.access import FORBIDDEN_HTML
from outfit_agent.items import Item

ALICE = "alice@example.com"


@pytest.fixture
def client(tmp_path) -> TestClient:
    settings = web.load_settings(
        {
            "APP_ENV": "development",
            "DEV_AUTH_EMAIL": ALICE,
            "APP_SECRET_KEY": "s" * 40,
            "OUTFIT_WEB_DATA": str(tmp_path / "web"),
        }
    )
    return TestClient(web.create_app(settings), base_url="http://localhost:8000")


def palettes() -> dict[str, dict[str, str]]:
    light, dark = theme.TOKENS.split("@media (prefers-color-scheme: dark)")
    find = re.compile(r"--([a-z-]+): (#[0-9a-f]{6});")
    return {"light": dict(find.findall(light)), "dark": dict(find.findall(dark))}


def contrast(a: str, b: str) -> float:
    def luminance(color: str) -> float:
        parts = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_text_colors_are_readable_in_both_modes(mode):
    colors = palettes()[mode]
    for name in ("ink", "muted", "accent", "accent-strong", "ok", "warn", "err"):
        for ground in ("page", "surface"):
            assert contrast(colors[name], colors[ground]) >= 4.5, (name, ground)
    for kind in ("accent", "action"):  # filled buttons
        for fill in (kind, f"{kind}-strong"):
            assert contrast(colors[f"on-{kind}"], colors[fill]) >= 4.5
    for ground in ("page", "surface"):  # control borders
        assert contrast(colors["field"], colors[ground]) >= 3


def test_stylesheets_take_their_colors_from_the_tokens():
    rules = (theme.STATIC / "app.css").read_text(encoding="utf-8")
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rules)
    for css in (theme.APP_CSS, theme.PLAIN_CSS, serve.CSS):
        assert css.startswith(theme.TOKENS)
        used = set(re.findall(r"var\(--([a-z0-9-]+)\)", css))
        assert used <= set(re.findall(r"--([a-z0-9-]+):", theme.TOKENS))
    assert theme.PLAIN_CSS.encode() in FORBIDDEN_HTML


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Navy", theme.COLORS["navy"]),
        ("heather grey", theme.COLORS["grey"]),
        ("navy blue", theme.COLORS["navy"]),
        ("Forest Green", theme.COLORS["forest"]),
        ("olive green", theme.COLORS["olive"]),
        ("charcoal grey", theme.COLORS["charcoal"]),
        ("charcoal gray", theme.COLORS["charcoal"]),
        ("navy grey", theme.COLORS["grey"]),  # not a kind of grey: the last color wins
        ("blue green", theme.COLORS["green"]),
        ("off-white", theme.COLORS["off-white"]),
        ("leopard print", ""),
        ("", ""),
    ],
)
def test_color_names(name, expected):
    assert theme.color_hex(name) == expected


def test_light_and_dark_shades_differ_from_the_base():
    shades = {theme.color_hex(n) for n in ("blue", "light blue", "dark blue")}
    assert len(shades) == 3 and all(re.fullmatch(r"#[0-9a-f]{6}", s) for s in shades)
    assert theme.color_hex("dark olive green") == theme.color_hex("dark olive")
    assert theme.color_hex("light navy blue") == theme.color_hex("light navy")


def test_tag_shows_the_photo_or_the_saved_colors():
    item = Item(id="TOP-001", name="Breton tee", category="top", colors=["navy", "white"])
    tag = theme.tag(item)
    assert theme.COLORS["navy"] in tag and theme.COLORS["white"] in tag
    assert 'aria-hidden="true"' in tag and "style=" not in tag

    item.photos = ['a".jpg']
    assert 'src="/closet/photos/a&quot;.jpg"' in theme.tag(item) and 'alt=""' in theme.tag(item)


def test_tag_never_echoes_an_unknown_color():
    item = Item(id="TOP-001", name="Shirt", category="top", colors=['"><script>'])
    assert "script" not in theme.tag(item)
    assert "tag-none" in theme.tag(item) and "tag-none" in theme.tag(None)


def test_facts_describe_an_item_in_words():
    item = Item(id="TOP-001", name="Tee", category="top", colors=["navy", "white"], warmth=1)
    item.material = "cotton"
    assert theme.facts(item) == "Navy, white · Cotton · Very light · Casual"


def test_tiles_escape_names_and_mark_items_that_are_gone():
    item = Item(id="TOP-001", name="<b>Tee</b>", category="top")
    tiles = theme.item_tiles(["TOP-001", "TOP-009"], {"TOP-001": item})
    assert "&lt;b&gt;Tee" in tiles and "<b>" not in tiles
    assert "TOP-009 (no longer in closet)" in tiles


def test_day_text_keeps_the_iso_date_for_machines():
    text = theme.day_text(date(2026, 12, 5))
    assert text == '<time datetime="2026-12-05">Saturday, December 5, 2026</time>'
    assert ">Sat, Dec 5, 2026<" in theme.day_text(date(2026, 12, 5), short=True)


def test_icon_is_served_and_linked(client):
    assert 'href="/static/icon.svg"' in client.get("/history").text
    res = client.get("/static/icon.svg")
    assert res.status_code == 200 and res.headers["content-type"].startswith("image/svg+xml")


def test_fonts_are_served_and_nothing_else_is(client):
    for name in theme.FONTS:
        res = client.get(f"/static/fonts/{name}")
        assert res.status_code == 200 and res.headers["content-type"] == "font/woff2"
        assert res.content[:4] == b"wOF2"
        assert f"/static/fonts/{name}" in theme.APP_CSS
    for name in ("OFL-archivo.txt", "..%2Ftokens.css", "nope.woff2"):
        assert client.get(f"/static/fonts/{name}").status_code == 404


def test_shell_links_the_current_stylesheet_and_marks_the_current_page(client):
    page = client.get("/closet/add").text
    assert f'href="/static/app.css?v={theme.APP_CSS_VERSION}"' in page
    assert re.findall(r'<a href="([^"]+)" aria-current="true"', page) == ["/closet/add"]
    assert '<details class="more here">' in page
    for href, _ in (*web.MAIN_LINKS, *web.MORE_LINKS):
        assert f'<a href="{href}"' in page


@pytest.mark.parametrize(
    ("path", "link"),
    [
        ("/", ""),
        ("/today/worn", "/today"),
        ("/closet/items/abc", "/closet"),
        ("/outfits/abc", "/history"),
        ("/shopping", ""),
    ],
)
def test_current_link(path, link):
    assert web._current_link(path) == link


def test_unknown_pages_get_the_styled_404(client):
    res = client.get("/no-such-page")
    assert res.status_code == 404
    assert "Not Found" in res.text and theme.PLAIN_CSS in res.text
