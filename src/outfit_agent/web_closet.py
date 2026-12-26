"""A signed-in user's closet in `outfit web`: items, photos, uploads waiting for review, and
photo intake with the user's own model keys.

Items live in the same per-user `closet.db` the CLI schema defines (`db.Closet`), under the
user's own folder from `web_store.UserStorage`. Two things keep one user's URLs from ever naming
another user's data, even though both closets number items TOP-001, TOP-002, ...:

- every item gets a random `ref` (16 hex characters) that its pages are addressed by, and
- every saved photo gets a random file name (32 hex characters plus its type's extension).

A lookup by ref or photo name only ever reads the requesting user's own database and folder,
so another user's ref or photo is simply not found (404).

Uploads are checked by their first bytes (JPEG, PNG or WebP; HEIC gets conversion help), kept
in `photos/pending/` while the user reviews the proposal, and moved next to the saved photos
only when the user saves the item. Every field goes through `items.clean_fields` before it is
stored, whether a person typed it or a model proposed it.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .db import Closet
from .intake import Proposal, propose
from .items import TEXT_FIELDS, Item, ItemError, clean_fields
from .llm import HEIC_HELP, LLMError
from .serve import HEIC_BRANDS
from .web_ai import ProviderCatalog, UserCredential, user_chain
from .web_store import UserStorage

WEB_CLOSET_SCHEMA = """
CREATE TABLE IF NOT EXISTS web_item_refs (
    item_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    ref TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS web_item_photos (
    name TEXT PRIMARY KEY,
    item_id TEXT NOT NULL
);
"""

PHOTO_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
MAX_PHOTOS = 3  # per upload: the item plus a tag or two
MAX_PHOTO_BYTES = 10 * 1024 * 1024
PENDING_SECONDS = 24 * 3600  # an upload nobody saved or discarded is removed after a day
_REF = re.compile(r"[0-9a-f]{16}")
_PHOTO_NAME = re.compile(r"[0-9a-f]{32}\.(?:jpg|png|webp)")
EDITABLE = (*TEXT_FIELDS, "colors", "warmth", "formality", "waterproof")
LIMITS = {"name": 120, "notes": 2000, "note": 500}
DEFAULT_LIMIT = 200
KEY_ERROR_NOTE = (
    "Your saved AI keys can't be read any more, so fill in the details yourself. Replace them "
    "under AI keys to have your photos read for you."
)
UPLOAD_HELP = "Use a JPEG, PNG or WebP photo"


class ClosetNotFoundError(LookupError):
    """No such item or photo in this user's closet."""


class UploadError(ValueError):
    """An upload the closet can't take; `message` tells the user what to do instead."""

    def __init__(self, message: str, status: int = 415):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class ClosetEntry:
    item: Item
    ref: str


@dataclass
class IntakeResult:
    """What the photo intake produced: a checked proposal, or the reason there is none (no key
    saved, or every saved provider failed) so the user fills the fields in by hand."""

    proposal: Proposal | None
    problem: str = ""
    skipped: list[str] = field(default_factory=list)


# ---- uploads -----------------------------------------------------------------------------------


def sniff_photo(data: bytes) -> str | None:
    """`.jpg`, `.png`, `.webp` or `.heic` from the file's first bytes, else None. Names and
    declared types from phones and browsers aren't reliable, so they are not trusted."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:8] == b"ftyp" and data[8:12] in HEIC_BRANDS:
        return ".heic"
    return None


def _looks_heic(filename: str, content_type: str) -> bool:
    name = filename.lower()
    kind = content_type.lower()
    return name.endswith((".heic", ".heif")) or kind in ("image/heic", "image/heif")


def check_photo_count(count: int) -> None:
    """Refuse an upload of too many photos; callers run this before reading any of them."""
    if count > MAX_PHOTOS:
        raise UploadError(f"Upload at most {MAX_PHOTOS} photos at a time.", status=413)


def check_upload(files: Sequence[tuple[str, str, bytes]]) -> list[tuple[str, bytes]]:
    """[(suffix, bytes)] for uploaded `(filename, content_type, data)` parts, or an UploadError
    whose message the user can act on. HEIC is refused with how to get a JPEG instead. Callers
    read at most MAX_PHOTO_BYTES + 1 bytes of each part, which is enough to refuse one too big."""
    chosen = [(name, kind, data) for name, kind, data in files if name or data]
    if not chosen:
        raise UploadError(f"Choose a photo to upload. {UPLOAD_HELP}.", status=422)
    check_photo_count(len(chosen))
    out = []
    for name, kind, data in chosen:
        label = name or "That file"
        if len(data) > MAX_PHOTO_BYTES:
            raise UploadError(
                f"{label} is over {MAX_PHOTO_BYTES // 1024 // 1024} MB; use a smaller photo.",
                status=413,
            )
        suffix = sniff_photo(data)
        if suffix == ".heic" or (suffix is None and _looks_heic(name, kind)):
            raise UploadError(
                f"{label} is a HEIC photo, which can't be read here. Convert it to JPEG "
                f"(or PNG or WebP) and upload that instead: {HEIC_HELP}."
            )
        if suffix is None:
            raise UploadError(f"{label} isn't a photo this page can read. {UPLOAD_HELP}.")
        out.append((suffix, data))
    return out


# ---- the closet ----------------------------------------------------------------------------------


def _new_ref() -> str:
    return secrets.token_hex(8)


def _new_photo_name(suffix: str) -> str:
    return f"{secrets.token_hex(16)}{suffix}"


def _check_lengths(raw: Mapping[str, object]) -> None:
    for key, value in raw.items():
        limit = LIMITS.get(key, DEFAULT_LIMIT)
        # Forms send a line break as CRLF, but the page's maxlength counts it as one character.
        if isinstance(value, str) and len(value.replace("\r\n", "\n")) > limit:
            raise ItemError(f"{key} must be {limit} characters or fewer")


def form_fields(raw: Mapping[str, object]) -> dict:
    """Only the item fields a form may set, with lengths checked; `clean_fields` does the rest."""
    out = {key: raw[key] for key in (*EDITABLE, "category") if key in raw}
    _check_lengths(out)
    return out


class UserCloset:
    """One verified user's closet, photos and pending uploads (see the module docstring)."""

    def __init__(self, store: UserStorage):
        self.store = store

    @property
    def owner(self) -> str:
        return self.store.owner

    @property
    def photos_dir(self) -> Path:
        return self.store.photos_dir

    @property
    def pending_dir(self) -> Path:
        return self.store.photos_dir / "pending"

    @contextmanager
    def _closet(self) -> Iterator[Closet]:
        self.store.ensure_dirs()
        closet = Closet(self.store.db_path)
        try:
            closet.conn.executescript(WEB_CLOSET_SCHEMA)
            yield closet
        finally:
            closet.close()

    def _refs(self, closet: Closet, item_ids: Sequence[str]) -> dict[str, str]:
        """item id -> ref, giving a ref to any item that has none yet (e.g. one the CLI added)."""
        conn = closet.conn
        rows = conn.execute(
            "SELECT item_id, ref FROM web_item_refs WHERE owner = ?", (self.owner,)
        ).fetchall()
        refs = {row["item_id"]: row["ref"] for row in rows}
        missing = [item_id for item_id in item_ids if item_id not in refs]
        if not missing:
            return refs
        for item_id in missing:  # OR IGNORE: a concurrent request may have just given one
            conn.execute(
                "INSERT OR IGNORE INTO web_item_refs (item_id, owner, ref) VALUES (?, ?, ?)",
                (item_id, self.owner, _new_ref()),
            )
        conn.commit()
        return self._refs(closet, item_ids)

    def _item_id(self, closet: Closet, ref: str) -> str:
        if not _REF.fullmatch(ref or ""):
            raise ClosetNotFoundError(ref)
        row = closet.conn.execute(
            "SELECT item_id FROM web_item_refs WHERE ref = ? AND owner = ?", (ref, self.owner)
        ).fetchone()
        if row is None:
            raise ClosetNotFoundError(ref)
        return row["item_id"]

    def entries(self, status: str | None = None) -> list[ClosetEntry]:
        """Every item (or only those with `status`), in ID order."""
        if not self.store.db_path.is_file():
            return []
        with self._closet() as closet:
            items = closet.items((status,) if status else None)
            refs = self._refs(closet, [it.id for it in items])
            return [ClosetEntry(it, refs[it.id]) for it in items]

    def entry(self, ref: str) -> ClosetEntry:
        if not self.store.db_path.is_file():
            raise ClosetNotFoundError(ref)
        with self._closet() as closet:
            item_id = self._item_id(closet, ref)
            try:
                return ClosetEntry(closet.get(item_id), ref)
            except ItemError:
                raise ClosetNotFoundError(ref) from None

    def add(self, raw: Mapping[str, object], pending: Sequence[str] = ()) -> ClosetEntry:
        """Check the fields, then save the item with any reviewed uploads as its photos, which
        keep their pending names. Bad fields or a failed save leave no item and no moved photo
        behind. Saving the same review again returns the item the first save made: the write lock
        is taken before the uploads are looked at, so the two can't both find them waiting."""
        fields = clean_fields(form_fields(raw))
        names = list(dict.fromkeys(pending))
        with self._closet() as closet, closet.transaction():
            saved = self._saved_from(closet, names)
            if saved is not None:
                return saved
            moved: list[tuple[Path, Path]] = []
            try:
                for upload in [self.pending_file(name) for name in names]:
                    target = self.photos_dir / upload.name
                    try:
                        upload.replace(target)
                    except FileNotFoundError:  # discarded since pending_file saw it
                        raise ClosetNotFoundError(upload.name) from None
                    moved.append((upload, target))
                entry = self._insert(closet, fields, names)
                closet.conn.commit()  # here, so a failed commit is undone before the lock goes
            except BaseException:
                for upload, target in moved:
                    target.replace(upload)  # back to pending, so the user can try again
                raise
        return entry

    def _saved_from(self, closet: Closet, names: Sequence[str]) -> ClosetEntry | None:
        """The item an earlier save of these uploads made, if any. Only reads (`_photo_owner`
        and `_refs` may commit, which would let go of the caller's write lock)."""
        for name in names:
            row = closet.conn.execute(
                "SELECT p.item_id, r.ref FROM web_item_photos p "
                "JOIN web_item_refs r ON r.item_id = p.item_id AND r.owner = ? WHERE p.name = ?",
                (self.owner, name),
            ).fetchone()
            if row is not None:
                return ClosetEntry(closet.get(row["item_id"]), row["ref"])
        return None

    def _insert(self, closet: Closet, fields: dict, photos: list[str]) -> ClosetEntry:
        """Write the item, its ref and its photo index. The caller holds the write lock, so two
        adds to the same category can't pick the same ID, and commits or rolls back all three."""
        conn = closet.conn
        item = closet.add(fields, photos, commit=False)
        ref = _new_ref()
        conn.execute(
            "INSERT INTO web_item_refs (item_id, owner, ref) VALUES (?, ?, ?)",
            (item.id, self.owner, ref),
        )
        conn.executemany(
            "INSERT INTO web_item_photos (name, item_id) VALUES (?, ?)",
            [(name, item.id) for name in photos],
        )
        return ClosetEntry(item, ref)

    def update(self, ref: str, raw: Mapping[str, object]) -> ClosetEntry:
        fields = form_fields(raw)
        fields.pop("category", None)  # changing it would change the item's ID
        with self._closet() as closet:
            item_id = self._item_id(closet, ref)
            return ClosetEntry(closet.update(item_id, fields), ref)

    def add_note(self, ref: str, note: str) -> ClosetEntry:
        note = " ".join(str(note or "").split())
        if not note:
            raise ItemError("write a note first")
        _check_lengths({"note": note})
        with self._closet() as closet, closet.transaction():
            item_id = self._item_id(closet, ref)
            current = closet.get(item_id).notes
            if len(current) + len(note) + 2 > LIMITS["notes"]:
                raise ItemError(f"notes are full ({LIMITS['notes']} characters); edit them first")
            return ClosetEntry(closet.add_note(item_id, note), ref)

    def set_status(self, ref: str, status: str) -> ClosetEntry:
        with self._closet() as closet:
            item_id = self._item_id(closet, ref)
            return ClosetEntry(closet.update(item_id, {"status": status}), ref)

    def reset_laundry(self) -> int:
        """Mark every item in the laundry as available again; returns how many."""
        if not self.store.db_path.is_file():
            return 0
        with self._closet() as closet, closet.transaction():
            ids = [it.id for it in closet.items(("laundry",))]
            return closet.set_status(ids, "available")

    # ---- photos ------------------------------------------------------------------------------

    def photo_file(self, name: str) -> Path:
        """A saved photo of one of this user's items."""
        if not _PHOTO_NAME.fullmatch(name or "") or not self.store.db_path.is_file():
            raise ClosetNotFoundError(name)
        with self._closet() as closet:
            owned = self._photo_owner(closet, name) is not None
        path = self.photos_dir / name
        if not owned or not path.is_file():
            raise ClosetNotFoundError(name)
        return path

    @staticmethod
    def _photo_owner(closet: Closet, name: str) -> str | None:
        """The ID of the item that lists photo `name`, via the `web_item_photos` primary key
        (one row per lookup, not a load of the whole closet). A photo the index doesn't know
        yet (an item written by something other than `add`) is searched for in SQL and then
        indexed, so it is only searched for once."""
        conn = closet.conn
        row = conn.execute("SELECT item_id FROM web_item_photos WHERE name = ?", (name,)).fetchone()
        if row is not None:
            listed = conn.execute(
                "SELECT 1 FROM items, json_each(items.photos) "
                "WHERE items.id = ? AND json_each.value = ?",
                (row["item_id"], name),
            ).fetchone()
            return row["item_id"] if listed else None
        row = conn.execute(
            "SELECT items.id FROM items, json_each(items.photos) WHERE json_each.value = ? LIMIT 1",
            (name,),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "INSERT OR IGNORE INTO web_item_photos (name, item_id) VALUES (?, ?)",
            (name, row["id"]),
        )
        conn.commit()
        return row["id"]

    def stash(self, photos: Sequence[tuple[str, bytes]]) -> list[str]:
        """Keep checked uploads while the user reviews them; returns their pending names."""
        self.prune_pending()
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        names = []
        for suffix, data in photos:
            name = _new_photo_name(suffix)
            temporary = self.pending_dir / f".{name}.tmp"
            temporary.write_bytes(data)
            temporary.replace(self.pending_dir / name)
            names.append(name)
        return names

    def pending_file(self, name: str) -> Path:
        path = self.pending_dir / name
        if not _PHOTO_NAME.fullmatch(name or "") or not path.is_file():
            raise ClosetNotFoundError(name)
        return path

    def discard(self, names: Sequence[str]) -> int:
        removed = 0
        for name in names:
            try:
                self.pending_file(name).unlink()
                removed += 1
            except (ClosetNotFoundError, OSError):
                continue
        return removed

    def prune_pending(self, max_age: float = PENDING_SECONDS) -> None:
        if not self.pending_dir.is_dir():
            return
        cutoff = time.time() - max_age
        for path in self.pending_dir.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    # ---- intake ------------------------------------------------------------------------------

    def intake(
        self,
        pending: Sequence[str],
        text: str,
        keys: Sequence[UserCredential],
        catalog: ProviderCatalog,
        post=None,
    ) -> IntakeResult:
        """Ask the user's own providers, in their order, what the uploaded item is. `keys` are
        their credentials, read once by the caller so the ones used are the ones it redacts. The
        answer is checked with `clean_fields` (inside `intake.propose`) before it is shown."""
        chain, skipped = user_chain(keys, catalog, post=post, email=self.store.shared_ai_email)
        if chain is None:
            note = self.store.profile_note(
                "fill in the details yourself", "to have your photos read for you"
            )
            return IntakeResult(
                None,
                note
                or "No AI provider key that can read photos is saved, so fill in the details "
                "yourself (or add a key under AI keys).",
                skipped,
            )
        images = [self.pending_file(name) for name in pending]
        existing = [entry.item for entry in self.entries() if entry.item.status != "retired"]
        try:
            proposal = propose(images, text, existing, chain)
        except (LLMError, ItemError):
            note = (
                "Your AI provider couldn't describe this photo right now, so fill in the "
                "details yourself."
            )
            return IntakeResult(None, " ".join([note, *self.store.outage_notes()]), skipped)
        return IntakeResult(proposal, "", skipped)

    def match_ref(self, item_id: str | None) -> str | None:
        """The ref of an existing item a proposal says it matches, if it is in this closet."""
        if not item_id or not self.store.db_path.is_file():
            return None
        with self._closet() as closet:
            try:
                closet.get(item_id)
            except ItemError:
                return None
            return self._refs(closet, [item_id.strip().upper()]).get(item_id.strip().upper())
