"""The app's look: design tokens, the web stylesheet, its fonts, and item swatches.

Tokens live in `static/tokens.css` and are shared by the web app, `outfit serve` and the 403
page, so a color changes in one place. `docs/design.md` has the rules for new pages.
"""

from __future__ import annotations

import hashlib
import html
import re
from pathlib import Path

from .items import Item

STATIC = Path(__file__).resolve().parent / "static"
TOKENS = (STATIC / "tokens.css").read_text(encoding="utf-8")
APP_CSS = TOKENS + (STATIC / "app.css").read_text(encoding="utf-8")
# In the stylesheet's URL, so a new release is never shown with the old cached one.
APP_CSS_VERSION = hashlib.sha256(APP_CSS.encode()).hexdigest()[:12]
FONTS = ("archivo.woff2", "plex-mono-400.woff2", "plex-mono-500.woff2")

# The 403 page can't load the stylesheet: that needs the access the visitor doesn't have.
PLAIN_CSS = (
    TOKENS
    + """body { margin: 0; padding: var(--s12) var(--s4); font: var(--t-md)/1.5 var(--sans);
  color: var(--ink); background: var(--page); }
h1 { max-width: 34rem; margin: 0 auto var(--s4); padding-top: var(--s4); font-size: var(--t-xl);
  line-height: 1.15; border-top: 1px solid var(--ink); }
p { max-width: 34rem; margin: 0 auto; }
"""
)

# Color names people and models write on items. Anything else gets a hatched tag, not a guess.
COLORS = {
    "black": "#1b1c1e",
    "white": "#fbfbf9",
    "off-white": "#f3efe4",
    "ivory": "#f4eedb",
    "cream": "#efe6d0",
    "ecru": "#e6dcc3",
    "beige": "#d9c8a9",
    "oatmeal": "#d8ccb6",
    "sand": "#d3bd94",
    "stone": "#bdb5a4",
    "khaki": "#b3a176",
    "tan": "#c39a6b",
    "camel": "#b98a54",
    "brown": "#6b4630",
    "chocolate": "#4a2e20",
    "cognac": "#934d24",
    "rust": "#a5492a",
    "grey": "#8c9092",
    "gray": "#8c9092",
    "heather": "#a2a5a8",
    "silver": "#bfc3c5",
    "charcoal": "#3d4145",
    "slate": "#55636e",
    "navy": "#1f2a44",
    "indigo": "#2c3350",
    "denim": "#4a6282",
    "blue": "#2f5fa8",
    "cobalt": "#1f47a3",
    "teal": "#1f6f74",
    "turquoise": "#3aa6a3",
    "green": "#3f6b4d",
    "olive": "#636237",
    "sage": "#94a387",
    "mint": "#b2d8c1",
    "forest": "#264a36",
    "yellow": "#e4bf3f",
    "mustard": "#c4922a",
    "gold": "#b8923f",
    "orange": "#d1702b",
    "coral": "#e07a62",
    "red": "#b02a2b",
    "burgundy": "#5e1f2d",
    "maroon": "#5f2226",
    "wine": "#5b2033",
    "pink": "#dfa0ad",
    "rose": "#c77f88",
    "purple": "#5f4382",
    "lavender": "#b4a6d2",
    "plum": "#56304f",
}
MAX_BANDS = 3
LINE = 'stroke="currentColor" vector-effect="non-scaling-stroke"'  # 1px at any tag size


def _mix(color: str, other: int, share: float) -> str:
    parts = (int(color[i : i + 2], 16) for i in (1, 3, 5))
    return "#" + "".join(f"{round(p * (1 - share) + other * share):02x}" for p in parts)


def color_hex(name: str) -> str:
    """A hex value for a color name such as "navy" or "light blue", or "" when unknown."""
    name = name.strip().lower()
    if name in COLORS:
        return COLORS[name]
    words = re.findall(r"[a-z]+", name)
    base = next((COLORS[w] for w in reversed(words) if w in COLORS), "")
    if base and "dark" in words:
        return _mix(base, 0, 0.35)
    if base and ("light" in words or "pale" in words):
        return _mix(base, 255, 0.4)
    return base


def tag(item: Item | None, photo_base: str = "/closet/photos/") -> str:
    """An item's picture: its first photo, or a swing tag in its saved colors (hatched when
    none is known). Decorative, because the item's name and colors are always next to it."""
    if item is not None and item.photos:
        src = html.escape(photo_base + item.photos[0], quote=True)
        return f'<img class="thumb" src="{src}" alt="" width="40" height="48">'
    fills = [c for c in map(color_hex, item.colors if item else ()) if c][:MAX_BANDS]
    shape = "M8.5.5H31.5L39.5 8.5V47.5H.5V8.5Z"
    if fills:  # fill attributes, because the page's policy allows no inline styles
        body = f'<path d="{shape}" fill="{fills[0]}"/>'
        for n, fill in enumerate(fills[1:], 1):
            top = 48 - 10 * (len(fills) - n)
            body += f'<path d="M.5 {top}H39.5V{top + 9.5}H.5Z" fill="{fill}"/>'
    else:
        body = (
            f'<path class="tag-none" d="{shape}"/>'
            '<path d="M1 26L18 9M1 36L28 9M1 46L36 11M10 47L39 18M20 47L39 28M30 47L39 38" '
            f'fill="none" {LINE}/>'
        )
    return (
        '<svg class="thumb" viewBox="0 0 40 48" aria-hidden="true" focusable="false">'
        f'{body}<path d="{shape}" fill="none" {LINE}/>'
        f'<circle class="tag-hole" cx="20" cy="6.5" r="2" {LINE}/></svg>'
    )
