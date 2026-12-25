"""SQLite store for the closet (items), outfit history, and a small cache."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from .items import CATEGORIES, Item, ItemError, clean_fields

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    colors TEXT NOT NULL DEFAULT '[]',
    pattern TEXT NOT NULL DEFAULT '',
    material TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    size TEXT NOT NULL DEFAULT '',
    warmth INTEGER NOT NULL DEFAULT 2,
    formality INTEGER NOT NULL DEFAULT 2,
    waterproof INTEGER NOT NULL DEFAULT 0,
    care TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    photos TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'available',
    added TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outfits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'daily',
    items TEXT NOT NULL,
    bring TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '',
    tips TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned',
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outfits_day ON outfits (day);
CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    saved TEXT NOT NULL
);
"""

ITEM_COLUMNS = (
    "id", "name", "category", "kind", "colors", "pattern", "material", "brand", "size",
    "warmth", "formality", "waterproof", "care", "notes", "photos", "status",
)  # fmt: skip
OUTFIT_STATUSES = ("planned", "worn", "skipped")


@dataclass
class Outfit:
    day: str
    items: list[str]
    kind: str = "daily"
    bring: list[str] = field(default_factory=list)
    summary: str = ""
    why: str = ""
    tips: list[str] = field(default_factory=list)
    source: str = ""
    status: str = "planned"
    id: int | None = None


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Closet:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One transaction that holds the write lock from the start, so what it reads can't
        change before it commits. An error rolls it all back. Inside a transaction the caller
        already began, it joins that one and leaves the commit or rollback to the caller."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        with self.conn:
            yield

    # ---- items ---------------------------------------------------------------------------

    def next_id(self, category: str) -> str:
        prefix = CATEGORIES[category]
        rows = self.conn.execute("SELECT id FROM items WHERE id LIKE ?", (f"{prefix}-%",))
        numbers = [
            int(r["id"].split("-", 1)[1]) for r in rows if r["id"].split("-", 1)[1].isdigit()
        ]
        return f"{prefix}-{max(numbers, default=0) + 1:03d}"

    def add(self, fields: dict, photos: list[str] | None = None, commit: bool = True) -> Item:
        """Insert a new item. With commit=False the caller owns the transaction (and should
        have begun it with `BEGIN IMMEDIATE` so the ID can't be taken by another writer)."""
        data = clean_fields(fields)
        item = Item(id=self.next_id(data["category"]), **data)
        item.photos = list(photos or [])
        now = _now()
        values = self._row_values(item)
        self.conn.execute(
            f"INSERT INTO items ({', '.join(ITEM_COLUMNS)}, added, updated) "
            f"VALUES ({', '.join('?' * len(ITEM_COLUMNS))}, ?, ?)",
            (*values, now, now),
        )
        if commit:
            self.conn.commit()
        return item

    def update(self, item_id: str, fields: dict) -> Item:
        with self.transaction():
            return self._update(self.get(item_id), fields)

    def _update(self, item: Item, fields: dict) -> Item:
        data = clean_fields(fields, partial=True)
        if "category" in data and data["category"] != item.category:
            raise ItemError("changing an item's category would change its ID; add it again instead")
        for key, value in data.items():
            setattr(item, key, value)
        if "photos" in fields:
            if not isinstance(fields["photos"], list):
                raise ItemError("photos are added with `outfit add`, not edited")
            item.photos = list(fields["photos"])
        sets = ", ".join(f"{c} = ?" for c in ITEM_COLUMNS[1:])
        self.conn.execute(
            f"UPDATE items SET {sets}, updated = ? WHERE id = ?",
            (*self._row_values(item)[1:], _now(), item.id),
        )
        return item

    def add_note(self, item_id: str, note: str) -> Item:
        note = note.strip()
        with self.transaction():
            item = self.get(item_id)
            notes = f"{item.notes}; {note}" if item.notes else note
            return self._update(item, {"notes": notes})

    def get(self, item_id: str) -> Item:
        row = self.conn.execute(
            "SELECT * FROM items WHERE id = ?", (item_id.strip().upper(),)
        ).fetchone()
        if not row:
            raise ItemError(f"no item {item_id}")
        return self._item(row)

    def items(self, statuses: tuple[str, ...] | None = ("available",)) -> list[Item]:
        if statuses:
            marks = ", ".join("?" * len(statuses))
            rows = self.conn.execute(
                f"SELECT * FROM items WHERE status IN ({marks}) ORDER BY id", statuses
            )
        else:
            rows = self.conn.execute("SELECT * FROM items ORDER BY id")
        return [self._item(r) for r in rows]

    def resolve(self, ref: str) -> Item:
        """An item by exact ID, or by a name fragment that matches exactly one item."""
        ref = ref.strip()
        try:
            return self.get(ref)
        except ItemError:
            pass
        needle = ref.lower()
        matches = [i for i in self.items(None) if needle in i.name.lower()]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ItemError(f"no item matches '{ref}' (use an ID like TOP-001; see `outfit items`)")
        options = ", ".join(i.label() for i in matches[:6])
        raise ItemError(f"'{ref}' matches several items: {options}")

    def set_status(self, item_ids: list[str], status: str) -> int:
        with self.transaction():
            for item_id in item_ids:
                self.update(item_id, {"status": status})
        return len(item_ids)

    def _row_values(self, item: Item) -> tuple:
        d = item.to_dict()
        d["colors"] = json.dumps(item.colors)
        d["photos"] = json.dumps(item.photos)
        d["waterproof"] = int(item.waterproof)
        return tuple(d[c] for c in ITEM_COLUMNS)

    @staticmethod
    def _item(row: sqlite3.Row) -> Item:
        d = {c: row[c] for c in ITEM_COLUMNS}
        d["colors"] = json.loads(d["colors"])
        d["photos"] = json.loads(d["photos"])
        d["waterproof"] = bool(d["waterproof"])
        return Item(**d)

    # ---- outfits -------------------------------------------------------------------------

    def save_outfit(self, outfit: Outfit, replace: bool = True) -> Outfit:
        """Store an outfit; a daily one replaces any other daily outfit for that day."""
        if replace and outfit.kind != "trip":
            self.conn.execute("DELETE FROM outfits WHERE day = ? AND kind != 'trip'", (outfit.day,))
        cur = self.conn.execute(
            "INSERT INTO outfits (day, kind, items, bring, summary, why, tips, source, status, "
            "created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                outfit.day,
                outfit.kind,
                json.dumps(outfit.items),
                json.dumps(outfit.bring),
                outfit.summary,
                outfit.why,
                json.dumps(outfit.tips),
                outfit.source,
                outfit.status,
                _now(),
            ),
        )
        self.conn.commit()
        outfit.id = cur.lastrowid
        return outfit

    def outfit_for(self, day: date | str) -> Outfit | None:
        row = self.conn.execute(
            "SELECT * FROM outfits WHERE day = ? AND kind != 'trip' ORDER BY id DESC LIMIT 1",
            (str(day),),
        ).fetchone()
        return self._outfit(row) if row else None

    def set_outfit_status(self, day: date | str, status: str) -> Outfit:
        if status not in OUTFIT_STATUSES:
            raise ItemError(f"unknown outfit status '{status}'")
        outfit = self.outfit_for(day)
        if not outfit:
            raise ItemError(f"no outfit saved for {day}; run `outfit today` or `outfit wore ID...`")
        self.conn.execute("UPDATE outfits SET status = ? WHERE id = ?", (status, outfit.id))
        self.conn.commit()
        outfit.status = status
        return outfit

    def history(self, before: date, days: int = 21) -> list[Outfit]:
        """Outfits in the `days` before `before`, newest first. Planned outfits count as worn
        unless they were marked skipped."""
        start = before - timedelta(days=days)
        rows = self.conn.execute(
            "SELECT * FROM outfits WHERE day >= ? AND day < ? AND kind != 'trip' "
            "AND status != 'skipped' ORDER BY day DESC, id DESC",
            (start.isoformat(), before.isoformat()),
        )
        return [self._outfit(r) for r in rows]

    @staticmethod
    def _outfit(row: sqlite3.Row) -> Outfit:
        return Outfit(
            id=row["id"],
            day=row["day"],
            kind=row["kind"],
            items=json.loads(row["items"]),
            bring=json.loads(row["bring"]),
            summary=row["summary"],
            why=row["why"],
            tips=json.loads(row["tips"]),
            source=row["source"],
            status=row["status"],
        )

    # ---- cache ---------------------------------------------------------------------------

    def cache_get(self, key: str):
        row = self.conn.execute("SELECT value FROM cache WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def cache_set(self, key: str, value) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO cache (key, value, saved) VALUES (?, ?, ?)",
            (key, json.dumps(value), _now()),
        )
        self.conn.commit()


def last_worn(history: list[Outfit]) -> dict[str, str]:
    """item id -> most recent day it was worn, from history (newest first)."""
    seen: dict[str, str] = {}
    for outfit in history:
        for item_id in outfit.items:
            seen.setdefault(item_id, outfit.day)
    return seen
