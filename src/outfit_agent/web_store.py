"""Per-user isolated SQLite records and data directories for `outfit web`.

Each verified user identity gets its own directory under `OUTFIT_WEB_DATA` (default `data/web`):
    users/<sha256_prefix>/
        closet.db
        photos/
        outfits/
        trips/
        shopping/

Every database row is also stamped and queried with `owner = canonical_owner(identity)`, and
every encrypted key is authenticated with `owner` as associated data.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .access import Identity
from .db import SCHEMA as CLOSET_SCHEMA
from .secrets_box import SecretBox, mask_secret
from .web_ai import KeyCheckResult, ProviderCatalog, load_catalog

WEB_SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_keys (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    encrypted_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    last_status TEXT NOT NULL DEFAULT '',
    last_message TEXT NOT NULL DEFAULT '',
    discovered_models TEXT NOT NULL DEFAULT '[]',
    checked_at TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_keys_owner_pos ON provider_keys (owner, position);
"""

KEY_ID_PREFIX = "key_"


class KeyNotFoundError(LookupError):
    """Raised when a key ID does not exist in the current user's scope."""


class KeyValidationError(ValueError):
    """Raised when key form input is invalid."""


class KeyChangedError(RuntimeError):
    """The key or provider changed while its verification request was in flight."""


@dataclass(frozen=True)
class KeyForTest:
    id: str
    provider: str
    encrypted_key: str = field(repr=False)
    plaintext: str = field(repr=False)


@dataclass(frozen=True)
class StoredKey:
    """Safe view of a user's stored provider key; never carries the plaintext secret."""

    id: str
    owner: str
    provider: str
    model: str
    masked_key: str
    position: int
    last_status: str = ""
    last_message: str = ""
    discovered_models: tuple[str, ...] = ()
    checked_at: str = ""
    created: str = ""
    updated: str = ""


def canonical_owner(identity: Identity) -> str:
    """Normalized owner key for a verified user identity."""
    if not identity.is_user:
        raise PermissionError("A verified user email identity is required")
    return f"user:{identity.email.strip().casefold()}"


def user_dir_name(identity: Identity) -> str:
    """Filesystem-safe, opaque directory name scoped to one verified user."""
    owner = canonical_owner(identity)
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()[:32]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _new_key_id() -> str:
    return f"{KEY_ID_PREFIX}{secrets.token_hex(8)}"


def _clean_model(model: str | None) -> str:
    text = (model or "").strip()
    if len(text) > 200:
        raise KeyValidationError("Model name must be 200 characters or fewer.")
    if any(ord(ch) < 32 for ch in text):
        raise KeyValidationError("Model name contains invalid control characters.")
    return text


def _clean_api_key(api_key: str | None) -> str:
    text = (api_key or "").strip()
    if not text:
        raise KeyValidationError("API key is required.")
    if len(text) > 4096:
        raise KeyValidationError("API key is too long.")
    if any(ch in ("\r", "\n", "\x00") for ch in text):
        raise KeyValidationError("API key cannot contain line breaks.")
    return text


@dataclass
class UserStorage:
    """Isolated SQLite store and directories for a single verified user."""

    identity: Identity
    root: Path
    crypto: SecretBox = field(repr=False)
    catalog: ProviderCatalog = field(default_factory=load_catalog, repr=False)

    @property
    def owner(self) -> str:
        return canonical_owner(self.identity)

    @property
    def db_path(self) -> Path:
        return self.root / "closet.db"

    @property
    def photos_dir(self) -> Path:
        return self.root / "photos"

    @property
    def outfits_dir(self) -> Path:
        return self.root / "outfits"

    @property
    def trips_dir(self) -> Path:
        return self.root / "trips"

    @property
    def shopping_dir(self) -> Path:
        return self.root / "shopping"

    def ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in (self.photos_dir, self.outfits_dir, self.trips_dir, self.shopping_dir):
            sub.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        self.ensure_dirs()
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.executescript(CLOSET_SCHEMA)
        conn.executescript(WEB_SCHEMA)
        return conn

    def _aad(self) -> str:
        return f"{self.owner}:provider_key"

    def _row_to_stored(self, row: sqlite3.Row) -> StoredKey:
        plaintext = self.crypto.decrypt(row["encrypted_key"], context=self._aad())
        try:
            models = tuple(str(m) for m in json.loads(row["discovered_models"] or "[]"))
        except (ValueError, TypeError):
            models = ()
        return StoredKey(
            id=row["id"],
            owner=row["owner"],
            provider=row["provider"],
            model=row["model"],
            masked_key=mask_secret(plaintext),
            position=int(row["position"]),
            last_status=row["last_status"],
            last_message=row["last_message"],
            discovered_models=models,
            checked_at=row["checked_at"],
            created=row["created"],
            updated=row["updated"],
        )

    def list_keys(self) -> list[StoredKey]:
        if not self.db_path.is_file():
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
                (self.owner,),
            ).fetchall()
            return [self._row_to_stored(r) for r in rows]
        finally:
            conn.close()

    def get_key(self, key_id: str) -> StoredKey:
        if not key_id or not self.db_path.is_file():
            raise KeyNotFoundError(f"no key {key_id}")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            if row is None:
                raise KeyNotFoundError(f"no key {key_id}")
            return self._row_to_stored(row)
        finally:
            conn.close()

    def decrypt_key(self, key_id: str) -> KeyForTest:
        """Read the provider and the exact encrypted credential being verified together."""
        if not key_id or not self.db_path.is_file():
            raise KeyNotFoundError(f"no key {key_id}")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            if row is None:
                raise KeyNotFoundError(f"no key {key_id}")
            plaintext = self.crypto.decrypt(row["encrypted_key"], context=self._aad())
            return KeyForTest(key_id, row["provider"], row["encrypted_key"], plaintext)
        finally:
            conn.close()

    def add_key(self, provider: str, api_key: str, model: str = "") -> StoredKey:
        try:
            canonical_provider = self.catalog.normalize(provider)
        except ValueError as e:
            raise KeyValidationError(str(e)) from None
        cleaned_key = _clean_api_key(api_key)
        cleaned_model = _clean_model(model)
        encrypted = self.crypto.encrypt(cleaned_key, context=self._aad())
        now = _now()
        key_id = _new_key_id()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT COALESCE(MAX(position), 0) AS max_pos FROM provider_keys WHERE owner = ?",
                (self.owner,),
            ).fetchone()
            next_pos = int(row["max_pos"]) + 1 if row else 1
            conn.execute(
                "INSERT INTO provider_keys "
                "(id, owner, provider, model, encrypted_key, position, created, updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key_id,
                    self.owner,
                    canonical_provider,
                    cleaned_model,
                    encrypted,
                    next_pos,
                    now,
                    now,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            assert saved is not None
            conn.commit()
            return self._row_to_stored(saved)
        finally:
            conn.close()

    def update_key(
        self,
        key_id: str,
        *,
        provider: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        position: int | None = None,
    ) -> StoredKey:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            if row is None:
                raise KeyNotFoundError(f"no key {key_id}")

            new_provider = row["provider"]
            if provider is not None:
                try:
                    new_provider = self.catalog.normalize(provider)
                except ValueError as e:
                    raise KeyValidationError(str(e)) from None

            new_model = row["model"] if model is None else _clean_model(model)
            new_encrypted = row["encrypted_key"]
            last_status = row["last_status"]
            last_message = row["last_message"]
            discovered_models = row["discovered_models"]
            checked_at = row["checked_at"]

            if api_key is not None and api_key.strip():
                cleaned_key = _clean_api_key(api_key)
                new_encrypted = self.crypto.encrypt(cleaned_key, context=self._aad())
                last_status = ""
                last_message = ""
                discovered_models = "[]"
                checked_at = ""
            elif new_provider != row["provider"]:
                last_status = ""
                last_message = ""
                discovered_models = "[]"
                checked_at = ""

            conn.execute(
                "UPDATE provider_keys SET provider = ?, model = ?, encrypted_key = ?, "
                "last_status = ?, last_message = ?, discovered_models = ?, checked_at = ?, "
                "updated = ? WHERE id = ? AND owner = ?",
                (
                    new_provider,
                    new_model,
                    new_encrypted,
                    last_status,
                    last_message,
                    discovered_models,
                    checked_at,
                    _now(),
                    key_id,
                    self.owner,
                ),
            )
            if position is not None:
                self._apply_position(conn, key_id, position)
            updated = conn.execute(
                "SELECT * FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            ).fetchone()
            assert updated is not None
            conn.commit()
            return self._row_to_stored(updated)
        finally:
            conn.close()

    def move_key(
        self,
        key_id: str,
        *,
        direction: str | None = None,
        position: int | None = None,
    ) -> list[StoredKey]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT id FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
                (self.owner,),
            ).fetchall()
            ids = [str(r["id"]) for r in rows]
            if key_id not in ids:
                raise KeyNotFoundError(f"no key {key_id}")
            idx = ids.index(key_id)

            if position is not None:
                target = max(0, min(len(ids) - 1, position - 1))
            elif direction == "up":
                target = max(0, idx - 1)
            elif direction == "down":
                target = min(len(ids) - 1, idx + 1)
            elif direction == "top":
                target = 0
            elif direction == "bottom":
                target = len(ids) - 1
            else:
                raise KeyValidationError("Specify direction (up, down, top, bottom) or position.")

            if target != idx:
                ids.pop(idx)
                ids.insert(target, key_id)
                now = _now()
                for pos, item_id in enumerate(ids, start=1):
                    conn.execute(
                        "UPDATE provider_keys SET position = ?, updated = ? "
                        "WHERE id = ? AND owner = ?",
                        (pos, now, item_id, self.owner),
                    )
            ordered = self._fetch_all(conn)
            conn.commit()
            return ordered
        finally:
            conn.close()

    def delete_key(self, key_id: str) -> None:
        if not key_id or not self.db_path.is_file():
            raise KeyNotFoundError(f"no key {key_id}")
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM provider_keys WHERE id = ? AND owner = ?",
                (key_id, self.owner),
            )
            if cur.rowcount == 0:
                raise KeyNotFoundError(f"no key {key_id}")
            self._renumber(conn)
            conn.commit()
        finally:
            conn.close()

    def record_test_result(self, credential: KeyForTest, result: KeyCheckResult) -> None:
        conn = self._connect()
        try:
            now = _now()
            cur = conn.execute(
                "UPDATE provider_keys SET last_status = ?, last_message = ?, "
                "discovered_models = ?, checked_at = ?, updated = ? WHERE id = ? AND owner = ? "
                "AND provider = ? AND encrypted_key = ?",
                (
                    result.status,
                    result.message,
                    json.dumps(list(result.models)),
                    now,
                    now,
                    credential.id,
                    self.owner,
                    credential.provider,
                    credential.encrypted_key,
                ),
            )
            if cur.rowcount == 0:
                exists = conn.execute(
                    "SELECT 1 FROM provider_keys WHERE id = ? AND owner = ?",
                    (credential.id, self.owner),
                ).fetchone()
                if exists is None:
                    raise KeyNotFoundError(f"no key {credential.id}")
                raise KeyChangedError
            conn.commit()
        finally:
            conn.close()

    def _apply_position(self, conn: sqlite3.Connection, key_id: str, position: int) -> None:
        rows = conn.execute(
            "SELECT id FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
            (self.owner,),
        ).fetchall()
        ids = [str(r["id"]) for r in rows]
        if key_id not in ids:
            raise KeyNotFoundError(f"no key {key_id}")
        target = max(0, min(len(ids) - 1, position - 1))
        ids.remove(key_id)
        ids.insert(target, key_id)
        now = _now()
        for pos, item_id in enumerate(ids, start=1):
            conn.execute(
                "UPDATE provider_keys SET position = ?, updated = ? WHERE id = ? AND owner = ?",
                (pos, now, item_id, self.owner),
            )

    def _renumber(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT id FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
            (self.owner,),
        ).fetchall()
        now = _now()
        for pos, row in enumerate(rows, start=1):
            conn.execute(
                "UPDATE provider_keys SET position = ?, updated = ? WHERE id = ? AND owner = ?",
                (pos, now, row["id"], self.owner),
            )

    def _fetch_all(self, conn: sqlite3.Connection) -> list[StoredKey]:
        rows = conn.execute(
            "SELECT * FROM provider_keys WHERE owner = ? ORDER BY position ASC, created ASC",
            (self.owner,),
        ).fetchall()
        return [self._row_to_stored(r) for r in rows]


class WebStorage:
    """Root storage manager under `OUTFIT_WEB_DATA` producing per-user `UserStorage` scopes."""

    def __init__(
        self,
        base_dir: Path,
        crypto: SecretBox,
        catalog: ProviderCatalog | None = None,
    ):
        self.base_dir = Path(base_dir)
        self.crypto = crypto
        self.catalog = catalog or load_catalog()

    def for_user(self, identity: Identity) -> UserStorage:
        folder = self.base_dir / "users" / user_dir_name(identity)
        return UserStorage(
            identity=identity,
            root=folder,
            crypto=self.crypto,
            catalog=self.catalog,
        )
