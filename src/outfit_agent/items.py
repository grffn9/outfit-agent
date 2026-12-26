"""The clothing item model: categories, ID prefixes, and cleaning up item fields."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from math import isfinite

# category -> ID prefix. A "layer" goes over a top (sweater, hoodie, cardigan, fleece);
# "outerwear" is a jacket or coat.
CATEGORIES = {
    "top": "TOP",
    "layer": "LYR",
    "outerwear": "OUT",
    "bottom": "BTM",
    "dress": "DRS",
    "shoes": "SHO",
    "accessory": "ACC",
}
STATUSES = ("available", "laundry", "away", "retired")
TEXT_FIELDS = ("name", "kind", "pattern", "material", "brand", "size", "care", "notes")
FIELDS = (*TEXT_FIELDS, "category", "colors", "warmth", "formality", "waterproof", "status")

WARMTH_HELP = "warmth 1-5 (1 tank top/shorts, 3 sweater/jeans, 5 winter parka)"
FORMALITY_HELP = "formality 1-5 (1 athletic/lounge, 2 casual, 3 smart casual, 4 business, 5 formal)"

_CATEGORY_WORDS = {
    "shirt": "top", "tee": "top", "t-shirt": "top", "blouse": "top", "tops": "top",
    "sweater": "layer", "hoodie": "layer", "cardigan": "layer", "fleece": "layer",
    "sweatshirt": "layer", "jacket": "outerwear", "coat": "outerwear", "outer": "outerwear",
    "pants": "bottom", "jeans": "bottom", "shorts": "bottom", "skirt": "bottom",
    "bottoms": "bottom", "trousers": "bottom", "shoe": "shoes", "sneakers": "shoes",
    "boots": "shoes", "footwear": "shoes", "accessories": "accessory", "hat": "accessory",
    "scarf": "accessory", "gloves": "accessory", "belt": "accessory", "jumpsuit": "dress",
    "romper": "dress", "one-piece": "dress",
}  # fmt: skip


class ItemError(ValueError):
    pass


@dataclass
class Item:
    id: str
    name: str
    category: str
    kind: str = ""
    colors: list[str] = field(default_factory=list)
    pattern: str = ""
    material: str = ""
    brand: str = ""
    size: str = ""
    warmth: int = 2
    formality: int = 2
    waterproof: bool = False
    care: str = ""
    notes: str = ""
    photos: list[str] = field(default_factory=list)
    status: str = "available"

    def label(self) -> str:
        return f"{self.id} {self.name}"

    def to_dict(self) -> dict:
        return asdict(self)


def normalize_category(value: object) -> str:
    text = str(value or "").strip().lower()
    if text in CATEGORIES:
        return text
    if text in _CATEGORY_WORDS:
        return _CATEGORY_WORDS[text]
    raise ItemError(f"unknown category '{value}' (choose from {', '.join(CATEGORIES)})")


def _shown(value: object, limit: int = 40) -> str:
    """The value for an error message, cut short: a model can answer with hundreds of digits."""
    try:
        text = str(value)
    except ValueError:  # Python won't print an integer of more than 4300 digits
        return "a huge number"
    return text if len(text) <= limit else f"{text[:limit]}..."


def _level(value: object, name: str) -> int:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as e:
        raise ItemError(f"{name} must be a number from 1 to 5, got '{_shown(value)}'") from e
    if not isfinite(number):
        raise ItemError(f"{name} must be a number from 1 to 5, got '{_shown(value)}'")
    n = round(number)
    return min(5, max(1, n))


def _bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def _colors(value: object) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[,/;]| and ", value)
    if not isinstance(value, list):
        return []
    return [str(c).strip().lower() for c in value if c is not None and str(c).strip()]


def _text(value: object) -> str:
    """One line of text; a model may answer with a list (say, one entry per line of a tag)."""
    if isinstance(value, list):
        value = ", ".join(str(v).strip() for v in value if v is not None and str(v).strip())
    return re.sub(r"\s+", " ", str(value)).strip()


def clean_fields(raw: dict, partial: bool = False) -> dict:
    """Validated item fields from model output or user edits. With partial=True, only the
    fields present are returned (for edits), and a name can't be blanked; otherwise name and
    category are required and the rest get defaults. A null counts as a field left out, except
    a null category, which is an error."""
    out: dict = {}
    for key in TEXT_FIELDS:
        if key in raw and raw[key] is not None:
            out[key] = _text(raw[key])
    if "category" in raw:
        out["category"] = normalize_category(raw["category"])
    if "colors" in raw:
        out["colors"] = _colors(raw["colors"])
    if raw.get("warmth") is not None:
        out["warmth"] = _level(raw["warmth"], "warmth")
    if raw.get("formality") is not None:
        out["formality"] = _level(raw["formality"], "formality")
    if "waterproof" in raw:
        out["waterproof"] = _bool(raw["waterproof"])
    if raw.get("status") is not None:
        status = str(raw["status"]).strip().lower()
        if status not in STATUSES:
            raise ItemError(f"unknown status '{status}' (choose from {', '.join(STATUSES)})")
        out["status"] = status
    unknown = set(raw) - set(FIELDS) - {"id", "photos"}
    if partial and unknown:
        raise ItemError(
            f"unknown field(s): {', '.join(sorted(unknown))} (fields: {', '.join(FIELDS)})"
        )
    if (not partial or "name" in raw) and not out.get("name"):
        raise ItemError("an item needs a name")
    if not partial and "category" not in out:
        raise ItemError("an item needs a category")
    return out


def parse_assignments(pairs: list[str]) -> dict:
    """['name=Navy fleece', 'warmth=3'] -> {'name': 'Navy fleece', 'warmth': '3'}."""
    out = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise ItemError(f"expected field=value, got '{pair}'")
        out[key.strip().lower()] = value.strip()
    return out


def describe(item: Item) -> str:
    """One line for prompts and listings."""
    parts = [item.kind or item.category]
    if item.colors:
        parts.append("/".join(item.colors))
    for label, value in (("brand", item.brand), ("size", item.size), ("material", item.material)):
        if value:
            parts.append(f"{label} {value}")
    parts.append(f"warmth {item.warmth}, formality {item.formality}")
    if item.waterproof:
        parts.append("waterproof")
    return ", ".join(parts)
