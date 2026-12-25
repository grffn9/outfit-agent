"""The app's look: design tokens, the web stylesheet, its fonts, and item swatches.

Tokens live in `static/tokens.css` and are shared by the web app, `outfit serve` and the 403
page, so a color changes in one place. `docs/design.md` has the rules for new pages.
"""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path

from .items import Item

STATIC = Path(__file__).resolve().parent / "static"
TOKENS = (STATIC / "tokens.css").read_text(encoding="utf-8")
APP_CSS = TOKENS + (STATIC / "app.css").read_text(encoding="utf-8")
# In the stylesheet's URL, so a new release is never shown with the old cached one.
APP_CSS_VERSION = hashlib.sha256(APP_CSS.encode()).hexdigest()[:12]
FONTS = ("archivo.woff2", "plex-mono-400.woff2", "plex-mono-500.woff2")

# The app's mark, a garment tag. `static/icon.svg` is the same drawing as a favicon.
MARK = (
    '<svg viewBox="0 0 32 32" aria-hidden="true" focusable="false">'
    '<rect width="32" height="32" rx="7"/><path class="mark-cut" '
    'd="M12 6h8l4 5v13a2 2 0 0 1-2 2H10a2 2 0 0 1-2-2V11z"/><circle cx="16" cy="11.5" r="1.9"/>'
    "</svg>"
)

# The 403 page can't load the stylesheet: that needs the access the visitor doesn't have.
PLAIN_CSS = (
    TOKENS
    + """body { margin: 0; padding: 18vh var(--s4) var(--s12); font: var(--t-md)/1.5 var(--sans);
  color: var(--ink); background: var(--page); }
h1, p { max-width: 26rem; margin-inline: auto; }
h1 { margin-block: 0 var(--s3); font-size: var(--t-2xl); line-height: 1.1;
  letter-spacing: -.025em; }
p { margin-block: 0 var(--s4); color: var(--muted); }
a { color: var(--accent); }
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
# Shades that are often written before their plain color, as in "navy blue". The shade wins there.
SHADE_OF = {
    "charcoal": ("grey", "gray"),
    "slate": ("grey", "gray"),
    "navy": ("blue",),
    "indigo": ("blue",),
    "denim": ("blue",),
    "cobalt": ("blue",),
    "olive": ("green",),
    "sage": ("green",),
    "mint": ("green",),
    "forest": ("green",),
}
WARMTH_WORDS = {1: "Very light", 2: "Light", 3: "Midweight", 4: "Warm", 5: "Very warm"}
FORMALITY_WORDS = {1: "Lounge", 2: "Casual", 3: "Smart casual", 4: "Business", 5: "Formal"}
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
    last = max((i for i, w in enumerate(words) if w in COLORS), default=-1)
    if last > 0 and words[last] in SHADE_OF.get(words[last - 1], ()):
        last -= 1
    base = COLORS[words[last]] if last >= 0 else ""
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


def facts(item: Item) -> str:
    """What an item is, for people: "Navy, white · Cotton · Light · Smart casual". Plain text."""
    parts = [
        item.kind,
        ", ".join(item.colors),
        item.brand,
        item.material,
        f"Size {item.size}" if item.size else "",
        WARMTH_WORDS.get(item.warmth, ""),
        FORMALITY_WORDS.get(item.formality, ""),
        "Waterproof" if item.waterproof else "",
    ]
    return " · ".join(p[:1].upper() + p[1:] for p in parts if p)


def item_tiles(ids: Sequence[str], items: Mapping[str, Item]) -> str:
    """An outfit's items as a grid of large tags with their names."""
    tiles = []
    for item_id in ids:
        item = items.get(item_id)
        name = item.name if item else f"{item_id} (no longer in closet)"
        about = f'<span class="muted">{html.escape(facts(item))}</span>' if item else ""
        tiles.append(f"<li>{tag(item)}<strong>{html.escape(name)}</strong>{about}</li>")
    return f'<ul class="rack">{"".join(tiles)}</ul>'


def thumbs(ids: Sequence[str], items: Mapping[str, Item]) -> str:
    """A row of small tags; the names are always listed next to it."""
    return f'<div class="thumbs">{"".join(tag(items.get(i)) for i in ids)}</div>' if ids else ""


def day_text(day: date, *, short: bool = False) -> str:
    """Like "Monday, December 21, 2026" (or "Mon, Dec 21, 2026") in a `<time>` element."""
    text = f"{day:%a, %b} {day.day}, {day.year}" if short else f"{day:%A, %B} {day.day}, {day.year}"
    return f'<time datetime="{day.isoformat()}">{text}</time>'
