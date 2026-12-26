"""Turn photos of a clothing item and/or its tags into a proposed closet entry."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .items import CATEGORIES, FORMALITY_HELP, WARMTH_HELP, Item, ItemError, clean_fields, describe
from .llm import Chain, LLMError

if TYPE_CHECKING:
    from .db import Closet

ANSWER_SHAPE = """{
  "name": "Navy Patagonia fleece",
  "category": "layer",
  "kind": "fleece pullover",
  "colors": ["navy"],
  "pattern": "solid",
  "material": "100% polyester",
  "brand": "Patagonia",
  "size": "M",
  "warmth": 3,
  "formality": 2,
  "waterproof": false,
  "care": "machine wash cold, tumble dry low",
  "notes": "",
  "tag_text": "every line you can read on the tags",
  "unsure": ["size"],
  "match_id": null,
  "match_reason": ""
}"""


@dataclass
class Proposal:
    fields: dict
    tag_text: str = ""
    unsure: list[str] = field(default_factory=list)
    match_id: str | None = None
    match_reason: str = ""
    source: str = ""


def intake_prompt(text: str, existing: list[Item], n_images: int) -> str:
    seen = "\n".join(f"{it.id} | {it.name} | {describe(it)}" for it in existing) or "(none yet)"
    photos = (
        f"The {n_images} attached image(s) show a clothing item and/or its tags (brand, size, "
        "material and care labels). Read every tag you can."
        if n_images
        else "There are no photos; work from the description."
    )
    return f"""You are cataloguing one clothing item for the user's digital closet.
{photos}
The user says: {text or "(nothing)"}

Fill in what the item is. Rules:
- category is one of: {", ".join(CATEGORIES)}. A "layer" goes over a top (sweater, hoodie,
  cardigan, fleece); "outerwear" is a jacket or coat.
- {WARMTH_HELP}; {FORMALITY_HELP}.
- Take brand, size, material and care from the tags when visible; otherwise leave them "".
  Never invent a brand or size. List fields you guessed in "unsure".
- notes: only what the user said about fit or use (e.g. "runs a bit large"), else "".
- name: short and recognisable, e.g. color + brand + kind.
- If this is clearly one of the existing items below (same item, e.g. a photo of its tag),
  set match_id to its ID and say why in match_reason; otherwise null.

Existing items:
{seen}

Reply with ONLY a JSON object like:
{ANSWER_SHAPE}"""


def _encodable(value: object) -> object:
    """A model answer without lone surrogates: JSON may escape half of an emoji's pair, and a
    string holding one can't be encoded for a page or the database."""
    if isinstance(value, str):
        return re.sub("[\ud800-\udfff]", "", value)
    if isinstance(value, list):
        return [_encodable(v) for v in value]
    if isinstance(value, dict):
        return {k: _encodable(v) for k, v in value.items()}
    return value


def propose(images: list[Path], text: str, existing: list[Item], chain: Chain) -> Proposal:
    if not images and not text.strip():
        raise ItemError("give at least one photo or a --text description")
    prompt = intake_prompt(text, existing, len(images))
    errors = []
    for _ in range(2):
        answer = _encodable(chain.ask_json(prompt, images))
        if not isinstance(answer, dict):
            errors.append("answer is not a JSON object")
            continue
        try:
            fields = clean_fields(answer)
        except ItemError as e:
            errors.append(str(e))
            prompt += f"\n\nYour previous answer was invalid ({e}). Answer again."
            continue
        match = answer.get("match_id")
        known = {it.id for it in existing}
        match_id = str(match).strip().upper() if match else None
        unsure = answer.get("unsure")
        unsure = [unsure] if isinstance(unsure, str) else unsure if isinstance(unsure, list) else []
        return Proposal(
            fields=fields,
            tag_text=str(answer.get("tag_text") or "").strip(),
            unsure=[str(u).strip() for u in unsure if str(u).strip()],
            match_id=match_id if match_id in known else None,
            match_reason=str(answer.get("match_reason") or "").strip(),
            source=chain.last_backend,
        )
    raise LLMError("the model's item description didn't validate: " + "; ".join(errors))


def merge_update(item: Item, fields: dict, edits: dict | None = None) -> dict:
    """Fields to apply when new photos/tags describe an existing item: new non-empty values
    win (tags are more reliable than an earlier guess), notes are appended. `edits` are the
    fields the user set themselves: they apply as given, though new notes are still appended."""
    edits = edits or {}
    update = {}
    for key, value in (fields | edits).items():
        if key in edits and (key != "notes" or not value):
            update[key] = value
            continue
        if key in ("category", "status"):
            continue
        if key == "notes":
            if value and value.lower() not in item.notes.lower():
                update["notes"] = f"{item.notes}; {value}" if item.notes else value
            continue
        if value in ("", [], None) or value is False:
            continue  # a tag photo can't show the item isn't waterproof: keep what we know
        update[key] = value
    return update


def save_photos(images: list[Path], item_id: str, photos_dir: Path, start: int = 1) -> list[str]:
    """Copy photos into the closet's photo folder as <ID>-<n>.<ext>, numbered after any photos
    already there so none is overwritten; returns the file names."""
    photos_dir.mkdir(parents=True, exist_ok=True)
    taken = [p.stem.rsplit("-", 1)[-1] for p in photos_dir.glob(f"{item_id}-*")]
    start = max([start] + [int(t) + 1 for t in taken if t.isdigit()])
    names = []
    created: list[Path] = []
    try:
        for n, img in enumerate(images, start):
            name = f"{item_id}-{n}{img.suffix.lower()}"
            destination = photos_dir / name
            temporary = photos_dir / f".{name}.tmp"
            created.append(temporary)
            shutil.copyfile(img, temporary)
            temporary.replace(destination)
            created[-1] = destination
            names.append(name)
    except OSError:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return names


def add_item(closet: Closet, fields: dict, images: list[Path], photos_dir: Path) -> Item:
    """Check the fields, copy photos, then save the new item. Bad fields touch no files, and a
    failed copy or save leaves neither an item nor its photos behind. The write lock is held
    throughout, so no other process can take the ID the photos are named after."""
    fields = clean_fields(fields)
    photos: list[str] = []
    try:
        with closet.transaction():
            if images:
                photos = save_photos(images, closet.next_id(fields["category"]), photos_dir)
            return closet.add(fields, photos, commit=False)
    except Exception:
        _remove_photos(photos, photos_dir)
        raise


def update_item(
    closet: Closet,
    match: Item,
    fields: dict,
    images: list[Path],
    photos_dir: Path,
    edits: dict | None = None,
) -> Item:
    """Merge a proposal and the user's own `edits` (see merge_update) into the item it matched
    and add the new photos after its old ones. The item is read again under the write lock, so
    photos and notes saved since `match` was read are kept.
    A failed save removes the photos it copied."""
    photos: list[str] = []
    try:
        with closet.transaction():
            item = closet.get(match.id)
            update = merge_update(item, fields, edits)
            photos = save_photos(images, item.id, photos_dir, start=len(item.photos) + 1)
            update["photos"] = item.photos + photos
            return closet.update(item.id, update)
    except Exception:
        _remove_photos(photos, photos_dir)
        raise


def _remove_photos(names: list[str], photos_dir: Path) -> None:
    for name in names:
        (photos_dir / name).unlink(missing_ok=True)
