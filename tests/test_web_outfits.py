"""Offline tests for web outfits: on-demand picks, re-picks, picks from items with you, the
morning auto-pick, worn/skip logging, history, and per-user isolation. Weather and model calls go
to fakes; nothing touches the network or the user's `data/`."""

from __future__ import annotations

import html
import logging
import re
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from outfit_agent import web
from outfit_agent.access import AccessVerifier, Identity, SigningKeys
from outfit_agent.http import FetchError
from outfit_agent.secrets_box import SecretBox
from outfit_agent.web_closet import UserCloset
from outfit_agent.web_outfits import (
    FAILED_NOTE,
    NO_KEY_NOTE,
    OutfitError,
    Outfits,
    UserOutfits,
    parse_day,
)
from outfit_agent.web_store import WebStorage
from tests.conftest import hourly
from tests.test_web import FakeCerts, Key, as_user, good_env
from tests.test_web_closet import FakeProviders

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORIGIN = "http://testserver"
SECRET = "web-outfits-test-secret-key-at-least-32-chars"
ALICE_KEY = "sk-alice-openai-key-for-outfit-tests-123456"
BOB_KEY = "sk-ant-bob-anthropic-key-for-outfit-tests-9876"

WARDROBE = [
    {"name": "Navy Oxford Shirt", "category": "top", "colors": ["navy"], "formality": 3},
    {"name": "White Poplin Shirt", "category": "top", "colors": ["white"], "formality": 3},
    {"name": "Charcoal Cardigan", "category": "layer", "warmth": 3, "formality": 3},
    {"name": "Khaki Chinos", "category": "bottom", "formality": 3},
    {"name": "Brown Boots", "category": "shoes", "warmth": 3, "formality": 3, "waterproof": True},
]
GOOD_ANSWER = {
    "items": ["TOP-002", "BTM-001", "SHO-001"],
    "bring": [],
    "summary": "Crisp white poplin for a mild day",
    "why": "Light enough for the afternoon.",
    "tips": ["Roll the sleeves after lunch."],
}


class FakeWeather:
    """Stands in for `http.get_json`: a ZIP lookup and a one-day hourly forecast."""

    def __init__(self, temp: float = 64.0):
        self.temp = temp
        self.urls: list[str] = []
        self.fail = False

    def __call__(self, url: str, params: dict | None = None):
        self.urls.append(url)
        if self.fail:
            raise FetchError("HTTP 503 from api.open-meteo.com")
        if "zippopotam" in url:
            return {
                "places": [
                    {
                        "place name": "Boston",
                        "state abbreviation": "MA",
                        "latitude": "42.36",
                        "longitude": "-71.06",
                    }
                ]
            }
        assert params is not None
        return hourly(date.fromisoformat(params["start_date"]), self.temp)


@pytest.fixture(scope="module")
def rsa_key() -> Key:
    return Key("outfits-k1")


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "web-data"


@pytest.fixture
def providers() -> FakeProviders:
    return FakeProviders(GOOD_ANSWER)


@pytest.fixture
def wx() -> FakeWeather:
    return FakeWeather()


@pytest.fixture
def client(tmp_path, data_dir, rsa_key, providers, wx) -> TestClient:
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(
        settings,
        AccessVerifier(settings.access, keys),
        llm_post=providers,
        weather_get=wx,
    )
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


def _storage(data_dir: Path, email: str = ALICE):
    return WebStorage(data_dir, SecretBox(SECRET)).for_user(Identity(kind="user", email=email))


def _outfits(data_dir: Path, email: str = ALICE, **kw) -> UserOutfits:
    service = Outfits(
        WebStorage(data_dir, SecretBox(SECRET)),
        _storage(data_dir, email).catalog,
        weather_get=kw.pop("weather_get", FakeWeather()),
        **kw,
    )
    return service.for_user(Identity(kind="user", email=email))


def _seed(data_dir: Path, email: str = ALICE, **prefs: str) -> None:
    store = _storage(data_dir, email)
    closet = UserCloset(store)
    for fields in WARDROBE:
        closet.add(fields)
    store.save_preferences({"location": "02108", "timezone": "UTC", **prefs})


def _token(client: TestClient, headers: dict, path: str = "/history") -> str:
    """A CSRF token from a page that never makes a morning pick."""
    page = client.get(path, headers=headers)
    assert page.status_code == 200, page.text
    return re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)


def _post(client: TestClient, headers: dict, path: str, data: dict | None = None):
    token = _token(client, headers)
    return client.post(
        path, data={**(data or {}), "csrf_token": token}, headers={**headers, "Origin": ORIGIN}
    )


def _refs(page: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"/outfits/([0-9a-f]{16})", page)))


def _today() -> date:
    return datetime.now(UTC).date()  # the seeded users' timezone is UTC


# ---- on-demand picks -----------------------------------------------------------------------------


def test_pick_without_a_key_uses_offline_rules_and_says_so(client, rsa_key, data_dir, providers):
    _seed(data_dir, morning_time="23:59", units="metric")
    alice = as_user(rsa_key)
    res = _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    assert res.status_code == 303
    assert res.headers["location"].startswith(f"/today?date={_today().isoformat()}")
    page = client.get(res.headers["location"], headers=alice).text
    assert "Navy Oxford Shirt" in page and "Khaki Chinos" in page
    assert html.escape(NO_KEY_NOTE) in page
    assert "°C" in page  # the weather line in the user's units
    assert providers.calls == []  # never borrows a key from anywhere
    saved = _outfits(data_dir).for_day(_today())
    assert saved is not None and saved.outfit.source == "rules" and saved.origin == "pick"


def test_pick_uses_the_users_own_key_preferences_weather_and_history(
    client, rsa_key, data_dir, providers
):
    _seed(
        data_dir,
        units="metric",
        style="smart casual",
        fit="relaxed tailored",
        warmth="runs_cold",
        colors="navy, olive",
        notes="no wool next to skin",
    )
    _storage(data_dir).add_key("openai", ALICE_KEY)
    _outfits(data_dir).log_worn(_today() - timedelta(days=1), ["TOP-001", "BTM-001"])
    alice = as_user(rsa_key)
    res = _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    assert res.status_code == 303
    page = client.get(res.headers["location"], headers=alice).text
    assert "White Poplin Shirt" in page and "Picked by your openai key" in page
    assert len(providers.calls) == 1
    call = providers.calls[0]
    assert ALICE_KEY in str(call["headers"])
    prompt = str(call["body"])
    for expected in (
        "smart casual",
        "relaxed tailored",
        "runs cold",
        "navy, olive",
        "no wool next to skin",
        "Boston, MA",
        "°C",
        "TOP-001, BTM-001",  # yesterday's worn outfit, for variety
    ):
        assert expected in prompt, expected


def test_model_answers_are_checked_against_the_closet(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    _storage(data_dir).add_key("openai", ALICE_KEY)
    providers.answer = {"items": ["TOP-999", "BTM-001", "SHO-001"], "summary": "made up"}
    alice = as_user(rsa_key)
    res = _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    page = client.get(res.headers["location"], headers=alice).text
    assert len(providers.calls) == 2  # one retry after check_answer refused the first answer
    assert "TOP-999" not in page and "made up" not in page
    assert html.escape(FAILED_NOTE) in page
    assert _outfits(data_dir).for_day(_today()).outfit.source == "rules"


def test_model_failure_falls_back_to_offline_rules(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    _storage(data_dir).add_key("openai", ALICE_KEY)
    providers.fail.add("api.openai.com")
    alice = as_user(rsa_key)
    res = _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    assert res.status_code == 303
    page = client.get(res.headers["location"], headers=alice).text
    assert "Navy Oxford Shirt" in page and "offline rules" in page


def test_weather_outage_still_picks_and_says_so(client, rsa_key, data_dir, wx):
    _seed(data_dir)
    wx.fail = True
    alice = as_user(rsa_key)
    res = _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    page = client.get(res.headers["location"], headers=alice).text
    assert "weather forecast was unavailable" in page and "Navy Oxford Shirt" in page


def test_repick_moves_off_the_last_top_and_refuses_a_worn_day(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    day = _today().isoformat()
    _post(client, alice, "/today/pick", {"date": day})
    first = _outfits(data_dir).for_day(_today())
    assert "TOP-001" in first.outfit.items
    res = _post(client, alice, "/today/pick", {"date": day, "again": "1"})
    assert res.status_code == 303 and "notice=repicked" in res.headers["location"]
    second = _outfits(data_dir).for_day(_today())
    assert "TOP-002" in second.outfit.items and second.origin == "repick"
    assert len(_outfits(data_dir).history()) == 1  # replaced, not duplicated

    _post(client, alice, f"/outfits/{second.ref}/wore", {"next": "today"})
    refused = _post(client, alice, "/today/pick", {"date": day, "again": "1"})
    assert refused.status_code == 409 and "already logged as worn" in refused.text
    assert _outfits(data_dir).for_day(_today()).status == "worn"


def test_pick_days_are_limited(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    past = _post(client, alice, "/today/pick", {"date": "2020-01-01"})
    assert past.status_code == 422 and "has passed" in past.text
    far = (_today() + timedelta(days=40)).isoformat()
    assert _post(client, alice, "/today/pick", {"date": far}).status_code == 422
    assert _post(client, alice, "/today/pick", {"date": "soon"}).status_code == 422


def test_tomorrows_pick_rotates_away_from_what_was_worn_today(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    _post(
        client,
        alice,
        "/today/worn",
        {"date": _today().isoformat(), "items": ["TOP-001", "BTM-001", "SHO-001"]},
    )
    tomorrow = (_today() + timedelta(days=1)).isoformat()
    res = _post(client, alice, "/today/pick", {"date": tomorrow})
    page = client.get(res.headers["location"], headers=alice).text
    assert "White Poplin Shirt" in page and "Navy Oxford Shirt" not in page.split("<option")[0]


# ---- items with you ------------------------------------------------------------------------------


def test_with_picks_only_from_selected_or_named_items(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    alice = as_user(rsa_key)
    res = _post(
        client,
        alice,
        "/with",
        {"items": ["TOP-002", "BTM-001"], "names": "boots", "occasion": "casual coffee"},
    )
    assert res.status_code == 200
    assert "White Poplin Shirt" in res.text and "Brown Boots" in res.text
    assert "Navy Oxford Shirt" not in res.text
    assert _outfits(data_dir).for_day(_today()) is None  # not saved without "wear"

    _storage(data_dir).add_key("openai", ALICE_KEY)
    providers.answer = {"items": ["TOP-001", "BTM-001", "SHO-001"]}  # not one of the chosen
    res = _post(client, alice, "/with", {"items": ["TOP-002", "BTM-001", "SHO-001"]})
    assert "Navy Oxford Shirt" not in res.text and "White Poplin Shirt" in res.text
    prompt = str(providers.calls[-1]["body"])
    assert "ONLY the items listed below" in prompt and "TOP-001 |" not in prompt


def test_with_reports_unknown_names_and_can_save_the_pick(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    bad = _post(client, alice, "/with", {"names": "tuxedo"})
    assert bad.status_code == 422 and "No item in your closet matches" in bad.text
    vague = _post(client, alice, "/with", {"names": "shirt"})
    assert vague.status_code == 422 and "matches several items" in vague.text
    empty = _post(client, alice, "/with", {})
    assert empty.status_code == 422

    saved = _post(
        client, alice, "/with", {"items": ["TOP-002", "BTM-001", "SHO-001"], "wear": "yes"}
    )
    assert saved.status_code == 303 and "notice=with" in saved.headers["location"]
    entry = _outfits(data_dir).for_day(_today())
    assert entry.origin == "with" and entry.outfit.kind == "with"
    assert set(entry.outfit.items) <= {"TOP-002", "BTM-001", "SHO-001"}


# ---- worn, skipped, history ----------------------------------------------------------------------


def test_wore_skip_and_override_show_up_in_history(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    day = _today()
    _post(client, alice, "/today/pick", {"date": day.isoformat()})
    ref = _outfits(data_dir).for_day(day).ref

    res = _post(client, alice, f"/outfits/{ref}/wore", {"next": "history"})
    assert res.status_code == 303 and res.headers["location"] == "/history?notice=worn"
    history = client.get("/history", headers=alice).text
    assert day.isoformat() in history and "Worn" in history and "Navy Oxford Shirt" in history

    yesterday = day - timedelta(days=1)
    res = _post(
        client, alice, "/today/worn", {"date": yesterday.isoformat(), "names": "poplin, chinos"}
    )
    assert res.status_code == 303
    logged = _outfits(data_dir).for_day(yesterday)
    assert logged.outfit.items == ["TOP-002", "BTM-001"] and logged.status == "worn"
    future = _post(
        client, alice, "/today/worn", {"date": (day + timedelta(days=2)).isoformat(), "items": "x"}
    )
    assert future.status_code == 422

    _post(client, alice, f"/outfits/{logged.ref}/skip", {"next": "outfit"})
    assert _outfits(data_dir).for_day(yesterday).status == "skipped"
    history = client.get("/history", headers=alice).text
    assert "Skipped" in history and "1 worn, 1 skipped" in history


def test_picks_never_replace_a_day_logged_as_worn(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    day = _today().isoformat()
    _post(client, alice, "/today/pick", {"date": day})
    worn = _outfits(data_dir).for_day(_today())
    _post(client, alice, f"/outfits/{worn.ref}/wore", {"next": "today"})
    for path, data in (
        ("/today/pick", {"date": day}),  # the visible "Pick for a day" form
        ("/with", {"items": ["TOP-002", "BTM-001", "SHO-001"], "wear": "yes", "date": day}),
    ):
        res = _post(client, alice, path, data)
        assert res.status_code == 409 and "already logged as worn" in res.text, path
        kept = _outfits(data_dir).for_day(_today())
        assert kept.ref == worn.ref and kept.status == "worn", path

    res = _post(client, alice, "/today/worn", {"date": day, "items": ["TOP-002", "BTM-001"]})
    assert res.status_code == 303  # corrections go through "Log what I actually wore"
    assert _outfits(data_dir).for_day(_today()).outfit.items == ["TOP-002", "BTM-001"]


def test_wore_this_during_a_slow_repick_is_kept(data_dir):
    _seed(data_dir)
    first = _outfits(data_dir).pick(_today()).entry  # offline rules: no key yet
    _storage(data_dir).add_key("openai", ALICE_KEY)

    def racing_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        _outfits(data_dir).set_status(first.ref, "worn")  # "Wore this" while the model answers
        return FakeProviders(GOOD_ANSWER)(url, data, headers, **kw)

    with pytest.raises(OutfitError) as refused:
        _outfits(data_dir, llm_post=racing_post).pick(_today(), origin="repick", repick=True)
    assert refused.value.status == 409
    kept = _outfits(data_dir).for_day(_today())
    assert kept.ref == first.ref and kept.status == "worn"


def test_future_outfits_cannot_be_logged_as_worn(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    tomorrow = _today() + timedelta(days=1)
    _post(client, alice, "/today/pick", {"date": tomorrow.isoformat()})
    entry = _outfits(data_dir).for_day(tomorrow)
    for path in (f"/today?date={tomorrow.isoformat()}", f"/outfits/{entry.ref}"):
        page = client.get(path, headers=alice).text
        assert "Wore this" not in page and "Skip this day" in page, path
    res = _post(client, alice, f"/outfits/{entry.ref}/wore", {"next": "today"})
    assert res.status_code == 422 and "hasn&#x27;t happened yet" in res.text
    assert _outfits(data_dir).for_day(tomorrow).status == "planned"


def test_override_form_starts_with_nothing_selected(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    page = client.get("/today", headers=alice).text
    select = page.split('id="worn-items"', 1)[1].split("</select>", 1)[0]
    assert "TOP-001" in select and " selected" not in select


def test_a_day_without_an_outfit_can_be_skipped(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    yesterday = _today() - timedelta(days=1)
    page = client.get(f"/today?date={yesterday.isoformat()}", headers=alice).text
    assert 'action="/today/skip"' in page and "Skip this day" in page

    plain = client.post(
        "/today/skip", data={"date": yesterday.isoformat()}, headers={**alice, "Origin": ORIGIN}
    )
    assert plain.status_code == 403  # CSRF-protected like every other write
    res = _post(client, alice, "/today/skip", {"date": yesterday.isoformat()})
    assert res.status_code == 303 and "notice=skipped" in res.headers["location"]
    skipped = _outfits(data_dir).for_day(yesterday)
    assert skipped.status == "skipped" and skipped.outfit.items == []
    history = client.get("/history", headers=alice).text
    assert yesterday.isoformat() in history and "Skipped by you" in history
    with pytest.raises(OutfitError):
        _outfits(data_dir).set_status(skipped.ref, "planned")  # pick or log instead

    tomorrow = _today() + timedelta(days=1)  # a day that has a pick: that pick is skipped
    _post(client, alice, "/today/pick", {"date": tomorrow.isoformat()})
    picked = _outfits(data_dir).for_day(tomorrow)
    _post(client, alice, "/today/skip", {"date": tomorrow.isoformat()})
    after = _outfits(data_dir).for_day(tomorrow)
    assert after.ref == picked.ref and after.status == "skipped"
    far = (_today() + timedelta(days=40)).isoformat()
    assert _post(client, alice, "/today/skip", {"date": far}).status_code == 422


def test_history_pages_through_every_record_with_overall_totals(client, rsa_key, data_dir):
    _seed(data_dir)
    outfits = _outfits(data_dir)
    for back in range(1, 56):
        outfits.log_worn(_today() - timedelta(days=back), ["TOP-001", "BTM-001"])
    alice = as_user(rsa_key)
    first = client.get("/history", headers=alice).text
    assert "In all: 55 worn" in first and "Page 1 of 2" in first
    assert 'href="/history?page=2"' in first
    second = client.get("/history?page=2", headers=alice).text
    assert "Page 2 of 2" in second and 'href="/history?page=1"' in second
    first_refs, second_refs = _refs(first), _refs(second)
    assert len(first_refs) == 50 and len(second_refs) == 5
    assert not set(first_refs) & set(second_refs)
    assert (_today() - timedelta(days=55)).isoformat() in second
    assert _refs(client.get("/history?page=99", headers=alice).text) == second_refs
    assert _refs(client.get("/history?page=x", headers=alice).text) == first_refs


def test_skipped_days_do_not_count_as_worn(data_dir):
    _seed(data_dir)
    outfits = _outfits(data_dir)
    yesterday = _today() - timedelta(days=1)
    entry = outfits.log_worn(yesterday, ["TOP-001", "BTM-001"])
    outfits.set_status(entry.ref, "skipped")
    pick = outfits.pick(_today())
    assert "TOP-001" in pick.suggestion.items  # yesterday's top wasn't really worn


def test_status_and_log_writes_need_csrf(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    ref = _outfits(data_dir).for_day(_today()).ref
    for path, data in (
        (f"/outfits/{ref}/wore", {}),
        (f"/outfits/{ref}/skip", {}),
        ("/today/worn", {"items": "TOP-001"}),
        ("/today/pick", {"again": "1"}),
        ("/with", {"items": "TOP-001"}),
    ):
        res = client.post(path, data=data, headers={**alice, "Origin": ORIGIN})
        assert res.status_code == 403, path
        token = _token(client, alice)
        cross = client.post(
            path,
            data={**data, "csrf_token": token},
            headers={**alice, "Origin": "https://evil.example"},
        )
        assert cross.status_code == 403, path
    assert _outfits(data_dir).for_day(_today()).status == "planned"


# ---- isolation -----------------------------------------------------------------------------------


def test_users_cannot_reach_each_others_outfits_or_history(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    _seed(data_dir, BOB)
    _storage(data_dir).add_key("openai", ALICE_KEY)
    alice, bob = as_user(rsa_key), as_user(rsa_key, BOB)
    _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    alice_history = client.get("/history", headers=alice).text
    [ref] = _refs(alice_history)

    assert client.get(f"/outfits/{ref}", headers=alice).status_code == 200
    assert client.get(f"/outfits/{ref}", headers=bob).status_code == 404
    for action in ("wore", "skip", "unlog"):
        assert _post(client, bob, f"/outfits/{ref}/{action}").status_code == 404
    assert _outfits(data_dir).entry(ref).status == "planned"
    assert client.get(f"/history?owner={ALICE}", headers=bob).status_code == 403
    assert client.get(f"/today?email={ALICE}", headers=bob).status_code == 403
    assert _post(client, bob, "/today/pick", {"owner": ALICE}).status_code == 403
    assert _refs(client.get("/history", headers=bob).text) == []

    calls = len(providers.calls)
    _post(client, bob, "/today/pick", {"date": _today().isoformat()})
    assert len(providers.calls) == calls  # Bob has no key and never borrows Alice's
    _storage(data_dir, BOB).add_key("anthropic", BOB_KEY)
    _post(client, bob, "/today/pick", {"date": _today().isoformat(), "again": "1"})
    assert BOB_KEY in str(providers.calls[-1]["headers"])
    assert ALICE_KEY not in str(providers.calls[-1]["headers"])
    assert client.get("/today", headers=bob).text.count("Navy Oxford Shirt") >= 1


def test_odd_refs_are_not_found(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    for ref in ("1", "../x", "ABCDEF0123456789", "0123456789abcdef"):
        assert client.get(f"/outfits/{ref}", headers=alice).status_code == 404


def test_service_tokens_get_no_outfit_pages(client, rsa_key):
    from tests.test_web import claims

    service = {"Cf-Access-Jwt-Assertion": rsa_key.sign(claims(None, common_name="ci-probe"))}
    for path in ("/today", "/history", "/with", "/today/worn"):
        assert client.get(path, headers=service).status_code == 403, path


# ---- the morning pick ----------------------------------------------------------------------------


def _at(hour: int, minute: int = 0, tz: str = "America/New_York") -> datetime:
    local = datetime.now(ZoneInfo(tz)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return local.astimezone(UTC)


def test_morning_pick_waits_for_saved_settings_and_local_morning(data_dir):
    store = _storage(data_dir)
    closet = UserCloset(store)
    for fields in WARDROBE:
        closet.add(fields)
    outfits = _outfits(data_dir)
    assert outfits.ensure_morning(_at(12)) is None  # settings never saved: no known morning

    store.save_preferences({"timezone": "America/New_York", "morning_time": "07:30"})
    assert outfits.ensure_morning(_at(7, 29)) is None
    entry = outfits.ensure_morning(_at(7, 30))
    assert entry is not None and entry.origin == "morning"
    assert entry.day == _at(7, 30).astimezone(ZoneInfo("America/New_York")).date()
    assert outfits.ensure_morning(_at(9)) is None  # no duplicate for the same local day
    assert len(outfits.history()) == 1


def test_morning_pick_never_replaces_an_on_demand_pick(data_dir):
    _seed(data_dir, timezone="America/New_York", morning_time="07:00")
    outfits = _outfits(data_dir)
    local_day = _at(6).astimezone(ZoneInfo("America/New_York")).date()
    outfits.pick(local_day, now=_at(6), repick=False)
    before = outfits.for_day(local_day)
    assert outfits.ensure_morning(_at(8)) is None
    assert outfits.for_day(local_day).ref == before.ref


def test_concurrent_morning_checks_make_exactly_one_pick(data_dir):
    _seed(data_dir, timezone="America/New_York", morning_time="07:00")
    results: list = []
    barrier = threading.Barrier(6)

    def run() -> None:
        outfits = _outfits(data_dir)
        barrier.wait()
        results.append(outfits.ensure_morning(_at(8)))

    threads = [threading.Thread(target=run) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is not None for r in results) == 1
    assert len(_outfits(data_dir).history()) == 1


def test_scheduler_picks_for_every_due_user_once(data_dir, providers):
    _seed(data_dir, timezone="America/New_York", morning_time="07:00")
    _seed(data_dir, BOB, timezone="Asia/Tokyo", morning_time="23:59")
    _storage(data_dir).add_key("openai", ALICE_KEY)
    service = Outfits(
        WebStorage(data_dir, SecretBox(SECRET)),
        _storage(data_dir).catalog,
        weather_get=FakeWeather(),
        llm_post=providers,
    )
    assert {i.email for i in service.users()} == {ALICE, BOB}
    now = _at(8)
    bob_local = now.astimezone(ZoneInfo("Asia/Tokyo"))
    bob_due = bob_local.hour == 23 and bob_local.minute == 59
    assert service.run_morning(now) == 1 + bob_due
    assert service.run_morning(now) == 0
    assert ALICE_KEY in str(providers.calls[0]["headers"])
    assert len(providers.calls) == 1


def test_scheduler_thread_runs_with_the_server(tmp_path, data_dir, rsa_key):
    _seed(data_dir, morning_time="00:00")
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(
        settings,
        AccessVerifier(settings.access, keys),
        weather_get=FakeWeather(),
        morning_every=0.05,
    )
    with TestClient(app, base_url=ORIGIN):
        for _ in range(100):
            if _outfits(data_dir).for_day(_today()) is not None:
                break
            threading.Event().wait(0.05)
    entry = _outfits(data_dir).for_day(_today())
    assert entry is not None and entry.origin == "morning"


def test_a_morning_claim_left_by_a_stopped_process_expires(data_dir):
    _seed(data_dir, timezone="America/New_York", morning_time="07:00")
    outfits = _outfits(data_dir)
    now = _at(8)
    day = now.astimezone(ZoneInfo("America/New_York")).date()
    stopped = outfits._claim_morning(day)  # claimed, then the process stopped before saving
    assert stopped
    assert outfits.ensure_morning(now) is None  # its lease is still running

    def expire() -> None:
        with closing(sqlite3.connect(_storage(data_dir).db_path)) as conn:
            conn.execute("UPDATE web_morning_runs SET lease_until = '2000-01-01T00:00:00+00:00'")
            conn.commit()

    expire()
    retry = outfits._claim_morning(day)  # after a restart, the next pass takes the day
    assert retry and retry != stopped
    late = outfits.pick(day, origin="morning", now=now, only_if_empty=True, claim=stopped)
    assert late.entry is None and outfits.for_day(day) is None  # the old claim can't save
    saved = outfits.pick(day, origin="morning", now=now, only_if_empty=True, claim=retry)
    assert saved.entry is not None
    expire()
    assert outfits.ensure_morning(now) is None  # done: never picked twice for the day
    assert len(outfits.history()) == 1


def test_a_crashed_morning_pick_is_retried_by_ensure_morning(data_dir):
    _seed(data_dir, timezone="America/New_York", morning_time="07:00")
    outfits = _outfits(data_dir)
    now = _at(8)
    day = now.astimezone(ZoneInfo("America/New_York")).date()
    assert outfits._claim_morning(day)
    with closing(sqlite3.connect(_storage(data_dir).db_path)) as conn:
        conn.execute("UPDATE web_morning_runs SET lease_until = '2000-01-01T00:00:00+00:00'")
        conn.commit()
    entry = outfits.ensure_morning(now)
    assert entry is not None and entry.origin == "morning"


def test_scheduler_skips_accounts_removed_from_the_allowlist(data_dir, providers):
    _seed(data_dir, timezone="America/New_York", morning_time="07:00")
    _seed(data_dir, BOB, timezone="America/New_York", morning_time="07:00")
    _storage(data_dir, BOB).add_key("anthropic", BOB_KEY)
    storage = WebStorage(data_dir, SecretBox(SECRET))
    catalog = _storage(data_dir).catalog
    service = Outfits(
        storage,
        catalog,
        weather_get=FakeWeather(),
        llm_post=providers,
        allowed_emails={" ALICE@example.com "},
    )
    assert [i.email for i in service.users()] == [ALICE]
    assert service.run_morning(_at(8)) == 1
    assert providers.calls == []  # Bob's saved key is never used
    bob_day = _at(8).astimezone(ZoneInfo("America/New_York")).date()
    assert _outfits(data_dir, BOB).for_day(bob_day) is None
    assert Outfits(storage, catalog, allowed_emails=set()).users() == []


def test_server_scheduler_uses_the_access_allowlist(tmp_path, data_dir, rsa_key):
    _seed(data_dir, morning_time="00:00")
    _seed(data_dir, "carol@example.com", morning_time="00:00")  # not in ALLOWED_EMAILS
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(
        settings,
        AccessVerifier(settings.access, keys),
        weather_get=FakeWeather(),
        morning_every=0.05,
    )
    with TestClient(app, base_url=ORIGIN):
        for _ in range(100):
            if _outfits(data_dir).for_day(_today()) is not None:
                break
            threading.Event().wait(0.05)
        threading.Event().wait(0.3)
    assert _outfits(data_dir).for_day(_today()) is not None
    assert _outfits(data_dir, "carol@example.com").for_day(_today()) is None


def test_development_scheduler_only_picks_for_the_local_identity(tmp_path, data_dir):
    _seed(data_dir, morning_time="00:00")
    _seed(data_dir, BOB, morning_time="00:00")
    env = {
        "APP_ENV": "development",
        "DEV_AUTH_EMAIL": BOB,
        "APP_SECRET_KEY": SECRET,
        "OUTFIT_WEB_DATA": str(data_dir),
    }
    app = web.create_app(
        web.load_settings(env, root=tmp_path), weather_get=FakeWeather(), morning_every=0.05
    )
    with TestClient(app, base_url=ORIGIN):
        for _ in range(100):
            if _outfits(data_dir, BOB).for_day(_today()) is not None:
                break
            threading.Event().wait(0.05)
        threading.Event().wait(0.3)
    assert _outfits(data_dir, BOB).for_day(_today()) is not None
    assert _outfits(data_dir).for_day(_today()) is None


def test_a_slow_morning_pick_does_not_hold_up_other_users(data_dir):
    _seed(data_dir, timezone="America/New_York", morning_time="07:00")
    _seed(data_dir, BOB, timezone="America/New_York", morning_time="07:00")
    _storage(data_dir).add_key("openai", ALICE_KEY)
    started, release = threading.Event(), threading.Event()

    def slow_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        started.set()
        release.wait(10)
        return FakeProviders(GOOD_ANSWER)(url, data, headers, **kw)

    service = Outfits(
        WebStorage(data_dir, SecretBox(SECRET)),
        _storage(data_dir).catalog,
        weather_get=FakeWeather(),
        llm_post=slow_post,
        workers=2,
    )
    now = _at(8)
    day = now.astimezone(ZoneInfo("America/New_York")).date()
    try:
        jobs = service.start_morning(now)
        assert len(jobs) == 2
        assert started.wait(5)
        for _ in range(100):  # Bob (offline rules) is done while Alice's provider still waits
            if _outfits(data_dir, BOB).for_day(day) is not None:
                break
            threading.Event().wait(0.05)
        assert _outfits(data_dir, BOB).for_day(day) is not None
        assert _outfits(data_dir).for_day(day) is None
        assert service.start_morning(now) == []  # Alice's pick isn't queued twice
        release.set()
        assert sum(job.result(10) for job in jobs) == 2
        assert _outfits(data_dir).for_day(day).outfit.source == "openai"
    finally:
        release.set()
        if service._pool is not None:
            service._pool.shutdown(wait=True)


def test_today_page_makes_the_morning_pick_and_shows_when_it_will_come(client, rsa_key, data_dir):
    _seed(data_dir, morning_time="23:59", timezone="Pacific/Kiritimati")
    alice = as_user(rsa_key)
    local = datetime.now(ZoneInfo("Pacific/Kiritimati"))
    page = client.get("/today", headers=alice).text
    if (local.hour, local.minute) < (23, 59):
        assert "Your morning pick will be ready at 11:59 pm" in page
        assert "Navy Oxford Shirt" not in page
    _storage(data_dir).save_preferences({"morning_time": "00:00"})
    page = client.get("/today", headers=alice).text
    assert "Morning pick" in page and "Navy Oxford Shirt" in page and "offline rules" in page
    assert len(_outfits(data_dir).history()) == 1
    client.get("/today", headers=alice)
    assert len(_outfits(data_dir).history()) == 1


# ---- logs and helpers ----------------------------------------------------------------------------


def test_keys_used_for_picks_are_redacted_from_logs(tmp_path, data_dir, rsa_key, caplog):
    _seed(data_dir)
    _storage(data_dir).add_key("openai", ALICE_KEY)
    leaky = logging.getLogger("outfit_agent.web_outfits")

    def logging_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        leaky.warning("calling %s with %s", url, headers["Authorization"])
        return FakeProviders(GOOD_ANSWER)(url, data, headers, **kw)

    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(
        settings,
        AccessVerifier(settings.access, keys),
        llm_post=logging_post,
        weather_get=FakeWeather(),
    )
    test = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    with caplog.at_level(logging.WARNING, logger="outfit_agent.web_outfits"):
        res = _post(test, as_user(rsa_key), "/today/pick", {"date": _today().isoformat()})
    assert res.status_code == 303
    assert "calling https://api.openai.com" in caplog.text
    assert ALICE_KEY not in caplog.text and "[REDACTED]" in caplog.text


def test_parse_day():
    today = date(2026, 12, 13)
    assert parse_day("", today) == today
    assert parse_day("tomorrow", today) == date(2026, 12, 14)
    assert parse_day("2026-12-20", today) == date(2026, 12, 20)
    with pytest.raises(OutfitError):
        parse_day("next week", today)


def test_home_and_nav_link_to_outfits(client, rsa_key):
    page = client.get("/", headers=as_user(rsa_key)).text
    for href in ('href="/today"', 'href="/history"', 'href="/with"'):
        assert href in page
