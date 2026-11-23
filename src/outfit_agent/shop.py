"""Going shopping: spend a budget well, in stores or online, given the closet you have.

Amounts are whole cents. The store list and typical prices let the offline rules choose the
best quality a budget can reach; live prices and product pages come from a model with web search.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from urllib.parse import quote_plus

from .db import Outfit
from .items import _CATEGORY_WORDS, CATEGORIES, Item
from .recommend import SuggestionError

MODES = ("in-person", "online")
MAX_PICKS = 8
_AMOUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?"
_PRICE_IN_TEXT = re.compile(
    rf"\$\s*({_AMOUNT})(?![\d,])|\b({_AMOUNT})\s*(?:dollars?|bucks|usd)\b", re.I
)
_MORE_CATEGORY_WORDS = {
    "parka": "outerwear", "blazer": "outerwear", "windbreaker": "outerwear", "anorak": "outerwear",
    "vest": "layer", "pullover": "layer", "crewneck": "layer", "quarter-zip": "layer",
    "polo": "top", "henley": "top", "tank": "top", "tshirt": "top", "oxford": "top",
    "chinos": "bottom", "joggers": "bottom", "leggings": "bottom", "slacks": "bottom",
    "loafers": "shoes", "sandals": "shoes", "heels": "shoes", "flats": "shoes", "slippers": "shoes",
    "beanie": "accessory", "tie": "accessory", "socks": "accessory", "cap": "accessory",
    "bag": "accessory", "backpack": "accessory", "sunglasses": "accessory",
}  # fmt: skip
# Typical price in dollars by store tier (budget, mid, premium).
TYPICAL = {
    "top": (15, 30, 70),
    "layer": (30, 50, 110),
    "outerwear": (50, 100, 220),
    "bottom": (25, 50, 100),
    "dress": (30, 60, 130),
    "shoes": (35, 70, 130),
    "accessory": (10, 20, 45),
}
_ALL = frozenset(CATEGORIES)
_NO_SHOES = _ALL - {"shoes"}


class ShopError(SuggestionError):
    pass


# ---- money -------------------------------------------------------------------------------


def parse_money(text: object) -> int:
    """'$1,200.50' -> 120050 cents. Only positive amounts are accepted."""
    match = re.fullmatch(rf"\$?\s*({_AMOUNT})", str(text).strip())
    cents = int(Decimal(match.group(1).replace(",", "")) * 100) if match else 0
    if cents <= 0:
        raise ShopError(f"enter an amount like 200 or $49.90, got '{text}'")
    return cents


def money(cents: int) -> str:
    whole, part = divmod(cents, 100)
    return f"${whole:,}" + (f".{part:02d}" if part else "")


def price_in_text(text: str) -> int | None:
    """The last price written with $ or 'dollars' in free text, if any."""
    found = [m.group(1) or m.group(2) for m in _PRICE_IN_TEXT.finditer(text)]
    for amount in reversed(found):
        try:
            return parse_money(amount)
        except ShopError:
            continue
    return None


# ---- stores ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Store:
    name: str
    domain: str = ""  # product links must be on this host or a subdomain
    search: str = ""  # search page, with {q} for the query
    tier: int = 2  # 1 budget, 2 mid, 3 premium
    quality: int = 3  # 1-5, for what it costs
    carries: frozenset[str] = _ALL
    aliases: tuple[str, ...] = ()

    def search_url(self, query: str) -> str:
        return self.search.format(q=quote_plus(query)) if self.search else ""


# Listed best-known first within a tier: ties in best_store go to the earlier store.
STORES = (
    Store(
        "Old Navy",
        "oldnavy.gap.com",
        "https://oldnavy.gap.com/browse/search.do?searchText={q}",
        tier=1,
        quality=2,
    ),
    Store("Target", "target.com", "https://www.target.com/s?searchTerm={q}", tier=1, quality=2),
    Store(
        "H&M",
        "hm.com",
        "https://www2.hm.com/en_us/search-results.html?q={q}",
        tier=1,
        quality=2,
        aliases=("h and m",),
    ),
    Store(
        "Uniqlo",
        "uniqlo.com",
        "https://www.uniqlo.com/us/en/search?q={q}",
        tier=2,
        quality=4,
        carries=_NO_SHOES,
    ),
    Store("Quince", "quince.com", "https://www.quince.com/search?q={q}", tier=2, quality=4),
    Store(
        "Gap",
        "www.gap.com",
        "https://www.gap.com/browse/search.do?searchText={q}",
        tier=2,
        quality=3,
        carries=_NO_SHOES,
    ),
    Store(
        "L.L.Bean",
        "llbean.com",
        "https://www.llbean.com/llb/search/?freeText={q}",
        tier=3,
        quality=5,
    ),
    Store("Nordstrom", "nordstrom.com", "https://www.nordstrom.com/sr?keyword={q}", tier=3,
          quality=4),
)  # fmt: skip


def _store_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


_BY_KEY = {_store_key(n): s for s in STORES for n in (s.name, *s.aliases)}


def find_store(name: str) -> Store:
    """The catalog entry for a store name, or a mid-priced store we know nothing else about."""
    cleaned = _clean(name)
    return _BY_KEY.get(_store_key(cleaned)) or Store(cleaned)


def parse_stores(text: str) -> list[Store]:
    stores = [find_store(part) for part in re.split(r"[,;\n]", text) if part.strip()]
    return list({s.name: s for s in stores if s.name}.values())


def typical_price(store: Store, category: str) -> int:
    return TYPICAL[category][store.tier - 1] * 100


def best_store(category: str, share: int, stores: list[Store]) -> Store | None:
    """The best quality that fits this share of the budget, cheapest first among equals."""
    fits = [s for s in stores if category in s.carries and typical_price(s, category) <= share]
    return max(fits, key=lambda s: (s.quality, -typical_price(s, category)), default=None)


# ---- what to buy -------------------------------------------------------------------------


@dataclass
class Want:
    kind: str
    category: str
    reason: str = ""


def _clean(value: object) -> str:
    """One line of text with control characters (say, terminal escapes in a web page) removed."""
    return re.sub(r"[\s\x00-\x1f\x7f-\x9f]+", " ", str(value or "")).strip()


def want_category(text: str) -> str:
    """The closet category of a free-text kind; the last word is the noun ('dress shoes')."""
    words = {**_CATEGORY_WORDS, **_MORE_CATEGORY_WORDS, **{c: c for c in CATEGORIES}}
    for word in reversed(re.findall(r"[a-z-]+", text.lower())):
        for form in (word, word.removesuffix("s"), word.removesuffix("es")):
            if form in words:
                return words[form]
    return "top"


def parse_wants(text: str) -> list[Want]:
    kinds = [_clean(k).lower() for k in re.split(r"[,;\n]|\band\b", text)]
    return [Want(k, want_category(k)) for k in dict.fromkeys(k for k in kinds if k)]


def wardrobe_gaps(items: list[Item]) -> list[Want]:
    """What the closet is short of, most basic first."""
    counts = Counter(it.category for it in items)
    gaps = [
        Want(kind, category, f"you have {counts[category]} and could use {minimum}")
        for category, minimum, kind in (
            ("top", 4, "everyday top"),
            ("bottom", 2, "everyday pants"),
            ("shoes", 2, "everyday shoes"),
            ("layer", 1, "warm layer"),
        )
        if counts[category] < minimum
    ]
    outer = [it for it in items if it.category == "outerwear"]
    if not any(it.waterproof for it in outer):
        gaps.append(Want("rain jacket", "outerwear", "nothing in the closet keeps the rain off"))
    if not any(it.warmth >= 4 for it in outer):
        gaps.append(Want("warm winter coat", "outerwear", "no coat for the coldest days"))
    if not any(it.formality >= 4 for it in items):
        gaps.append(Want("dress shirt", "top", "nothing for an interview or formal event"))
    return gaps or [Want("versatile top", "top", "a fresh piece to rotate in")]


def style_colors(items: list[Item], limit: int = 3) -> list[str]:
    counts = Counter(color for it in items for color in it.colors)
    return [color for color, _ in counts.most_common(limit)]


# ---- plans -------------------------------------------------------------------------------


@dataclass
class ShopRequest:
    mode: str  # in-person | online
    budget: int
    items: list[Item]
    day: date
    stores: list[Store]
    wants: list[Want] = field(default_factory=list)  # empty: shop for the closet's gaps
    history: list[Outfit] = field(default_factory=list)
    profile: str = ""


@dataclass
class Pick:
    name: str
    category: str
    store: str
    price: int
    why: str = ""
    pairs_with: list[str] = field(default_factory=list)
    url: str = ""
    link: str = ""  # ok | unchecked | search


@dataclass
class ShopPlan:
    mode: str
    budget: int
    stores: list[str]
    picks: list[Pick] = field(default_factory=list)
    tips: list[str] = field(default_factory=list)
    source: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(p.price for p in self.picks)


def rules_plan(req: ShopRequest) -> ShopPlan:
    """Split the budget by what each piece usually costs, then take the best store for each
    share. Whatever a piece doesn't use rolls over to the next one."""
    wants = (req.wants or wardrobe_gaps(req.items))[:MAX_PICKS]
    weights = [TYPICAL[w.category][1] for w in wants]
    weight_left = sum(weights)
    remaining = req.budget
    picks: list[Pick] = []
    tips: list[str] = []
    for want, weight in zip(wants, weights, strict=True):
        share = remaining * weight // weight_left
        weight_left -= weight
        store = best_store(want.category, share, req.stores)
        if store is None:
            tips.append(f"The budget doesn't stretch to {want.kind} at these stores.")
            continue
        remaining -= typical_price(store, want.category)
        reason = f"{want.reason}; " if want.reason else ""
        picks.append(
            Pick(
                name=want.kind,
                category=want.category,
                store=store.name,
                price=typical_price(store, want.category),
                why=f"{reason}{store.name} is the best quality that fits about {money(share)}",
                url=store.search_url(want.kind) if req.mode == "online" else "",
                link="search" if req.mode == "online" else "",
            )
        )
    if colors := style_colors(req.items):
        tips.append(f"Your closet leans {', '.join(colors)}: those colors will mix easily.")
    return ShopPlan(
        mode=req.mode,
        budget=req.budget,
        stores=list(dict.fromkeys(p.store for p in picks)) or [s.name for s in req.stores],
        picks=picks,
        tips=tips,
        source="rules",
    )
