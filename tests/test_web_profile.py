"""Offline tests for AI keys from a person's AI profile: the client and its short-lived copies,
how profile keys join the ones saved here, what pages say during an outage, and that keys and
the service's token stay out of logs, pages, files and child processes. The profile service is a
fake `post`; nothing touches the network."""

from __future__ import annotations

import html
import json
import logging
import re
import sys
import threading
import urllib.request
from datetime import UTC, datetime, timedelta
from email.message import Message
from io import BytesIO
from urllib.response import addinfourl

import pytest
from starlette.testclient import TestClient

from outfit_agent import web
from outfit_agent.access import AccessVerifier, Identity, SigningKeys
from outfit_agent.http import FetchError
from outfit_agent.llm import Chain, LLMError, run_command
from outfit_agent.secrets_box import SecretBox, SecretError
from outfit_agent.web_ai import UserCredential, shared_backend, user_chain
from outfit_agent.web_closet import UserCloset
from outfit_agent.web_outfits import NO_KEY_NOTE, Outfits, UserOutfits
from outfit_agent.web_profile import ProfileClient, ProfileUnreachableError, default_post
from outfit_agent.web_store import KeyValidationError, UserStorage, WebStorage
from tests.test_web import FakeCerts, Key, as_user, good_env
from tests.test_web_closet import JPEG, PROPOSAL, FakeProviders
from tests.test_web_outfits import GOOD_ANSWER, WARDROBE, FakeWeather

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORIGIN = "http://testserver"
PAGE = "https://home.example.com/profile"
URL = "http://profiles.example.com:8091"
TOKEN = "profile-service-token-for-tests"
SECRET = "web-profile-test-secret-key-at-least-32-chars"
OPENAI_KEY = "sk-alice-openai-key-saved-in-the-app-123456"
ANTHROPIC_KEY = "sk-ant-profile-anthropic-key-for-tests-1234"
GEMINI_KEY = "AIza-profile-gemini-key-for-tests-123456789"


def connection(provider: str, key: str) -> dict:
    return {"provider": provider, "env": f"{provider.upper()}_API_KEY", "key": key}


class FakeProfiles:
    """Stands in for the profile service: each email's connections, or an outage."""

    def __init__(self, **people: list[dict]):
        self.people = {f"{name}@example.com": found for name, found in people.items()}
        self.calls: list[tuple[str, dict, dict, int]] = []
        self.down = False
        self.reply: tuple[int, bytes] | None = None

    def __call__(self, url: str, data: bytes, headers: dict, timeout: int) -> tuple[int, bytes]:
        body = json.loads(data)
        self.calls.append((url, body, headers, timeout))
        if self.down:
            raise FetchError("TimeoutError")
        if self.reply is not None:
            return self.reply
        found = self.people.get(body["email"], [])
        doc = {"version": 1, "connections": found, "preferred": None}
        return 200, json.dumps(doc).encode()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def pairs(keys) -> list[tuple[str, str]]:
    return [(k.provider, k.api_key) for k in keys]


# ---- the client ----------------------------------------------------------------------------------


def test_client_asks_for_one_person_and_keeps_secrets_out_of_the_url():
    fake = FakeProfiles(alice=[connection("anthropic", ANTHROPIC_KEY)])
    client = ProfileClient(f"{URL}/", TOKEN, post=fake)
    (key,) = client.keys(" Alice@Example.com ")
    assert (key.provider, key.model, key.api_key) == ("anthropic", "", ANTHROPIC_KEY)
    ((url, body, headers, timeout),) = fake.calls
    assert url == f"{URL}/v1/ai" and body == {"email": ALICE} and timeout == 3
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Content-Type"] == "application/json"
    assert TOKEN not in repr(client) and ANTHROPIC_KEY not in repr(key)


def test_client_keeps_each_persons_copy_for_a_minute():
    fake = FakeProfiles(alice=[connection("anthropic", ANTHROPIC_KEY)])
    clock = Clock()
    client = ProfileClient(URL, TOKEN, post=fake, clock=clock)
    assert len(client.keys(ALICE)) == 1
    assert client.keys(BOB) == []  # never someone else's copy
    clock.now += 59
    client.keys(ALICE)
    assert len(fake.calls) == 2
    clock.now += 2
    fake.people[ALICE] = []
    assert client.keys(ALICE) == []  # disconnected there, gone here


def test_client_uses_a_recent_copy_during_an_outage_then_says_so():
    fake = FakeProfiles(alice=[connection("anthropic", ANTHROPIC_KEY)])
    clock = Clock()
    client = ProfileClient(URL, TOKEN, post=fake, clock=clock)
    client.keys(ALICE)
    fake.down = True
    clock.now += 599
    assert pairs(client.keys(ALICE)) == [("anthropic", ANTHROPIC_KEY)]
    with pytest.raises(ProfileUnreachableError):
        client.keys(BOB)
    clock.now += 2  # the copy's age counts from the last answer, not from its last use
    with pytest.raises(ProfileUnreachableError):
        client.keys(ALICE)


@pytest.mark.parametrize(
    "reply",
    [
        (401, b""),
        (403, b'{"error": {"message": "off"}}'),
        (302, b""),
        (204, b""),
        (503, b""),
        (200, b"not json"),
        (200, b"\xff\xfe"),
        (200, b"[]"),
        (200, b'{"connections": {}}'),
        (200, b"[" * 100_000),
    ],
)
def test_any_unusable_reply_counts_as_unreachable(reply, caplog):
    fake = FakeProfiles()
    fake.reply = reply
    with pytest.raises(ProfileUnreachableError):
        ProfileClient(URL, TOKEN, post=fake).keys(ALICE)
    assert "AI profile" in caplog.text
    assert TOKEN not in caplog.text and ALICE not in caplog.text


def test_malformed_and_repeated_connections_are_ignored():
    fake = FakeProfiles(
        alice=[
            "junk",
            {"provider": "openai"},
            connection("openai", ""),
            connection("openai", "sk-line\r\nbreak"),
            connection("openai", "sk-made-up\u2026wxyz"),
            connection("openai", "sk-made-up-key\u200b"),
            {"provider": 7, "key": "sk-number"},
            connection("gemini", GEMINI_KEY),
            connection("gemini", "AIza-a-second-one"),
        ]
    )
    assert pairs(ProfileClient(URL, TOKEN, post=fake).keys(ALICE)) == [("gemini", GEMINI_KEY)]


def test_transport_posts_over_plain_http_and_stops_at_a_redirect(monkeypatch):
    calls = []

    def redirect(handler, request):
        calls.append((request.full_url, request.get_method(), request.data))
        headers = Message()
        headers["Location"] = "http://elsewhere.example.com/v1/ai"
        response = addinfourl(BytesIO(), headers, request.full_url, 302)
        response.msg = "Found"
        return response

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", redirect)
    assert default_post(f"{URL}/v1/ai", b"{}", {"Authorization": f"Bearer {TOKEN}"}, 3) == (
        302,
        b"",
    )
    assert calls == [(f"{URL}/v1/ai", "POST", b"{}")]


def test_transport_failure_names_only_the_kind_of_error(monkeypatch):
    def refuse(handler, request):
        raise ConnectionRefusedError(f"{request.full_url} {TOKEN}")

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", refuse)
    with pytest.raises(FetchError) as e:
        default_post(f"{URL}/v1/ai", b"{}", {}, 3)
    assert TOKEN not in str(e.value) and "ConnectionRefusedError" in str(e.value)


def test_transport_gives_up_on_a_reply_that_never_finishes(monkeypatch):
    stuck = threading.Event()

    class Trickle(BytesIO):
        """Each read gets something before its own timeout, but the reply takes too long."""

        def read(self, *args):
            stuck.wait(5)
            return super().read(*args)

    def trickle(handler, request):
        response = addinfourl(Trickle(b"{}"), Message(), request.full_url, 200)
        response.msg = "OK"
        return response

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", trickle)
    try:
        with pytest.raises(FetchError, match="TimeoutError"):
            default_post(f"{URL}/v1/ai", b"{}", {}, 0.05)
    finally:
        stuck.set()


# ---- together with the keys saved here -----------------------------------------------------------


def _store(tmp_path, fake: FakeProfiles | None, secret: str = SECRET, **kw) -> UserStorage:
    profile = ProfileClient(URL, TOKEN, post=fake, **kw) if fake else None
    storage = WebStorage(tmp_path / "web-data", SecretBox(secret), profile=profile)
    return storage.for_user(Identity(kind="user", email=ALICE))


def test_saved_keys_come_first_and_the_profile_fills_in_the_rest(tmp_path):
    fake = FakeProfiles(
        alice=[
            connection("anthropic", ANTHROPIC_KEY),
            connection("openai", "sk-profile-openai-key-that-must-lose-12345"),
            connection("mystery", "some-key"),
            connection("gemini", GEMINI_KEY),
        ]
    )
    store = _store(tmp_path, fake)
    store.add_key("openrouter", "sk-or-saved-in-the-app-1234567890", "openai/gpt-x")
    store.add_key("openai", OPENAI_KEY)
    creds = store.credentials()
    assert pairs(creds) == [
        ("openrouter", "sk-or-saved-in-the-app-1234567890"),
        ("openai", OPENAI_KEY),
        ("anthropic", ANTHROPIC_KEY),
        ("gemini", GEMINI_KEY),
    ]
    assert [c.model for c in creds] == ["openai/gpt-x", "", "", ""]  # "" is the default model
    assert not store.profile_down


def test_profile_keys_work_before_anything_is_saved_here(tmp_path):
    store = _store(tmp_path, FakeProfiles(alice=[connection("gemini", GEMINI_KEY)]))
    assert pairs(store.credentials()) == [("gemini", GEMINI_KEY)]
    assert not store.db_path.exists()


def test_an_outage_leaves_the_saved_keys_and_is_not_the_same_as_no_keys(tmp_path):
    fake = FakeProfiles()
    store = _store(tmp_path, fake)
    assert store.credentials() == [] and not store.profile_down
    fake = FakeProfiles()
    fake.down = True
    store = _store(tmp_path, fake)
    assert store.credentials() == [] and store.profile_down
    store.add_key("openai", OPENAI_KEY)
    assert pairs(store.credentials()) == [("openai", OPENAI_KEY)] and store.profile_down


def test_an_unreadable_saved_key_does_not_lose_the_profiles(tmp_path):
    _store(tmp_path, None).add_key("anthropic", "sk-ant-saved-under-another-secret-1234")
    other = "a-different-app-secret-key-of-32-chars-or-more"
    fake = FakeProfiles(alice=[connection("anthropic", ANTHROPIC_KEY)])
    assert pairs(_store(tmp_path, fake, other).credentials()) == [("anthropic", ANTHROPIC_KEY)]
    # With nothing else to use, the caller still hears why, as it does without a profile.
    for nothing in (None, FakeProfiles()):
        with pytest.raises(SecretError):
            _store(tmp_path, nothing, other).credentials()


def test_profile_keys_are_never_written_to_disk(tmp_path):
    store = _store(tmp_path, FakeProfiles(alice=[connection("gemini", GEMINI_KEY)]))
    store.add_key("openai", OPENAI_KEY)
    assert len(store.credentials()) == 2
    for path in tmp_path.rglob("*"):
        assert not path.is_file() or GEMINI_KEY.encode() not in path.read_bytes(), path


# ---- settings ------------------------------------------------------------------------------------


def test_profiles_are_on_only_with_both_settings():
    off = web.load_settings(good_env())
    assert (off.profile_url, off.profile_token, off.warnings) == ("", "", ())
    on = web.load_settings(
        good_env(AI_PROFILE_URL=f" {URL}/ ", AI_PROFILE_TOKEN=TOKEN, AI_PROFILE_PAGE=PAGE)
    )
    assert (on.profile_url, on.profile_token, on.profile_page) == (f"{URL}/", TOKEN, PAGE)
    assert TOKEN not in repr(on)
    for half in ({"AI_PROFILE_URL": URL}, {"AI_PROFILE_TOKEN": TOKEN}):
        settings = web.load_settings(good_env(AI_PROFILE_PAGE=PAGE, **half))
        assert (settings.profile_url, settings.profile_token) == ("", "")
        (warning,) = settings.warnings
        assert "AI_PROFILE_URL" in warning and TOKEN not in warning


@pytest.mark.parametrize("bad", ["profiles:8091", "javascript:alert(1)", "http://", "http://[x"])
@pytest.mark.parametrize("name", ["AI_PROFILE_URL", "AI_PROFILE_PAGE"])
def test_profile_addresses_must_be_web_addresses(name, bad):
    env = good_env(**{"AI_PROFILE_URL": URL, "AI_PROFILE_TOKEN": TOKEN, name: bad})
    with pytest.raises(web.WebConfigError, match=name):
        web.load_settings(env)


@pytest.mark.parametrize("name", ["AI_PROFILE_TOKEN", "SHARED_AI_TOKEN"])
def test_clis_started_by_the_app_never_see_the_token(monkeypatch, tmp_path, name):
    monkeypatch.setenv(name, TOKEN)
    monkeypatch.setenv("PROFILE_TEST_OTHER", "kept")
    show = f"import os; print(os.environ.get('{name}'), os.environ['PROFILE_TEST_OTHER'])"
    _, out, _ = run_command([sys.executable, "-c", show], None, 60, str(tmp_path))
    assert out.split() == ["None", "kept"]


# ---- pages ---------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def rsa_key() -> Key:
    return Key("profile-k1")


@pytest.fixture
def models() -> FakeProviders:
    return FakeProviders(GOOD_ANSWER)


@pytest.fixture
def make_client(tmp_path, rsa_key, models):
    def make(fake: FakeProfiles | None, llm_post=models, **env: str) -> TestClient:
        if fake is not None:
            env = {"AI_PROFILE_URL": URL, "AI_PROFILE_TOKEN": TOKEN, **env}
        data_dir = str(tmp_path / "web-data")
        settings = web.load_settings(
            good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=data_dir, **env), root=tmp_path
        )
        signing = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
        app = web.create_app(
            settings,
            AccessVerifier(settings.access, signing),
            llm_post=llm_post,
            weather_get=FakeWeather(),
            profile_post=fake,
        )
        return TestClient(app, base_url=ORIGIN, follow_redirects=False)

    return make


def _text(page: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())


def _post(client: TestClient, rsa_key: Key, path: str, data: dict | None = None, **kw):
    headers = as_user(rsa_key)
    page = client.get("/history", headers=headers).text
    token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page).group(1)
    return client.post(
        path,
        data={**(data or {}), "csrf_token": token},
        headers={**headers, "Origin": ORIGIN},
        **kw,
    )


def _seed(tmp_path) -> UserStorage:
    store = _store(tmp_path, None)
    for fields in WARDROBE:
        UserCloset(store).add(fields)
    store.save_preferences({"location": "02108", "timezone": "UTC"})
    return store


def test_keys_page_shows_what_comes_from_the_profile(make_client, rsa_key, tmp_path):
    fake = FakeProfiles(
        alice=[connection("anthropic", ANTHROPIC_KEY), connection("gemini", GEMINI_KEY)]
    )
    client = make_client(fake, AI_PROFILE_PAGE=PAGE)
    page = client.get("/keys", headers=as_user(rsa_key)).text
    section = page[page.index('id="profile-keys"') :].split("</section>")[0]
    assert "Anthropic" in section and "Google Gemini" in section
    assert "A key saved here wins" in section and f'href="{PAGE}"' in section
    assert "is used instead" not in section

    _store(tmp_path, None).add_key("gemini", "AIza-saved-in-the-app-1234567890123456")
    page = client.get("/keys", headers=as_user(rsa_key)).text
    assert "Google Gemini : your key saved here is used instead" in _text(page)
    assert "Anthropic : your" not in _text(page)
    bad = _post(client, rsa_key, "/keys", {"provider": "openai", "api_key": ""})
    assert bad.status_code == 422 and 'id="profile-keys"' in bad.text
    for secret in (ANTHROPIC_KEY, GEMINI_KEY, TOKEN):
        assert secret not in page and secret not in bad.text


def test_keys_page_does_not_claim_an_unreadable_key_beats_the_profile(
    make_client, rsa_key, tmp_path
):
    other = "a-different-app-secret-key-of-32-chars-or-more"
    _store(tmp_path, None, other).add_key("gemini", "AIza-saved-under-another-secret-1234")
    client = make_client(FakeProfiles(alice=[connection("gemini", GEMINI_KEY)]))
    page = client.get("/keys", headers=as_user(rsa_key))
    assert page.status_code == 200 and "Unreadable" in page.text
    assert "is used instead" not in page.text


def test_keys_page_tells_an_outage_from_an_empty_profile(make_client, rsa_key):
    fake = FakeProfiles()
    client = make_client(fake)
    page = client.get("/keys", headers=as_user(rsa_key)).text
    assert "Your AI profile has no keys this app can use." in _text(page)
    assert "Open your AI profile" not in page  # no AI_PROFILE_PAGE, no link
    fake.down = True
    page = client.get("/keys", headers=as_user(rsa_key, BOB)).text
    assert "Your AI profile can't be reached right now." in _text(page)


def test_pages_are_unchanged_without_a_profile_service(make_client, rsa_key, tmp_path):
    _seed(tmp_path)
    client = make_client(None, AI_PROFILE_PAGE=PAGE)
    assert "AI profile" not in client.get("/keys", headers=as_user(rsa_key)).text
    assert _post(client, rsa_key, "/today/pick").status_code == 303
    assert NO_KEY_NOTE in _text(client.get("/today", headers=as_user(rsa_key)).text)


def test_a_pick_uses_the_profile_key_with_its_default_model(make_client, rsa_key, tmp_path, models):
    store = _seed(tmp_path)
    client = make_client(FakeProfiles(alice=[connection("anthropic", ANTHROPIC_KEY)]))
    assert _post(client, rsa_key, "/today/pick").status_code == 303
    (call,) = models.calls
    assert ANTHROPIC_KEY in call["headers"].values()
    assert call["body"]["model"] == store.catalog.get("anthropic").default_model


SHOP = {"mode": "in-person", "budget": "200", "stores": "Uniqlo"}


def _trip() -> dict[str, str]:
    start = datetime.now(UTC).date() + timedelta(days=2)
    return {"destination": "02108", "start": start.isoformat(), "end": start.isoformat()}


def _submit(client: TestClient, rsa_key: Key, path: str):
    """Use one AI feature and return the page that shows its result."""
    if path == "/closet/photos":
        res = _post(client, rsa_key, path, files=[("photo", ("a.jpg", JPEG, "image/jpeg"))])
    else:
        form = {"/shop/sessions": SHOP, "/trips": _trip()}.get(path, {})
        res = _post(client, rsa_key, path, form)
        assert res.status_code == 303, _text(res.text)
        res = client.get(res.headers["location"], headers=as_user(rsa_key))
    assert res.status_code == 200
    return res


@pytest.mark.parametrize("path", ["/today/pick", "/shop/sessions", "/trips", "/closet/photos"])
@pytest.mark.parametrize("down", [True, False])
def test_notes_tell_an_outage_from_having_no_key(make_client, rsa_key, tmp_path, path, down):
    _seed(tmp_path)
    fake = FakeProfiles()
    fake.down = down
    client = make_client(fake)
    text = _text(_submit(client, rsa_key, path).text)
    assert ("Your AI profile couldn't be reached, so" in text) is down
    assert ("No AI key this app can use is saved here or in your AI profile" in text) is not down


@pytest.mark.parametrize("path", ["/today/pick", "/shop/sessions", "/trips", "/closet/photos"])
@pytest.mark.parametrize("down", [True, False])
def test_notes_mention_an_outage_when_the_saved_key_fails(
    make_client, rsa_key, tmp_path, path, down
):
    def out_of_credit(*args: object, **kw: object) -> bytes:
        raise FetchError("HTTP 402")

    _seed(tmp_path).add_key("openai", OPENAI_KEY)
    fake = FakeProfiles()
    fake.down = down
    client = make_client(fake, llm_post=out_of_credit)
    text = _text(_submit(client, rsa_key, path).text)
    assert "AI provider" in text or "Your AI keys didn't give a usable answer" in text
    assert ("Your AI profile couldn't be reached, so only the keys saved" in text) is down


@pytest.mark.parametrize("path", ["/today/pick", "/shop/sessions", "/trips", "/closet/photos"])
@pytest.mark.parametrize("down", [True, False])
def test_an_outage_never_falls_back_to_the_owners_shared_ai(
    make_client, rsa_key, tmp_path, monkeypatch, path, down
):
    monkeypatch.setenv("SHARED_AI_URL", "http://ai-gateway:8090/v1")
    monkeypatch.setenv("SHARED_AI_TOKEN", "app-token")
    asked = []

    def gateway(url: str, *args: object, headers: dict, **kw: object) -> bytes:
        asked.append((url, headers["X-Shared-AI-User"]))
        return b"{}"

    _seed(tmp_path)
    fake = FakeProfiles()
    fake.down = down
    text = _text(_submit(make_client(fake, llm_post=gateway), rsa_key, path).text)
    assert ("Your AI profile couldn't be reached, so" in text) is down
    if down:
        assert asked == []
    else:
        assert {who for _, who in asked} == {ALICE}
        assert any(url.endswith("/chat/completions") for url, _ in asked)


def test_a_find_mentions_an_outage_when_the_saved_key_fails(make_client, rsa_key, tmp_path):
    def out_of_credit(*args: object, **kw: object) -> bytes:
        raise FetchError("HTTP 402")

    _seed(tmp_path).add_key("openai", OPENAI_KEY)
    fake = FakeProfiles()
    client = make_client(fake, llm_post=out_of_credit)
    session = _post(client, rsa_key, "/shop/sessions", SHOP).headers["location"].split("?")[0]
    fake.down = True
    client = make_client(fake, llm_post=out_of_credit)  # no copy of the profile in memory
    found = _post(client, rsa_key, f"{session}/finds", {"find": "Navy chinos", "price": "40"})
    assert found.status_code == 303, _text(found.text)
    page = client.get(found.headers["location"], headers=as_user(rsa_key)).text
    assert "Your AI profile couldn't be reached, so only the keys saved" in _text(page)


def test_a_photo_is_read_with_the_profile_key(make_client, rsa_key, tmp_path, models):
    fake = FakeProfiles(alice=[connection("gemini", GEMINI_KEY)])
    client = make_client(fake)
    res = _post(client, rsa_key, "/closet/photos", files=[("photo", ("a.jpg", JPEG, "image/jpeg"))])
    assert res.status_code == 200
    assert models.calls and GEMINI_KEY in models.calls[0]["headers"].values()


# ---- the morning pick ----------------------------------------------------------------------------


def _outfits(tmp_path, fake: FakeProfiles, models, wx) -> UserOutfits:
    """A fresh service each time, as after a restart: no copy of the profile in memory."""
    profile = ProfileClient(URL, TOKEN, post=fake)
    storage = WebStorage(tmp_path / "web-data", SecretBox(SECRET), profile=profile)
    service = Outfits(storage, storage.catalog, weather_get=wx, llm_post=models)
    return service.for_user(Identity(kind="user", email=ALICE))


NOON = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)


def test_a_morning_pick_waits_for_a_brief_outage(tmp_path, models):
    _seed(tmp_path)
    fake, wx = FakeProfiles(alice=[connection("anthropic", ANTHROPIC_KEY)]), FakeWeather()
    fake.down = True
    for _ in range(2):  # each scheduler pass asks again, without other requests
        assert _outfits(tmp_path, fake, models, wx).ensure_morning(NOON) is None
    outfits = _outfits(tmp_path, fake, models, wx)
    assert outfits.for_day(NOON.date()) is None and wx.urls == []
    assert outfits.morning_due(NOON) == NOON.date()
    fake.down = False
    entry = outfits.ensure_morning(NOON)
    assert entry is not None and entry.origin == "morning" and entry.outfit.source != "rules"
    assert len(models.calls) == 1


def test_a_morning_pick_stops_waiting_during_a_long_outage(tmp_path, models):
    _seed(tmp_path)
    fake = FakeProfiles()
    fake.down = True
    outfits = _outfits(tmp_path, fake, models, FakeWeather())
    began = []
    for minutes in (0, 29, 31):
        ago = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        with outfits._db() as closet:
            closet.conn.execute("UPDATE web_morning_runs SET created = ?", (ago,))
            closet.conn.commit()
        began.append(outfits.ensure_morning(NOON))
    assert began[:2] == [None, None]
    assert began[2] is not None and began[2].outfit.source == "rules"
    assert "Your AI profile couldn't be reached" in began[2].note


def test_a_morning_pick_does_not_wait_when_a_saved_key_will_do(tmp_path, models):
    _seed(tmp_path).add_key("openai", OPENAI_KEY)
    fake = FakeProfiles()
    fake.down = True
    entry = _outfits(tmp_path, fake, models, FakeWeather()).ensure_morning(NOON)
    assert entry is not None and entry.outfit.source != "rules"


def test_today_says_the_morning_pick_is_waiting(make_client, rsa_key, tmp_path):
    _seed(tmp_path).save_preferences({"morning_time": "00:00"})
    fake = FakeProfiles()
    fake.down = True
    page = _text(make_client(fake).get("/today", headers=as_user(rsa_key)).text)
    assert "Your AI profile can't be reached right now, so your morning pick is waiting" in page
    assert "Pick today's outfit" in page


def test_today_does_not_blame_an_outage_when_nothing_suits(make_client, rsa_key, tmp_path):
    store = _store(tmp_path, None)
    parka = {"name": "Down parka", "category": "outerwear", "warmth": "5", "formality": "2"}
    UserCloset(store).add({**parka, "colors": "black"})
    store.save_preferences({"timezone": "UTC", "morning_time": "00:00"})
    store.add_key("openai", OPENAI_KEY)
    fake = FakeProfiles()
    fake.down = True
    client = make_client(fake)
    page = _text(client.get("/today", headers=as_user(rsa_key)).text)
    assert "No outfit picked yet today." in page and "morning pick is waiting" not in page
    picked = _post(client, rsa_key, "/today/pick")
    assert picked.status_code == 422 and "morning pick is waiting" not in _text(picked.text)


# ---- logs ----------------------------------------------------------------------------------------


def test_profile_keys_and_the_token_are_redacted_from_logs(make_client, rsa_key, tmp_path, caplog):
    _seed(tmp_path)
    key = "opaque-profile-key-without-a-known-prefix"
    leaky = logging.getLogger("outfit_agent.web_profile")

    def logging_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        leaky.warning("calling with %s and %s", headers, TOKEN)
        return FakeProviders(GOOD_ANSWER)(url, data, headers, **kw)

    client = make_client(FakeProfiles(alice=[connection("openai", key)]), llm_post=logging_post)
    assert _post(client, rsa_key, "/today/pick").status_code == 303
    assert "calling with" in caplog.text and "[REDACTED]" in caplog.text
    assert key not in caplog.text and TOKEN not in caplog.text


# ---- the owner's plans ---------------------------------------------------------------------------

PLANS_TOKEN = "plans.eyJzdWIiOiJvd25lciIsImV4cCI6MX0." + "0a" * 32
PLANS_CHAT = "http://ai-plans:8092/v1/chat/completions"


def plans(key: str = PLANS_TOKEN, env: str = "AI_PLANS_KEY") -> dict:
    return {"provider": "plans", "env": env, "key": key}


class FakePlans(FakeProviders):
    """ai-plans' and the shared AI gateway's OpenAI-compatible chat APIs next to the other
    providers. Like ai-plans when no signed-in plan can read images, it can refuse photos with a
    400."""

    def __init__(self, answer: object = GOOD_ANSWER, *, refuse_images: bool = False):
        super().__init__(answer)
        self.refuse_images = refuse_images

    def __call__(self, url: str, data: bytes | None = None, headers=None, **kw: object) -> bytes:
        headers = headers or {}
        if not url.endswith(("/chat/completions", "/models")):
            return super().__call__(url, data, headers, **kw)
        body = json.loads(data) if data else {}
        self.calls.append({"url": url, "headers": headers, "body": body})
        if url.endswith("/models"):
            return b'{"data": []}'
        parts = body["messages"][0]["content"]
        if self.refuse_images and "ai-plans" in url:
            if any(p["type"] == "image_url" for p in parts):
                raise FetchError("HTTP 400 from ai-plans")
        text = self.answer if isinstance(self.answer, str) else json.dumps(self.answer)
        return json.dumps({"choices": [{"message": {"content": text}}]}).encode()

    def plans_calls(self) -> list[dict]:
        return [c for c in self.calls if "ai-plans" in c["url"]]


@pytest.fixture
def no_plans_url(monkeypatch):
    monkeypatch.delenv("AI_PLANS_URL", raising=False)


def test_a_well_formed_plans_token_is_kept_in_the_profiles_order():
    fake = FakeProfiles(alice=[plans(), connection("gemini", GEMINI_KEY)])
    keys = ProfileClient(URL, TOKEN, post=fake).keys(ALICE)
    assert pairs(keys) == [("plans", PLANS_TOKEN), ("gemini", GEMINI_KEY)]
    assert PLANS_TOKEN not in repr(keys)


@pytest.mark.parametrize(
    "entry",
    [
        plans("plans.short." + "0a" * 32),  # too short a middle
        plans(PLANS_TOKEN.upper()),  # hex digits are lowercase
        plans(PLANS_TOKEN[:-1]),  # 63 hex digits
        plans(PLANS_TOKEN + "0"),  # 65
        plans(PLANS_TOKEN.replace("eyJ", "e+J")),  # not base64url
        plans("sk-ant-profile-anthropic-key-for-tests-1234"),  # another provider's key
        plans(PLANS_TOKEN + "\n"),
        plans(env="OPENAI_API_KEY"),
        {"provider": "plans", "key": PLANS_TOKEN},  # no env
    ],
)
def test_a_malformed_plans_entry_is_dropped(entry):
    fake = FakeProfiles(alice=[entry, connection("gemini", GEMINI_KEY)])
    assert pairs(ProfileClient(URL, TOKEN, post=fake).keys(ALICE)) == [("gemini", GEMINI_KEY)]


def test_the_plans_token_joins_the_profile_keys_and_is_never_saved(tmp_path):
    store = _store(tmp_path, FakeProfiles(alice=[plans(), connection("gemini", GEMINI_KEY)]))
    store.add_key("openai", OPENAI_KEY)
    assert pairs(store.credentials()) == [
        ("openai", OPENAI_KEY),
        ("plans", PLANS_TOKEN),
        ("gemini", GEMINI_KEY),
    ]
    with pytest.raises(KeyValidationError):
        store.add_key("plans", PLANS_TOKEN)
    assert PLANS_TOKEN.encode() not in store.db_path.read_bytes()


def test_a_plans_key_asks_ai_plans_with_the_token_and_model_plans(no_plans_url):
    post = FakePlans("hello")
    chain, skipped = user_chain([UserCredential("plans", "", PLANS_TOKEN)], post=post)
    assert skipped == [] and [b.name for b in chain.backends] == ["plans"]
    assert chain.backends[0].run("hi") == "hello"
    ((call,),) = [post.calls]
    assert call["url"] == PLANS_CHAT
    assert call["headers"]["Authorization"] == f"Bearer {PLANS_TOKEN}"
    assert call["body"]["model"] == "plans"
    assert PLANS_TOKEN not in repr(chain)


def test_ai_plans_url_moves_the_endpoint(monkeypatch):
    monkeypatch.setenv("AI_PLANS_URL", " http://plans.internal:9000/v1/ ")
    post = FakePlans("hello")
    chain, _ = user_chain([UserCredential("plans", "", PLANS_TOKEN)], post=post)
    chain.backends[0].run("hi")
    assert post.calls[0]["url"] == "http://plans.internal:9000/v1/chat/completions"


def test_a_plans_error_never_quotes_the_token(no_plans_url):
    def refused(*args: object, **kw: object) -> bytes:
        raise FetchError("HTTP 401 from ai-plans")

    chain, _ = user_chain([UserCredential("plans", "", PLANS_TOKEN)], post=refused)
    with pytest.raises(LLMError) as error:
        chain.ask_json("hi")
    assert "plans" in str(error.value) and PLANS_TOKEN not in str(error.value)


def test_nothing_uses_ai_plans_without_the_token(no_plans_url, monkeypatch):
    post = FakePlans()
    assert user_chain([], post=post, email=ALICE) == (None, [])
    bad = UserCredential("plans", "", "plans.not-a-token")
    assert user_chain([bad], post=post) == (None, [])
    with pytest.raises(LLMError):
        Chain.parse("plans")  # the CLI's own AI can't name it
    monkeypatch.setenv("SHARED_AI_URL", "http://ai-gateway:8090/v1")
    monkeypatch.setenv("SHARED_AI_TOKEN", "app-token")
    shared = shared_backend(ALICE, post)
    assert shared is not None and "ai-plans" not in shared.url and shared.model != "plans"
    assert post.plans_calls() == []


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setenv("SHARED_AI_URL", "http://ai-gateway:8090/v1")
    monkeypatch.setenv("SHARED_AI_TOKEN", "app-token")


def _chats(models: FakePlans, host: str) -> list[dict]:
    return [c for c in models.calls if host in c["url"] and c["url"].endswith("/completions")]


@pytest.mark.parametrize("path", ["/today/pick", "/shop/sessions", "/trips"])
def test_the_owners_plans_come_before_the_shared_ai(
    make_client, rsa_key, tmp_path, gateway, no_plans_url, path
):
    _seed(tmp_path)
    models = FakePlans()
    _submit(make_client(FakeProfiles(alice=[plans()]), llm_post=models), rsa_key, path)
    assert _chats(models, "ai-plans")
    for call in _chats(models, "ai-plans"):
        assert call["url"] == PLANS_CHAT and call["body"]["model"] == "plans"
        assert call["headers"]["Authorization"] == f"Bearer {PLANS_TOKEN}"
    assert _chats(models, "ai-gateway") == []
    for call in models.calls:  # the gateway's access check never carries the token either
        if "ai-gateway" in call["url"]:
            assert PLANS_TOKEN not in json.dumps(call["headers"])


def test_someone_else_never_gets_the_owners_plans(
    make_client, rsa_key, tmp_path, gateway, no_plans_url
):
    storage = WebStorage(tmp_path / "web-data", SecretBox(SECRET))
    store = storage.for_user(Identity(kind="user", email=BOB))
    for fields in WARDROBE:
        UserCloset(store).add(fields)
    store.save_preferences({"location": "02108", "timezone": "UTC"})
    models = FakePlans()
    client = make_client(FakeProfiles(alice=[plans()], bob=[]), llm_post=models)
    client.get("/keys", headers=as_user(rsa_key))  # Alice's token is in memory now
    headers = as_user(rsa_key, BOB)
    page = client.get("/history", headers=headers).text
    csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', page).group(1)
    picked = client.post(
        "/today/pick", data={"csrf_token": csrf}, headers={**headers, "Origin": ORIGIN}
    )
    assert picked.status_code == 303
    assert _chats(models, "ai-plans") == []
    assert [c["headers"]["X-Shared-AI-User"] for c in _chats(models, "ai-gateway")] == [BOB]
    assert PLANS_TOKEN not in json.dumps([c["headers"] for c in models.calls])


def test_a_photo_plans_cant_read_goes_to_the_next_key(make_client, rsa_key, no_plans_url):
    models = FakePlans(PROPOSAL, refuse_images=True)
    fake = FakeProfiles(alice=[plans(), connection("gemini", GEMINI_KEY)])
    res = _submit(make_client(fake, llm_post=models), rsa_key, "/closet/photos")
    assert [c["url"].split("/")[2] for c in models.calls] == [
        "ai-plans:8092",
        "generativelanguage.googleapis.com",
    ]
    image = models.calls[0]["body"]["messages"][0]["content"][1]["image_url"]["url"]
    assert image.startswith("data:image/jpeg;base64,")
    assert "Proposed by your google key" in _text(res.text)


def test_a_photo_only_plans_refuse_is_filled_in_by_hand(make_client, rsa_key, no_plans_url):
    models = FakePlans(PROPOSAL, refuse_images=True)
    res = _submit(
        make_client(FakeProfiles(alice=[plans()]), llm_post=models), rsa_key, "/closet/photos"
    )
    assert len(models.plans_calls()) == 1
    assert "couldn't describe this photo right now, so fill in the details yourself" in _text(
        res.text
    )
    assert PLANS_TOKEN not in res.text


def test_a_morning_pick_uses_the_owners_plans(tmp_path, no_plans_url):
    _seed(tmp_path)
    models = FakePlans()
    entry = _outfits(tmp_path, FakeProfiles(alice=[plans()]), models, FakeWeather()).ensure_morning(
        NOON
    )
    assert entry is not None and entry.outfit.source == "plans"
    assert len(models.plans_calls()) == 1


def test_keys_page_names_the_plans_and_offers_no_way_to_save_them(make_client, rsa_key):
    client = make_client(FakeProfiles(alice=[plans(), connection("gemini", GEMINI_KEY)]))
    page = client.get("/keys", headers=as_user(rsa_key)).text
    section = page[page.index('id="profile-keys"') :].split("</section>")[0]
    assert "Your plans" in _text(section) and "Google Gemini" in section
    assert 'value="plans"' not in page and PLANS_TOKEN not in page
    saved = _post(client, rsa_key, "/keys", {"provider": "plans", "api_key": PLANS_TOKEN})
    assert saved.status_code == 422 and PLANS_TOKEN not in saved.text


def test_a_pick_by_the_plans_says_so(make_client, rsa_key, tmp_path, no_plans_url):
    _seed(tmp_path)
    client = make_client(FakeProfiles(alice=[plans()]), llm_post=FakePlans())
    assert _post(client, rsa_key, "/today/pick").status_code == 303
    page = _text(client.get("/today", headers=as_user(rsa_key)).text)
    assert "Picked by your plans" in page and "plans key" not in page


def test_the_plans_token_is_redacted_from_logs(
    make_client, rsa_key, tmp_path, caplog, no_plans_url
):
    _seed(tmp_path)
    leaky = logging.getLogger("outfit_agent.web_profile")
    models = FakePlans()

    def logging_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        leaky.warning("calling with %s", headers)
        return models(url, data, headers, **kw)

    client = make_client(FakeProfiles(alice=[plans()]), llm_post=logging_post)
    assert _post(client, rsa_key, "/today/pick").status_code == 303
    assert "calling with" in caplog.text and PLANS_TOKEN not in caplog.text
