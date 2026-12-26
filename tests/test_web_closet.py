"""Offline tests for the web closet: manual entry, photo intake with review, edits, notes,
statuses, the laundry reset, and per-user isolation of items and photos. Model calls go to a
fake `post`; nothing touches the network or the user's `data/`."""

from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import struct
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import pytest
from starlette.datastructures import UploadFile
from starlette.testclient import TestClient

from outfit_agent import web, web_closet
from outfit_agent.access import AccessVerifier, Identity, SigningKeys
from outfit_agent.db import Closet
from outfit_agent.http import FetchError
from outfit_agent.items import ItemError
from outfit_agent.secrets_box import SecretBox
from outfit_agent.web_ai import UserCredential, load_catalog, user_chain
from outfit_agent.web_closet import (
    KEY_ERROR_NOTE,
    MAX_PHOTO_BYTES,
    ClosetNotFoundError,
    UploadError,
    UserCloset,
    check_upload,
    sniff_photo,
)
from outfit_agent.web_store import WebStorage
from tests.test_web import FakeCerts, Key, as_user, good_env

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORIGIN = "http://testserver"
SECRET = "web-closet-test-secret-key-at-least-32-chars"
OPENAI_KEY = "sk-alice-openai-key-for-closet-tests-123456"
ANTHROPIC_KEY = "sk-ant-alice-anthropic-key-for-closet-tests-1234"

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 64 + b"\xff\xd9"
WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00/\x00\x00\x00\x10\x07\x10\x11\x11\x88"
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


PNG = _png()

PROPOSAL = {
    "name": "Navy Patagonia fleece",
    "category": "layer",
    "kind": "fleece pullover",
    "colors": ["navy"],
    "material": "100% polyester",
    "brand": "Patagonia",
    "size": "M",
    "warmth": 3,
    "formality": 2,
    "waterproof": False,
    "care": "machine wash cold",
    "notes": "",
    "tag_text": "PATAGONIA M",
    "unsure": ["size"],
    "match_id": None,
}


class FakeProviders:
    """Stands in for `http.request` on model calls: records each call, answers per host."""

    def __init__(self, answer: object = PROPOSAL):
        self.calls: list[dict] = []
        self.answer = answer
        self.fail: set[str] = set()

    def __call__(self, url: str, data: bytes, headers: dict, **_: object) -> bytes:
        body = json.loads(data)
        self.calls.append({"url": url, "headers": headers, "body": body})
        host = url.split("/")[2]
        if host in self.fail:
            raise FetchError(f"HTTP 503 from {host}")
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        if "openai" in host:
            return json.dumps(
                {
                    "status": "completed",
                    "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": text}]}
                    ],
                }
            ).encode()
        if "anthropic" in host:
            return json.dumps(
                {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}
            ).encode()
        return json.dumps(
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}]}
        ).encode()

    def hosts(self) -> list[str]:
        return [c["url"].split("/")[2] for c in self.calls]


@pytest.fixture(scope="module")
def rsa_key() -> Key:
    return Key("closet-k1")


@pytest.fixture
def providers() -> FakeProviders:
    return FakeProviders()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "web-data"


@pytest.fixture
def client(tmp_path: Path, data_dir: Path, rsa_key: Key, providers: FakeProviders) -> TestClient:
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(settings, AccessVerifier(settings.access, keys), llm_post=providers)
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


def _storage(data_dir: Path, email: str = ALICE):
    return WebStorage(data_dir, SecretBox(SECRET)).for_user(Identity(kind="user", email=email))


def _save_key(data_dir: Path, provider: str, api_key: str, email: str = ALICE) -> None:
    _storage(data_dir, email).add_key(provider, api_key)


def _token(client: TestClient, headers: dict, path: str = "/closet/add") -> str:
    page = client.get(path, headers=headers)
    assert page.status_code == 200, page.text
    return re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)


def _post(client: TestClient, headers: dict, path: str, data: dict | None = None, **kw):
    token = _token(client, headers)
    return client.post(
        path,
        data={**(data or {}), "csrf_token": token},
        headers={**headers, "Origin": ORIGIN},
        **kw,
    )


def _add(client: TestClient, headers: dict, **fields) -> str:
    """Add an item by hand; returns its page URL."""
    form = {"name": "Grey tee", "category": "top", "warmth": "2", "formality": "2", **fields}
    res = _post(client, headers, "/closet/items", form)
    assert res.status_code == 303, res.text
    location = res.headers["location"]
    assert re.fullmatch(r"/closet/items/[0-9a-f]{16}\?notice=added", location)
    return location.split("?")[0]


def _upload(client: TestClient, headers: dict, *photos: tuple[str, bytes, str], text: str = ""):
    token = _token(client, headers)
    return client.post(
        "/closet/photos",
        data={"csrf_token": token, "description": text},
        files=[("photo", photo) for photo in photos],
        headers={**headers, "Origin": ORIGIN},
    )


def _pending(page: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r'name="pending" value="([^"]+)"', page)))


# ---- manual entry --------------------------------------------------------------------------------


def test_manual_add_saves_every_field_without_any_key(client, rsa_key, providers, data_dir):
    alice = as_user(rsa_key)
    page = client.get("/closet/add", headers=alice).text
    for name in ("name", "category", "warmth", "formality", "colors", "waterproof", "notes"):
        assert f'name="{name}"' in page
    url = _add(
        client,
        alice,
        name="Olive rain shell",
        category="outerwear",
        warmth="3",
        formality="2",
        colors="olive, black",
        waterproof="yes",
        notes="Packs into its own pocket",
        brand="Arc'teryx",
    )
    detail = client.get(url, headers=alice).text
    assert "Olive rain shell" in detail and "OUT-001" in detail
    assert "Packs into its own pocket" in detail
    assert "olive, black" in detail and "Waterproof" in detail and "Arc&#x27;teryx" in detail
    assert providers.calls == []

    item = Closet(_storage(data_dir).db_path).get("OUT-001")
    assert (item.warmth, item.formality, item.waterproof) == (3, 2, True)
    assert item.colors == ["olive", "black"]
    listing = client.get("/closet", headers=alice).text
    assert "Olive rain shell" in listing and url in listing


def test_manual_add_works_while_the_model_is_down(client, rsa_key, providers, data_dir):
    _save_key(data_dir, "openai", OPENAI_KEY)
    providers.fail.add("api.openai.com")
    alice = as_user(rsa_key)
    _add(client, alice, name="Black jeans", category="bottom")
    assert providers.calls == []
    assert "Black jeans" in client.get("/closet", headers=alice).text


def test_manual_add_rejects_bad_fields_and_keeps_what_was_typed(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    res = _post(client, alice, "/closet/items", {"name": "Mystery", "category": "", "warmth": "3"})
    assert res.status_code == 422
    assert "needs a category" in res.text and 'value="Mystery"' in res.text
    res = _post(client, alice, "/closet/items", {"name": "x" * 121, "category": "top"})
    assert res.status_code == 422 and "120 characters" in res.text
    res = _post(client, alice, "/closet/items", {"name": "Tee", "category": "hat-rack"})
    assert res.status_code == 422 and "unknown category" in res.text
    assert UserCloset(_storage(data_dir)).entries() == []


def test_closet_writes_need_csrf_and_same_origin(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    no_token = client.post(
        "/closet/items",
        data={"name": "Forged", "category": "top"},
        headers={**alice, "Origin": ORIGIN},
    )
    assert no_token.status_code == 403
    token = _token(client, alice)
    cross = client.post(
        "/closet/items",
        data={"name": "Forged", "category": "top", "csrf_token": token},
        headers={**alice, "Origin": "https://evil.example"},
    )
    assert cross.status_code == 403
    upload = client.post(
        "/closet/photos",
        files=[("photo", ("x.jpg", JPEG, "image/jpeg"))],
        headers={**alice, "Origin": ORIGIN},
    )
    assert upload.status_code == 403
    assert UserCloset(_storage(data_dir)).entries() == []


# ---- photo intake --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "data", "mime"),
    [("fleece.jpg", JPEG, "image/jpeg"), ("tag.png", PNG, "image/png"), ("x.webp", WEBP, "")],
)
def test_photo_upload_proposes_then_saves_only_after_review(
    client, rsa_key, providers, data_dir, filename, data, mime
):
    _save_key(data_dir, "openai", OPENAI_KEY)
    alice = as_user(rsa_key)
    res = _upload(client, alice, (filename, data, mime), text="runs a bit large")
    assert res.status_code == 200, res.text
    (call,) = providers.calls
    assert call["headers"]["Authorization"] == f"Bearer {OPENAI_KEY}"
    parts = call["body"]["input"][0]["content"]
    images = [p for p in parts if p["type"] == "input_image"]
    assert len(images) == 1 and images[0]["image_url"].startswith("data:image/")
    assert "runs a bit large" in parts[0]["text"]
    assert "tools" not in call["body"]

    page = res.text
    assert 'value="Navy Patagonia fleece"' in page and "unsure about: size" in page
    assert "Save to closet" in page and "Discard this proposal" in page
    assert OPENAI_KEY not in page
    (pending,) = _pending(page)
    assert client.get(f"/closet/pending/{pending}", headers=alice).status_code == 200
    assert UserCloset(_storage(data_dir)).entries() == []  # nothing saved yet

    form = {"name": "Edited fleece", "category": "layer", "warmth": "4", "formality": "2"}
    saved = _post(client, alice, "/closet/items", {**form, "pending": pending})
    assert saved.status_code == 303
    (entry,) = UserCloset(_storage(data_dir)).entries()
    assert (entry.item.name, entry.item.warmth, entry.item.id) == ("Edited fleece", 4, "LYR-001")
    (photo,) = entry.item.photos
    assert re.fullmatch(r"[0-9a-f]{32}\.(jpg|png|webp)", photo)
    assert client.get(f"/closet/pending/{pending}", headers=alice).status_code == 404
    served = client.get(f"/closet/photos/{photo}", headers=alice)
    assert served.status_code == 200 and served.content == data
    assert served.headers["content-type"].startswith(
        f"image/{photo.rsplit('.', 1)[1]}".replace("jpg", "jpeg")
    )
    assert f"/closet/photos/{photo}" in client.get("/closet", headers=alice).text


def test_intake_follows_the_users_provider_order(client, rsa_key, providers, data_dir):
    _save_key(data_dir, "anthropic", ANTHROPIC_KEY)
    _save_key(data_dir, "openai", OPENAI_KEY)
    providers.fail.add("api.anthropic.com")
    res = _upload(client, as_user(rsa_key), ("a.jpg", JPEG, "image/jpeg"))
    assert res.status_code == 200
    assert providers.hosts() == ["api.anthropic.com", "api.openai.com"]
    assert providers.calls[0]["headers"]["x-api-key"] == ANTHROPIC_KEY
    assert 'value="Navy Patagonia fleece"' in res.text


def test_model_output_is_checked_with_clean_fields(client, rsa_key, data_dir):
    _save_key(data_dir, "openai", OPENAI_KEY)
    bad = FakeProviders({**PROPOSAL, "name": "Sneaky", "category": "spaceship"})
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=data_dir.parent)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(settings, AccessVerifier(settings.access, keys), llm_post=bad)
    test = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    res = _upload(test, as_user(rsa_key), ("a.jpg", JPEG, "image/jpeg"))
    assert res.status_code == 200
    assert len(bad.calls) == 2  # one retry with the error, then manual entry
    assert "Sneaky" not in res.text and "spaceship" not in res.text
    assert "fill in the details yourself" in res.text
    assert len(_pending(res.text)) == 1


def test_a_broken_emoji_in_the_answer_still_shows_the_review(client, rsa_key, providers, data_dir):
    _save_key(data_dir, "openai", OPENAI_KEY)
    broken = {"brand": "Acme\ud83d", "tag_text": "ACME \udc00M", "unsure": ["size\ud83d"]}
    providers.answer = {**PROPOSAL, **broken}
    res = _upload(client, as_user(rsa_key), ("a.jpg", JPEG, "image/jpeg"))
    assert res.status_code == 200
    assert 'value="Acme"' in res.text and "unsure about: size" in res.text


def test_failed_model_falls_back_to_manual_fields_with_the_photo(
    client, rsa_key, providers, data_dir
):
    _save_key(data_dir, "openai", OPENAI_KEY)
    providers.fail.add("api.openai.com")
    alice = as_user(rsa_key)
    res = _upload(client, alice, ("a.jpg", JPEG, "image/jpeg"), text="birthday gift")
    assert res.status_code == 200
    assert "couldn&#x27;t describe this photo" in res.text
    assert 'name="name"' in res.text and 'name="category"' in res.text
    assert "birthday gift" in res.text
    (pending,) = _pending(res.text)
    form = {"name": "Manual raincoat", "category": "outerwear", "warmth": "3", "pending": pending}
    assert _post(client, alice, "/closet/items", form).status_code == 303
    (entry,) = UserCloset(_storage(data_dir)).entries()
    assert entry.item.name == "Manual raincoat" and len(entry.item.photos) == 1


def test_upload_without_keys_never_borrows_and_offers_manual_entry(
    client, rsa_key, providers, data_dir
):
    _save_key(data_dir, "openai", OPENAI_KEY, email=BOB)
    res = _upload(client, as_user(rsa_key), ("a.jpg", JPEG, "image/jpeg"))
    assert res.status_code == 200
    assert providers.calls == []
    assert "No AI provider key" in res.text and 'name="category"' in res.text


def test_upload_with_unreadable_keys_offers_manual_entry(client, rsa_key, providers, data_dir):
    old = WebStorage(data_dir, SecretBox("an-older-app-secret-key-of-32-chars-or-more"))
    old.for_user(Identity(kind="user", email=ALICE)).add_key("anthropic", ANTHROPIC_KEY)
    alice = as_user(rsa_key)
    photo = ("a.jpg", JPEG, "image/jpeg")
    res = _upload(client, alice, photo, text="birthday gift")
    assert res.status_code == 200 and providers.calls == []
    assert html.escape(KEY_ERROR_NOTE) in res.text and "No AI provider key" not in res.text
    assert "birthday gift" in res.text
    (pending,) = _pending(res.text)
    form = {"name": "Manual raincoat", "category": "outerwear", "warmth": "3", "pending": pending}
    assert _post(client, alice, "/closet/items", form).status_code == 303
    (entry,) = UserCloset(_storage(data_dir)).entries()
    assert len(entry.item.photos) == 1

    _save_key(data_dir, "openai", OPENAI_KEY)  # a readable key is still used
    res = _upload(client, alice, photo)
    assert 'value="Navy Patagonia fleece"' in res.text and len(providers.calls) == 1


def test_discarding_a_proposal_removes_the_upload(client, rsa_key, providers, data_dir):
    _save_key(data_dir, "openai", OPENAI_KEY)
    alice = as_user(rsa_key)
    (pending,) = _pending(_upload(client, alice, ("a.jpg", JPEG, "image/jpeg")).text)
    pending_dir = _storage(data_dir).photos_dir / "pending"
    assert (pending_dir / pending).is_file()
    res = _post(client, alice, "/closet/proposal/discard", {"pending": pending})
    assert res.status_code == 303 and res.headers["location"] == "/closet/add?notice=discarded"
    assert not (pending_dir / pending).exists()
    assert UserCloset(_storage(data_dir)).entries() == []
    stale = _post(
        client, alice, "/closet/items", {"name": "Late", "category": "top", "pending": pending}
    )
    assert stale.status_code == 422 and "expired" in stale.text
    assert UserCloset(_storage(data_dir)).entries() == []


def test_an_upload_removes_pending_photos_older_than_a_day(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    photo = ("a.jpg", JPEG, "image/jpeg")
    (old,) = _pending(_upload(client, alice, photo).text)
    (fresh,) = _pending(_upload(client, alice, photo).text)
    pending_dir = _storage(data_dir).photos_dir / "pending"
    for name, hours in ((old, 25), (fresh, 23)):
        then = time.time() - hours * 3600
        os.utime(pending_dir / name, (then, then))

    (new,) = _pending(_upload(client, alice, photo).text)
    assert {path.name for path in pending_dir.iterdir()} == {fresh, new}
    assert client.get(f"/closet/pending/{old}", headers=alice).status_code == 404
    assert client.get(f"/closet/pending/{fresh}", headers=alice).status_code == 200


def test_review_links_to_the_item_a_proposal_matches(client, rsa_key, providers, data_dir):
    _save_key(data_dir, "openai", OPENAI_KEY)
    alice = as_user(rsa_key)
    _add(client, alice, name="Grey hoodie", category="layer")
    owned = _add(client, alice, name="Blue fleece", category="layer")
    photo = ("a.jpg", JPEG, "image/jpeg")
    note = "This may already be in your closet"

    providers.answer = {**PROPOSAL, "match_id": "lyr-002", "match_reason": "same <logo>"}
    page = _upload(client, alice, photo).text
    assert f'{note}: <a href="{owned}">LYR-002</a> (same &lt;logo&gt;).' in page
    assert "Blue fleece" in client.get(owned, headers=alice).text

    providers.answer = {**PROPOSAL, "match_id": "LYR-404"}  # not in this closet
    page = _upload(client, alice, photo).text
    assert 'value="Navy Patagonia fleece"' in page and note not in page


@pytest.mark.parametrize(
    ("filename", "data", "mime"),
    [
        ("IMG_1234.HEIC", HEIC, "image/heic"),
        ("IMG_1235.heic", b"not really an image", "application/octet-stream"),
        ("photo.jpg", HEIC, "image/jpeg"),
    ],
)
def test_heic_is_refused_with_jpeg_guidance(
    client, rsa_key, providers, data_dir, filename, data, mime
):
    _save_key(data_dir, "openai", OPENAI_KEY)
    res = _upload(client, as_user(rsa_key), (filename, data, mime))
    assert res.status_code == 415
    assert "HEIC" in res.text and "JPEG" in res.text and "Most Compatible" in res.text
    assert providers.calls == []
    pending_dir = _storage(data_dir).photos_dir / "pending"
    assert not pending_dir.exists() or not any(pending_dir.iterdir())


def test_other_uploads_are_refused(client, rsa_key):
    alice = as_user(rsa_key)
    gif = _upload(client, alice, ("a.gif", b"GIF89a" + b"\x00" * 20, "image/gif"))
    assert gif.status_code == 415 and "JPEG, PNG or WebP" in gif.text
    many = _upload(client, alice, *[(f"{n}.jpg", JPEG, "image/jpeg") for n in range(4)])
    assert many.status_code == 413


def test_check_upload_and_sniffing():
    assert sniff_photo(JPEG) == ".jpg" and sniff_photo(PNG) == ".png"
    assert sniff_photo(WEBP) == ".webp" and sniff_photo(HEIC) == ".heic"
    assert check_upload([("a.png", "image/jpeg", PNG)]) == [(".png", PNG)]
    with pytest.raises(UploadError) as err:
        check_upload([])
    assert err.value.status == 422
    with pytest.raises(UploadError) as err:
        check_upload([("big.jpg", "image/jpeg", JPEG + b"\x00" * (10 * 1024 * 1024))])
    assert err.value.status == 413


# ---- edits, notes, statuses ----------------------------------------------------------------------


def test_edit_fields_notes_and_statuses(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    url = _add(client, alice, name="Chambray shirt", category="top", notes="Soft")
    other = _add(client, alice, name="Denim jeans", category="bottom")

    edit = {"name": "Chambray work shirt", "warmth": "3", "formality": "3", "size": "L",
            "colors": "blue", "notes": "Wash inside out"}  # fmt: skip
    assert _post(client, alice, url, edit).status_code == 303
    item = UserCloset(_storage(data_dir)).entry(url.rsplit("/", 1)[1]).item
    assert (item.name, item.size, item.warmth, item.notes) == (
        "Chambray work shirt", "L", 3, "Wash inside out"
    )  # fmt: skip
    assert item.waterproof is False and item.category == "top"

    # Category can't change through an edit (it's part of the ID); the field is ignored.
    _post(client, alice, url, {**edit, "category": "dress"})
    assert UserCloset(_storage(data_dir)).entry(url.rsplit("/", 1)[1]).item.id == "TOP-001"

    assert _post(client, alice, f"{url}/note", {"note": "Slightly boxy"}).status_code == 303
    page = client.get(url, headers=alice).text
    assert "Wash inside out; Slightly boxy" in page
    assert _post(client, alice, f"{url}/note", {"note": "  "}).status_code == 422

    for status in ("laundry", "away", "retired", "available", "laundry"):
        assert _post(client, alice, f"{url}/status", {"status": status}).status_code == 303
        assert f'<option value="{status}" selected>' in client.get(url, headers=alice).text
    assert _post(client, alice, f"{url}/status", {"status": "lost"}).status_code == 422
    _post(client, alice, f"{other}/status", {"status": "laundry"})

    closet = client.get("/closet", headers=alice).text
    assert "2 items in the laundry" in closet
    assert "In the laundry (2)" in closet
    filtered = client.get("/closet?status=laundry", headers=alice).text
    assert "Chambray work shirt" in filtered and "Denim jeans" in filtered

    reset = _post(client, alice, "/closet/laundry/reset")
    assert reset.status_code == 303 and reset.headers["location"] == "/closet?reset=2"
    entries = UserCloset(_storage(data_dir)).entries()
    assert {e.item.status for e in entries} == {"available"}
    assert (
        "2 items moved from the laundry"
        in client.get(reset.headers["location"], headers=alice).text
    )


@pytest.mark.parametrize("value", ["\u00b2", "9" * 5000])
def test_odd_reset_counts_show_the_closet_without_a_notice(client, rsa_key, value):
    res = client.get("/closet", params={"reset": value}, headers=as_user(rsa_key))
    assert res.status_code == 200
    assert "moved from the laundry" not in res.text


def test_notes_added_at_the_same_time_cannot_pass_the_limit(data_dir, run_together):
    limit = web_closet.LIMITS["notes"]
    closet = UserCloset(_storage(data_dir))
    ref = closet.add({"name": "Tee", "category": "top", "notes": "x" * (limit - 10)}).ref
    results = run_together(
        lambda: closet.add_note(ref, "12345678"), lambda: closet.add_note(ref, "abcdefgh")
    )
    (refused,) = [r for r in results if isinstance(r, Exception)]
    assert isinstance(refused, ItemError) and "notes are full" in str(refused)
    assert len(closet.entry(ref).item.notes) == limit


def test_laundry_reset_keeps_a_status_set_at_the_same_time(data_dir, monkeypatch):
    closet = UserCloset(_storage(data_dir))
    ref = closet.add({"name": "Tee", "category": "top"}).ref
    closet.set_status(ref, "laundry")
    items = Closet.items
    with ThreadPoolExecutor(1) as pool:
        retiring = []

        def items_then_retire(self, statuses=("available",)):
            found = items(self, statuses)
            retiring.append(pool.submit(closet.set_status, ref, "retired"))
            wait(retiring, timeout=1)  # it either lands now or waits for the reset
            return found

        with monkeypatch.context() as patch:
            patch.setattr(Closet, "items", items_then_retire)
            assert closet.reset_laundry() == 1
        retiring[0].result()
    assert closet.entry(ref).item.status == "retired"


def test_laundry_reset_leaves_away_and_retired_alone(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    away = _add(client, alice, name="Ski jacket", category="outerwear")
    retired = _add(client, alice, name="Old tee", category="top")
    _post(client, alice, f"{away}/status", {"status": "away"})
    _post(client, alice, f"{retired}/status", {"status": "retired"})
    _post(client, alice, "/closet/laundry/reset")
    statuses = {e.item.name: e.item.status for e in UserCloset(_storage(data_dir)).entries()}
    assert statuses == {"Ski jacket": "away", "Old tee": "retired"}


# ---- isolation -----------------------------------------------------------------------------------


def test_users_cannot_reach_each_others_items_or_photos(client, rsa_key, providers, data_dir):
    alice, bob = as_user(rsa_key), as_user(rsa_key, BOB)
    _save_key(data_dir, "openai", OPENAI_KEY)
    up = _upload(client, alice, ("coat.jpg", JPEG, "image/jpeg"))
    (pending,) = _pending(up.text)
    form = {"name": "Alice wool coat", "category": "outerwear", "pending": pending}
    alice_url = _post(client, alice, "/closet/items", form).headers["location"].split("?")[0]
    (alice_entry,) = UserCloset(_storage(data_dir)).entries()
    photo = f"/closet/photos/{alice_entry.item.photos[0]}"
    (alice_pending,) = _pending(_upload(client, alice, ("b.jpg", JPEG, "image/jpeg")).text)

    # Bob's own closet numbers from OUT-001 too; the IDs must not let him reach Alice's item.
    bob_url = _add(client, bob, name="Bob chore coat", category="outerwear")
    assert bob_url != alice_url
    assert "Alice wool coat" not in client.get("/closet", headers=bob).text

    for path in (alice_url, photo, f"/closet/pending/{alice_pending}"):
        res = client.get(path, headers=bob)
        assert res.status_code == 404, path
        assert "Alice" not in res.text
    for suffix, data in (
        ("", {"name": "Pwned", "warmth": "1"}),
        ("/note", {"note": "pwned"}),
        ("/status", {"status": "retired"}),
    ):
        assert _post(client, bob, alice_url + suffix, data).status_code == 404
    stolen = _post(
        client,
        bob,
        "/closet/items",
        {"name": "Stolen", "category": "top", "pending": alice_pending},
    )
    assert stolen.status_code == 422
    _post(client, bob, "/closet/proposal/discard", {"pending": alice_pending})
    assert client.get(f"/closet/pending/{alice_pending}", headers=alice).status_code == 200

    item = UserCloset(_storage(data_dir)).entry(alice_url.rsplit("/", 1)[1]).item
    assert (item.name, item.status, item.notes) == ("Alice wool coat", "available", "")
    assert client.get(photo, headers=alice).status_code == 200

    # Explicitly naming another user is refused, and nothing reaches past Access.
    assert client.get(f"/closet?owner={ALICE}", headers=bob).status_code == 403
    for path in ("/closet", alice_url, photo):
        assert client.get(path).status_code == 403


def test_photo_and_ref_lookups_reject_odd_names(data_dir):
    closet = UserCloset(_storage(data_dir))
    closet.add({"name": "Tee", "category": "top"})
    for name in ("../closet.db", "..%2Fcloset.db", "ABCDEF.jpg", "0" * 32 + ".gif", ""):
        with pytest.raises(ClosetNotFoundError):
            closet.photo_file(name)
        with pytest.raises(ClosetNotFoundError):
            closet.pending_file(name)
    for ref in ("TOP-001", "0" * 16, "../x"):
        with pytest.raises(ClosetNotFoundError):
            closet.entry(ref)


def test_items_added_outside_the_web_get_refs(data_dir):
    storage = _storage(data_dir)
    storage.ensure_dirs()
    cli = Closet(storage.db_path)
    cli.add({"name": "Imported scarf", "category": "accessory"})
    cli.close()
    (entry,) = UserCloset(storage).entries()
    assert entry.item.id == "ACC-001" and re.fullmatch(r"[0-9a-f]{16}", entry.ref)
    assert UserCloset(storage).entry(entry.ref).item.name == "Imported scarf"


def test_failed_save_puts_reviewed_photos_back(data_dir):
    closet = UserCloset(_storage(data_dir))
    (pending,) = closet.stash([(".jpg", JPEG)])
    with pytest.raises(ItemError):
        closet.add({"name": "", "category": "top"}, [pending])
    assert closet.pending_file(pending).is_file()
    assert list(closet.photos_dir.glob("*.jpg")) == []


def test_concurrent_adds_to_one_category_get_distinct_ids(data_dir):
    storage = _storage(data_dir)
    UserCloset(storage).add({"name": "First tee", "category": "top"})
    start = threading.Barrier(8)
    errors: list[BaseException] = []

    def add_some(worker: int) -> None:
        closet = UserCloset(storage)
        start.wait()
        try:
            for n in range(5):
                closet.add({"name": f"Tee {worker}-{n}", "category": "top"})
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=add_some, args=(w,)) for w in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    entries = UserCloset(storage).entries()
    assert len(entries) == 41
    assert {e.item.id for e in entries} == {f"TOP-{n:03d}" for n in range(1, 42)}
    assert len({e.ref for e in entries}) == 41


def test_failed_ref_write_saves_no_item_and_puts_photos_back(data_dir, monkeypatch):
    closet = UserCloset(_storage(data_dir))
    taken = closet.add({"name": "Old tee", "category": "top"}).ref
    (pending,) = closet.stash([(".jpg", JPEG)])
    monkeypatch.setattr(web_closet, "_new_ref", lambda: taken)  # UNIQUE ref clash
    with pytest.raises(sqlite3.IntegrityError):
        closet.add({"name": "New tee", "category": "top"}, [pending])
    assert [e.item.name for e in closet.entries()] == ["Old tee"]
    assert closet.pending_file(pending).is_file()
    assert list(closet.photos_dir.glob("*.jpg")) == []

    monkeypatch.undo()
    entry = closet.add({"name": "New tee", "category": "top"}, [pending])  # the retry works
    assert entry.item.id == "TOP-002"
    assert [e.item.name for e in closet.entries()] == ["Old tee", "New tee"]


def test_saving_one_review_twice_opens_the_same_item(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    (pending,) = _pending(_upload(client, alice, ("a.jpg", JPEG, "image/jpeg")).text)
    form = {"name": "Teal tee", "category": "top", "pending": pending}
    first = _post(client, alice, "/closet/items", form)
    again = _post(client, alice, "/closet/items", form)
    assert (first.status_code, again.status_code) == (303, 303), again.text
    assert again.headers["location"] == first.headers["location"]
    (entry,) = UserCloset(_storage(data_dir)).entries()
    assert entry.item.photos == [pending]
    assert client.get(f"/closet/photos/{pending}", headers=alice).content == JPEG


def test_saving_one_review_twice_at_once_saves_one_item(data_dir, run_together):
    closet = UserCloset(_storage(data_dir))
    names = closet.stash([(".jpg", JPEG), (".png", PNG)])

    def save():
        return closet.add({"name": "Teal tee", "category": "top"}, names)

    first, second = run_together(save, save)
    assert first == second
    assert closet.entries() == [first] and first.item.photos == names
    assert all(closet.photo_file(name).is_file() for name in names)
    assert not any(closet.pending_dir.iterdir())


def test_a_failed_commit_saves_no_item_and_puts_photos_back(data_dir, monkeypatch):
    closet = UserCloset(_storage(data_dir))
    closet.add({"name": "Old tee", "category": "top"})
    names = closet.stash([(".jpg", JPEG), (".png", PNG)])
    real_init = Closet.__init__

    def impatient(self, path):
        real_init(self, path)
        self.conn.execute("PRAGMA busy_timeout = 0")

    monkeypatch.setattr(Closet, "__init__", impatient)
    reader = sqlite3.connect(closet.store.db_path)
    cursor = reader.execute("SELECT id FROM items UNION ALL SELECT 'more'")
    try:
        cursor.fetchone()  # an unfinished read lets a writer start but not commit
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            closet.add({"name": "New tee", "category": "top"}, names)
    finally:
        cursor.close()
        reader.close()
    assert [e.item.name for e in closet.entries()] == ["Old tee"]
    assert all(closet.pending_file(name).is_file() for name in names)
    assert closet.add({"name": "New tee", "category": "top"}, names).item.photos == names


def test_a_photo_discarded_while_it_is_saved_counts_as_expired(data_dir, monkeypatch):
    closet = UserCloset(_storage(data_dir))
    names = closet.stash([(".jpg", JPEG), (".png", PNG)])
    real = UserCloset.pending_file

    def discarded_after_the_check(self, name):
        path = real(self, name)
        if name == names[1]:
            path.unlink()
        return path

    with monkeypatch.context() as patch:
        patch.setattr(UserCloset, "pending_file", discarded_after_the_check)
        with pytest.raises(ClosetNotFoundError):
            closet.add({"name": "Teal tee", "category": "top"}, names)
    assert closet.entries() == []
    assert closet.pending_file(names[0]).is_file()


def test_a_line_break_in_notes_counts_once(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    limit = web_closet.LIMITS["notes"]
    notes = "a\r\n" * (limit // 2 - 1) + "bc"  # what a browser's maxlength allows
    url = _add(client, alice, name="Teal tee", notes=notes)
    form = {"name": "Teal tee", "warmth": "2", "formality": "2"}
    assert _post(client, alice, url, {**form, "notes": notes}).status_code == 303
    res = _post(client, alice, url, {**form, "notes": notes + "d"})
    assert res.status_code == 422 and f"{limit} characters" in res.text


def test_edit_refuses_a_blank_name(client, rsa_key, data_dir):
    alice = as_user(rsa_key)
    url = _add(client, alice, name="Linen shirt", category="top")
    for blank in ("   ", "\t \n"):
        res = _post(client, alice, url, {"name": blank, "warmth": "2", "formality": "2"})
        assert res.status_code == 422 and "needs a name" in res.text
    assert UserCloset(_storage(data_dir)).entry(url.rsplit("/", 1)[1]).item.name == "Linen shirt"
    assert ">Linen shirt</a>" in client.get("/closet", headers=alice).text


def test_photo_lookup_uses_the_index_not_the_whole_closet(data_dir, monkeypatch):
    storage = _storage(data_dir)
    closet = UserCloset(storage)
    names = []
    for n in range(3):
        (pending,) = closet.stash([(".jpg", JPEG)])
        names.append(closet.add({"name": f"Tee {n}", "category": "top"}, [pending]).item.photos[0])

    # A photo on an item written outside `add` is found once by SQL, then indexed.
    storage.ensure_dirs()
    cli = Closet(storage.db_path)
    outside = "f" * 32 + ".png"
    (closet.photos_dir / outside).write_bytes(PNG)
    cli.add({"name": "Imported scarf", "category": "accessory"}, [outside])
    cli.close()

    def no_full_load(*args, **kwargs):
        raise AssertionError("photo lookups must not load the whole closet")

    monkeypatch.setattr(Closet, "items", no_full_load)
    for name in (*names, outside, outside):
        assert closet.photo_file(name).name == name
    with pytest.raises(ClosetNotFoundError):
        closet.photo_file("e" * 32 + ".jpg")
    monkeypatch.undo()

    cli = Closet(storage.db_path)
    indexed = {row["name"] for row in cli.conn.execute("SELECT name FROM web_item_photos")}
    # An index row for a photo its item no longer lists doesn't grant access.
    cli.conn.execute("UPDATE items SET photos = '[]' WHERE id = 'TOP-001'")
    cli.conn.commit()
    cli.close()
    assert indexed == {*names, outside}
    with pytest.raises(ClosetNotFoundError):
        closet.photo_file(names[0])


def test_upload_refuses_extra_photos_before_reading_and_bounds_each_read(
    client, rsa_key, monkeypatch
):
    reads: list[int] = []
    real_read = UploadFile.read

    async def counting_read(self, size: int = -1) -> bytes:
        reads.append(size)
        return await real_read(self, size)

    monkeypatch.setattr(UploadFile, "read", counting_read)
    alice = as_user(rsa_key)
    many = _upload(client, alice, *[(f"{n}.jpg", JPEG, "image/jpeg") for n in range(4)])
    assert many.status_code == 413 and "at most 3 photos" in many.text
    assert reads == []

    big = JPEG + b"\x00" * (MAX_PHOTO_BYTES + 4096)
    res = _upload(client, alice, ("big.jpg", big, "image/jpeg"))
    assert res.status_code == 413 and "over 10 MB" in res.text
    assert reads == [MAX_PHOTO_BYTES + 1]


# ---- the chain ---------------------------------------------------------------------------------


def test_user_chain_uses_only_the_users_keys_in_order(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-key-must-not-be-used-123456789")
    catalog = load_catalog()
    chain, skipped = user_chain(
        [
            UserCredential("copilot", "", "ghu_" + "a" * 30),
            UserCredential("gemini", "gemini-2.5-flash", "AIza" + "b" * 35),
            UserCredential("openai", "", OPENAI_KEY),
        ],
        catalog,
    )
    assert [b.name for b in chain.backends] == ["google", "openai"]
    assert chain.backends[0].model == "gemini-2.5-flash"
    assert chain.backends[1].key == OPENAI_KEY
    assert skipped == ["GitHub Copilot"]
    assert user_chain([], catalog) == (None, [])


def test_keys_used_for_intake_are_redacted_from_logs(client, rsa_key, data_dir, caplog):
    import logging

    _save_key(data_dir, "openai", OPENAI_KEY)
    leaky = logging.getLogger("outfit_agent.web_closet")

    def logging_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        leaky.warning("calling %s with %s", url, headers["Authorization"])
        return FakeProviders()(url, data, headers, **kw)

    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=data_dir.parent)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(settings, AccessVerifier(settings.access, keys), llm_post=logging_post)
    test = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    with caplog.at_level(logging.WARNING, logger="outfit_agent.web_closet"):
        res = _upload(test, as_user(rsa_key), ("a.jpg", JPEG, "image/jpeg"))
    assert res.status_code == 200
    assert "calling https://api.openai.com" in caplog.text
    assert OPENAI_KEY not in caplog.text and "[REDACTED]" in caplog.text
