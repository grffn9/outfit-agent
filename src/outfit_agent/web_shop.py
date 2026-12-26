"""Shopping in `outfit web`: in-person sessions (a plan for the stores, then a buy/maybe/skip
verdict for each find, by text or photo, tracked against the budget) and online requests
(product picks with checked links), all per user.

This reuses the CLI's shopping logic in `shop.py`:

- plans come from `shop.plan_shopping`, which checks every model answer with
  `check_plan_answer` (stores, categories, closet IDs, prices within the budget) and falls back
  to the offline rules;
- online product links go through `shop.attach_links` and `links.check_link`, so a link off the
  store's domain is dropped and a dead page (404, 410, "not found" title) is replaced with a
  search on the store's own site, while a live page on the store's domain is kept;
- finds are judged by `shop.judge_find`, which checks the model's answer with `check_verdict`
  against the closet; over what's left of the budget is always a skip.

Each pick's "wear it with" outfit (the pick plus the closet items it pairs with) is checked with
`recommend.check_answer`, so only a coherent outfit is shown as one.

Sessions and finds live in the user's own `closet.db` (tables `web_shop_sessions` and
`web_shop_finds`), and find photos in the user's own `shopping/photos` folder. Both are addressed
by random refs and names, so another user's session or photo URL is simply not found (404).
Only the requesting user's own decrypted keys are used (`web_ai.user_chain`), and they are
redacted from logs while in use.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .access import Identity
from .db import Closet
from .items import Item
from .links import on_domain
from .llm import WEB_BACKENDS
from .recommend import SuggestionError, check_answer
from .secrets_box import SecretRedactingFilter
from .shop import (
    MODES,
    PHOTO_FIND,
    US_MARKET,
    Market,
    Pick,
    ShopError,
    ShopPlan,
    ShopRequest,
    Store,
    Verdict,
    find_store,
    judge_find,
    market_for,
    money,
    parse_money,
    parse_stores,
    parse_wants,
    plan_shopping,
    price_in_text,
)
from .web_ai import ProviderCatalog, UserCredential, user_chain
from .web_store import UserContext, UserStorage, WebStorage

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS web_shop_sessions (
    ref TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    budget INTEGER NOT NULL,
    country TEXT NOT NULL DEFAULT '',
    stores TEXT NOT NULL DEFAULT '[]',
    wants TEXT NOT NULL DEFAULT '',
    style TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT '{}',
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS web_shop_finds (
    ref TEXT PRIMARY KEY,
    session_ref TEXT NOT NULL,
    text TEXT NOT NULL,
    price INTEGER NOT NULL,
    verdict TEXT NOT NULL DEFAULT '{}',
    photo TEXT NOT NULL DEFAULT '',
    bought INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS web_shop_finds_session ON web_shop_finds (session_ref, created);
"""

SHOP_STATUSES = ("available", "laundry", "away")  # what the closet has, as the CLI counts it
MAX_BUDGET = 100_000_00  # cents, times the rate where a dollar is many units (yen, kronor)
MAX_STORES = 12
MAX_STORES_TEXT = 500
MAX_WANTS = 300
MAX_STYLE = 100
MAX_FIND = 300
MAX_SESSIONS = 50  # shown on the shopping page, newest first
_REF = re.compile(r"[0-9a-f]{16}")
_PHOTO_NAME = re.compile(r"[0-9a-f]{32}\.(?:jpg|png|webp)")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
NO_KEY_NOTE = (
    "No personal AI key is saved, so the offline rules made this. Add one under AI keys for "
    "plans and verdicts that know your style."
)
FAILED_NOTE = "Your AI keys didn't give a usable answer, so the offline rules made this."
NO_WEB_NOTE = (
    "Product links need web search, which none of your saved AI keys can do here, so these are "
    "store searches."
)
NO_SUGGEST_NOTE = "You asked for stores only, so these link to store searches."


class ShopInputError(ValueError):
    """Something the user typed can't be used; `field` names the form control."""

    def __init__(self, message: str, field: str = "", status: int = 422):
        super().__init__(message)
        self.message = message
        self.field = field
        self.status = status


class ShopNotFoundError(LookupError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _new_ref() -> str:
    return secrets.token_hex(8)


def _new_photo_name(suffix: str) -> str:
    return f"{secrets.token_hex(16)}{suffix}"


def one_line(value: object, limit: int, name: str, label: str) -> str:
    text = " ".join(_CONTROL.sub(" ", str(value or "")).split())
    if len(text) > limit:
        raise ShopInputError(f"{label} must be {limit} characters or fewer.", name)
    return text


def _too_large(cents: int, market: Market) -> bool:  # for a budget or one find's price
    return cents > MAX_BUDGET * max(1, market.rate)


def parse_budget(value: object, market: Market = US_MARKET) -> int:
    currency = market.currency
    text = str(value or "").strip()
    if not text:
        raise ShopInputError("Enter a budget, like 200.", "budget")
    try:
        cents = parse_money(text, currency)
    except ShopError:
        example = "14950" if currency.whole else f"149{currency.decimal}50"
        raise ShopInputError(
            f"Enter the budget as an amount, like 200 or {example}, not '{text[:40]}'.", "budget"
        ) from None
    if _too_large(cents, market):
        raise ShopInputError("That budget is too large for a shopping trip.", "budget")
    return cents


def parse_price(value: object, find: str, market: Market = US_MARKET) -> int:
    currency = market.currency
    text = str(value or "").strip()
    if text:
        try:
            price = parse_money(text, currency)
        except ShopError:
            raise ShopInputError(
                f"Enter the price as an amount, like {currency.example}, not '{text[:40]}'.",
                "price",
            ) from None
    else:
        price = price_in_text(find, currency)
        if price is None:
            raise ShopInputError("Enter the price on the tag.", "price")
    if _too_large(price, market):
        raise ShopInputError("That price is too large for a shopping trip.", "price")
    return price


# ---- what's stored ---------------------------------------------------------------------------


@dataclass
class Find:
    ref: str
    text: str
    price: int
    verdict: Verdict
    photo: str = ""
    bought: bool = False
    created: str = ""


@dataclass
class Session:
    ref: str
    mode: str
    budget: int
    country: str
    stores: list[str]
    wants: str
    style: str
    plan: ShopPlan
    created: str
    finds: list[Find] = field(default_factory=list)

    @property
    def market(self) -> Market:
        return market_for(self.country) or US_MARKET

    @property
    def spent(self) -> int:
        return sum(f.price for f in self.finds if f.bought)

    @property
    def remaining(self) -> int:
        return self.budget - self.spent

    def money(self, cents: int) -> str:
        return money(cents, self.plan.currency)

    def store(self, name: str) -> Store:
        return find_store(name, self.market)

    def find(self, ref: str) -> Find:
        for f in self.finds:
            if f.ref == ref:
                return f
        raise ShopNotFoundError(ref)


def _plan_json(plan: ShopPlan) -> str:
    return json.dumps(
        {
            "mode": plan.mode,
            "budget": plan.budget,
            "stores": plan.stores,
            "picks": [asdict(p) for p in plan.picks],
            "tips": plan.tips,
            "source": plan.source,
            "warnings": plan.warnings,
        }
    )


def _plan_from(raw: str, market: Market) -> ShopPlan:
    data = json.loads(raw or "{}")
    picks = [
        Pick(
            name=str(p.get("name", "")),
            category=str(p.get("category", "")),
            store=str(p.get("store", "")),
            price=int(p.get("price", 0)),
            why=str(p.get("why", "")),
            pairs_with=[str(i) for i in p.get("pairs_with", [])],
            url=str(p.get("url", "")),
            link=str(p.get("link", "")),
        )
        for p in data.get("picks", [])
        if isinstance(p, dict)
    ]
    return ShopPlan(
        mode=str(data.get("mode", "")),
        budget=int(data.get("budget", 0)),
        stores=[str(s) for s in data.get("stores", [])],
        picks=picks,
        tips=[str(t) for t in data.get("tips", [])],
        source=str(data.get("source", "")),
        warnings=[str(w) for w in data.get("warnings", [])],
        currency=market.currency,
    )


def _verdict_json(verdict: Verdict) -> str:
    return json.dumps(asdict(verdict))


def _verdict_from(raw: str) -> Verdict:
    data = json.loads(raw or "{}")
    return Verdict(
        verdict=str(data.get("verdict", "maybe")),
        reason=str(data.get("reason", "")),
        pairs_with=[str(i) for i in data.get("pairs_with", [])],
        similar=[str(i) for i in data.get("similar", [])],
        source=str(data.get("source", "")),
        warnings=[str(w) for w in data.get("warnings", [])],
    )


def safe_link(pick: Pick, session: Session) -> str:
    """The pick's URL if it is still one the shopping code would show: a product page on the
    pick's store domain, or that store's own search for the pick. Anything else (a stored link
    from an older answer, a hand-edited database) is never rendered."""
    if not pick.url:
        return ""
    store = session.store(pick.store)
    if store.domain and on_domain(pick.url, store.domain):
        return pick.url
    search = store.search_url(pick.name)
    if search and pick.url == search and search.startswith("https://"):
        return pick.url
    return ""


def wear_with(pick: Pick, items: dict[str, Item]) -> list[str]:
    """The closet IDs to wear with the pick when, together with it, they make one outfit as
    `check_answer` judges outfits (every ID in the closet, at most one bottom, pair of shoes,
    outerwear or dress); otherwise [] and the pairings are shown loosely."""
    if not pick.pairs_with:
        return []
    new = Item(id="NEW-PICK", name=pick.name, category=pick.category)
    allowed = {**items, new.id: new}
    try:
        outfit = check_answer({"items": [*pick.pairs_with, new.id]}, allowed, complete=False)
    except SuggestionError:
        return []
    return [i for i in outfit.items if i != new.id]


# ---- one user's shopping ---------------------------------------------------------------------


class UserShopping:
    """One verified user's shopping sessions (see the module docstring)."""

    def __init__(
        self,
        store: UserStorage,
        catalog: ProviderCatalog,
        *,
        llm_post: Callable[..., bytes] | None = None,
        link_check: Callable[[str, str, str], str] | None = None,
        redactor: SecretRedactingFilter | None = None,
    ):
        self.store = store
        self.catalog = catalog
        self.llm_post = llm_post
        self.link_check = link_check
        self.redactor = redactor

    @property
    def owner(self) -> str:
        return self.store.owner

    @property
    def photos_dir(self) -> Path:
        return self.store.shopping_dir / "photos"

    @contextmanager
    def _db(self) -> Iterator[Closet]:
        self.store.ensure_dirs()
        closet = Closet(self.store.db_path)
        try:
            closet.conn.executescript(SCHEMA)
            closet.conn.commit()
            yield closet
        finally:
            closet.close()

    @contextmanager
    def _write(self) -> Iterator[Closet]:
        """One transaction that holds the write lock from the start, so what it reads can't
        change before it commits. An error rolls it all back."""
        with self._db() as closet:
            closet.conn.execute("BEGIN IMMEDIATE")
            with closet.conn:
                yield closet

    def context(self) -> UserContext:
        return self.store.context()

    def items(self) -> list[Item]:
        if not self.store.db_path.is_file():
            return []
        with self._db() as closet:
            return closet.items(SHOP_STATUSES)

    def items_by_id(self) -> dict[str, Item]:
        if not self.store.db_path.is_file():
            return {}
        with self._db() as closet:
            return {it.id: it for it in closet.items(None)}

    def _credentials(self) -> list[UserCredential]:
        try:
            return self.store.credentials()
        except Exception as e:  # a key saved under another APP_SECRET_KEY can't be read
            log.warning("Saved AI keys could not be decrypted (%s); using offline rules", e)
            return []

    def _no_key_note(self) -> str:
        note = self.store.profile_note(
            "the offline rules made this", "for plans and verdicts that know your style"
        )
        return note or NO_KEY_NOTE

    def _chain(self, use: bool = True):
        """(chain or None, the keys to redact, skipped provider labels)."""
        if not use:
            return None, [], []
        keys = self._credentials()
        chain, skipped = user_chain(
            keys, self.catalog, post=self.llm_post, email=self.store.shared_ai_email
        )
        return chain, keys, skipped

    def _guard(self, keys: Sequence[UserCredential]) -> AbstractContextManager:
        if self.redactor is None or not keys:
            return nullcontext()
        return self.redactor.protect(*(k.api_key for k in keys))

    def _request(
        self,
        context: UserContext,
        *,
        mode: str,
        budget: int,
        stores: list[Store],
        wants: str,
        style: str,
        market: Market,
        closet: Closet,
    ) -> ShopRequest:
        day = context.today()
        return ShopRequest(
            mode=mode,
            budget=budget,
            items=closet.items(SHOP_STATUSES),
            day=day,
            stores=stores,
            wants=parse_wants(wants),
            history=closet.history(day),
            profile=context.profile_text(),
            style=style,
            market=market,
        )

    # ---- sessions ----------------------------------------------------------------------------

    def start(self, raw: dict[str, object]) -> Session:
        """Plan a new session from the shopping form and save it. In person, the user names
        the stores; online, the stores are the user's market's (as in the CLI)."""
        mode = str(raw.get("mode") or "in-person").strip().lower()
        if mode not in MODES:
            raise ShopInputError("Choose in-person or online shopping.", "mode")
        context = self.context()
        country = context.country or "US"
        market = market_for(country)
        if market is None:
            market, country = US_MARKET, "US"
        budget = parse_budget(raw.get("budget"), market)
        wants = one_line(raw.get("wants"), MAX_WANTS, "wants", "What you want")
        style = one_line(raw.get("style"), MAX_STYLE, "style", "Style") or context.style
        suggest = True
        if mode == "in-person":
            text = one_line(raw.get("stores"), MAX_STORES_TEXT, "stores", "Stores")
            stores = parse_stores(text, market)
            if not stores:
                raise ShopInputError("Name at least one store, like Uniqlo, J.Crew.", "stores")
            if len(stores) > MAX_STORES:
                raise ShopInputError(f"Name at most {MAX_STORES} stores.", "stores")
        else:
            stores = list(market.stores)
            suggest = str(raw.get("suggest") or "").strip().lower() in ("1", "on", "yes", "true")
        chain, keys, skipped = self._chain(use=suggest)
        notes: list[str] = []
        with self._db() as closet:
            req = self._request(
                context,
                mode=mode,
                budget=budget,
                stores=stores,
                wants=wants,
                style=style,
                market=market,
                closet=closet,
            )
        if mode == "online" and chain is not None:
            if not any(b.name in WEB_BACKENDS for b in chain.backends):
                chain = None
                notes.append(self._no_key_note() if self.store.profile_down else NO_WEB_NOTE)
        with self._guard(keys):
            plan = plan_shopping(req, chain, self.link_check)
        if plan.source == "rules":
            if mode == "online" and not suggest:
                notes.append(NO_SUGGEST_NOTE)
            elif chain is None and not notes:
                notes.append(self._no_key_note())
            elif chain is not None:
                notes += [FAILED_NOTE, *self.store.outage_notes()]
        if skipped:
            notes.append(f"Skipped saved providers that can't be used here: {', '.join(skipped)}.")
        # Keep what helps the user (dead links swapped for searches); model errors stay in logs.
        for warning in plan.warnings:
            if warning.startswith("the page for"):
                notes.append(f"{warning[0].upper()}{warning[1:]}.")
            else:
                log.info("Shopping plan note: %s", warning)
        plan.warnings = notes
        session = Session(
            ref=_new_ref(),
            mode=mode,
            budget=budget,
            country=country,
            stores=[s.name for s in stores],
            wants=wants,
            style=style,
            plan=plan,
            created=_now(),
        )
        with self._db() as closet:
            closet.conn.execute(
                "INSERT INTO web_shop_sessions "
                "(ref, mode, budget, country, stores, wants, style, plan, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session.ref,
                    mode,
                    budget,
                    country,
                    json.dumps(session.stores),
                    wants,
                    style,
                    _plan_json(plan),
                    session.created,
                ),
            )
            closet.conn.commit()
        return session

    @staticmethod
    def _session_from(row: sqlite3.Row) -> Session:
        country = str(row["country"] or "US")
        market = market_for(country) or US_MARKET
        return Session(
            ref=row["ref"],
            mode=row["mode"],
            budget=int(row["budget"]),
            country=country,
            stores=[str(s) for s in json.loads(row["stores"] or "[]")],
            wants=row["wants"],
            style=row["style"],
            plan=_plan_from(row["plan"], market),
            created=row["created"],
        )

    @staticmethod
    def _finds(closet: Closet, ref: str) -> list[Find]:
        rows = closet.conn.execute(
            "SELECT * FROM web_shop_finds WHERE session_ref = ? ORDER BY created, rowid", (ref,)
        ).fetchall()
        return [
            Find(
                ref=r["ref"],
                text=r["text"],
                price=int(r["price"]),
                verdict=_verdict_from(r["verdict"]),
                photo=r["photo"],
                bought=bool(r["bought"]),
                created=r["created"],
            )
            for r in rows
        ]

    def _load(self, closet: Closet, ref: str) -> Session:
        if not _REF.fullmatch(ref or ""):
            raise ShopNotFoundError(ref)
        row = closet.conn.execute(
            "SELECT * FROM web_shop_sessions WHERE ref = ?", (ref,)
        ).fetchone()
        if row is None:
            raise ShopNotFoundError(ref)
        session = self._session_from(row)
        session.finds = self._finds(closet, ref)
        return session

    def session(self, ref: str) -> Session:
        if not _REF.fullmatch(ref or "") or not self.store.db_path.is_file():
            raise ShopNotFoundError(ref)
        with self._db() as closet:
            return self._load(closet, ref)

    def sessions(self, limit: int = MAX_SESSIONS) -> list[Session]:
        if not self.store.db_path.is_file():
            return []
        with self._db() as closet:
            rows = closet.conn.execute(
                "SELECT * FROM web_shop_sessions ORDER BY created DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for row in rows:
                session = self._session_from(row)
                session.finds = self._finds(closet, session.ref)
                out.append(session)
            return out

    def delete(self, ref: str) -> None:
        if not _REF.fullmatch(ref or "") or not self.store.db_path.is_file():
            raise ShopNotFoundError(ref)
        with self._write() as closet:
            session = self._load(closet, ref)
            closet.conn.execute("DELETE FROM web_shop_finds WHERE session_ref = ?", (ref,))
            closet.conn.execute("DELETE FROM web_shop_sessions WHERE ref = ?", (ref,))
        for f in session.finds:
            if f.photo and _PHOTO_NAME.fullmatch(f.photo):
                try:
                    (self.photos_dir / f.photo).unlink(missing_ok=True)
                except OSError as e:  # e.g. open in another request on Windows
                    # Only the kind of error: the full one names the user's own folder.
                    log.warning("A deleted find's photo stays on disk (%s)", type(e).__name__)

    # ---- finds -------------------------------------------------------------------------------

    def judge(
        self,
        ref: str,
        raw: dict[str, object],
        photos: Sequence[tuple[str, bytes]] = (),
    ) -> tuple[Session, Find]:
        """Judge an in-store find (a description and/or a checked photo, and its price)
        against what's left of the session's budget, and save the verdict."""
        session = self.session(ref)
        if session.mode != "in-person":
            raise ShopInputError("Finds are judged in an in-person shopping session.", status=409)
        text = one_line(raw.get("find"), MAX_FIND, "find", "The find")
        if not text and not photos:
            raise ShopInputError("Describe what you found, or add a photo of it.", "find")
        price = parse_price(raw.get("price"), text, session.market)
        if not text:
            text = PHOTO_FIND
        if not photos:
            return self._judge_and_save(session, text, price)
        suffix, data = photos[0]
        photo = self.photos_dir / _new_photo_name(suffix)
        temporary = self.photos_dir / f".{photo.name}.tmp"
        try:
            self.photos_dir.mkdir(parents=True, exist_ok=True)
            temporary.write_bytes(data)
            temporary.replace(photo)
            return self._judge_and_save(session, text, price, photo)
        except BaseException:  # no saved find points at the photo, so nobody could delete it
            temporary.unlink(missing_ok=True)
            photo.unlink(missing_ok=True)
            raise

    def _judge_and_save(
        self, session: Session, text: str, price: int, photo: Path | None = None
    ) -> tuple[Session, Find]:
        context = self.context()
        chain, keys, skipped = self._chain()
        with self._db() as closet:
            req = self._request(
                context,
                mode="in-person",
                budget=session.budget,
                stores=[session.store(name) for name in session.stores],
                wants=session.wants,
                style=session.style,
                market=session.market,
                closet=closet,
            )
        with self._guard(keys):
            verdict = judge_find(
                text, price, session.remaining, req, chain, images=[photo] if photo else None
            )
        notes: list[str] = []
        if verdict.source == "rules":
            if chain is None:
                notes.append(self._no_key_note())
            else:
                notes += [FAILED_NOTE, *self.store.outage_notes()]
        if skipped:
            notes.append(f"Skipped saved providers that can't be used here: {', '.join(skipped)}.")
        for warning in verdict.warnings:
            log.info("Shopping verdict note: %s", warning)
        verdict.warnings = notes
        find = Find(
            ref=_new_ref(),
            text=text,
            price=price,
            verdict=verdict,
            photo=photo.name if photo else "",
            created=_now(),
        )
        with self._write() as closet:
            # The session may have been deleted while the model answered.
            session = self._load(closet, session.ref)
            closet.conn.execute(
                "INSERT INTO web_shop_finds "
                "(ref, session_ref, text, price, verdict, photo, bought, created) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    find.ref,
                    session.ref,
                    text,
                    price,
                    _verdict_json(verdict),
                    find.photo,
                    find.created,
                ),
            )
        session.finds.append(find)
        return session, find

    def set_bought(self, ref: str, find_ref: str, bought: bool = True) -> Session:
        """Record buying a find (taking its price off what's left) or undo that. Buying more
        than is left of the budget is refused."""
        if not _REF.fullmatch(find_ref or ""):
            raise ShopNotFoundError(find_ref)
        with self._write() as closet:
            session = self._load(closet, ref)
            find = session.find(find_ref)
            if bought and not find.bought and find.price > session.remaining:
                raise ShopInputError(
                    f"At {session.money(find.price)} it's over the "
                    f"{session.money(session.remaining)} you have left.",
                    status=409,
                )
            closet.conn.execute(
                "UPDATE web_shop_finds SET bought = ? WHERE ref = ? AND session_ref = ?",
                (1 if bought else 0, find_ref, ref),
            )
            return self._load(closet, ref)

    def photo_file(self, name: str) -> Path:
        """A find photo from one of this user's own sessions."""
        if not _PHOTO_NAME.fullmatch(name or "") or not self.store.db_path.is_file():
            raise ShopNotFoundError(name)
        with self._db() as closet:
            owned = closet.conn.execute(
                "SELECT 1 FROM web_shop_finds WHERE photo = ? LIMIT 1", (name,)
            ).fetchone()
        path = self.photos_dir / name
        if owned is None or not path.is_file():
            raise ShopNotFoundError(name)
        return path


class Shopping:
    """Builds each user's `UserShopping` with the app's catalog, model transport, link checker
    and log redactor."""

    def __init__(
        self,
        storage: WebStorage,
        catalog: ProviderCatalog,
        *,
        llm_post: Callable[..., bytes] | None = None,
        link_check: Callable[[str, str, str], str] | None = None,
        redactor: SecretRedactingFilter | None = None,
    ):
        self.storage = storage
        self.catalog = catalog
        self.llm_post = llm_post
        self.link_check = link_check
        self.redactor = redactor

    def for_user(self, identity: Identity) -> UserShopping:
        return UserShopping(
            self.storage.for_user(identity),
            self.catalog,
            llm_post=self.llm_post,
            link_check=self.link_check,
            redactor=self.redactor,
        )
