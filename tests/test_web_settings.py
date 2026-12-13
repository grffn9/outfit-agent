"""Offline tests for the per-user settings page: persistence in the user's SQLite store, reload
across server restarts, cross-user isolation, CSRF on writes, validation and the per-user
context that weather, time display and outfit prompts read."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from outfit_agent import web
from outfit_agent.access import AccessVerifier, Identity, SigningKeys
from outfit_agent.config import load_config
from outfit_agent.recommend import outfit_prompt
from outfit_agent.secrets_box import SecretBox
from outfit_agent.web_store import (
    Preferences,
    PreferencesValidationError,
    UserContext,
    UserStorage,
    WebStorage,
    clean_preferences,
)
from tests.conftest import hourly
from tests.test_web import FakeCerts, Key, as_user, claims, good_env

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORIGIN = "http://testserver"
SECRET = "web-app-settings-test-secret-key-32-chars!"

ALICE_FORM = {
    "location": "02108",
    "country": "us",
    "units": "metric",
    "clock": "24",
    "timezone": "Asia/Tokyo",
    "morning_time": "06:15",
    "style": "smart casual",
    "fit": "relaxed tailored",
    "warmth": "runs_cold",
    "colors": "navy, olive ,cream",
    "style_notes": "Prefers breathable natural fibers",
}


@pytest.fixture(scope="module")
def rsa_key() -> Key:
    return Key("settings-k1")


def _settings(tmp_path: Path) -> web.WebSettings:
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(tmp_path / "web-data"))
    return web.load_settings(env, root=tmp_path)


def _client(settings: web.WebSettings, rsa_key: Key) -> TestClient:
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(settings, AccessVerifier(settings.access, keys))
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


def _token(client: TestClient, headers: dict) -> str:
    page = client.get("/settings", headers=headers)
    assert page.status_code == 200
    return re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)


def _save(client: TestClient, headers: dict, form: dict, *, token: str | None = None):
    token = token if token is not None else _token(client, headers)
    return client.post(
        "/settings",
        data={**form, "csrf_token": token},
        headers={**headers, "Origin": ORIGIN},
    )


def _field_value(page: str, name: str) -> str:
    m = re.search(rf'<input id="{name}" name="{name}"[^>]*\svalue="([^"]*)"', page)
    assert m, f"no input {name}"
    return m.group(1)


def _selected(page: str, name: str) -> str:
    block = re.search(rf'<select id="{name}" name="{name}"[^>]*>(.*?)</select>', page, re.S)
    assert block, f"no select {name}"
    m = re.search(r'<option value="([^"]*)" selected>', block.group(1))
    assert m, f"nothing selected in {name}"
    return m.group(1)


def _notes(page: str) -> str:
    m = re.search(
        r'<textarea id="style_notes" name="style_notes"[^>]*>(.*?)</textarea>', page, re.S
    )
    assert m
    return m.group(1)


def _assert_alice_values(page: str) -> None:
    assert _field_value(page, "location") == "02108"
    assert _field_value(page, "country") == "US"
    assert _selected(page, "units") == "metric"
    assert _selected(page, "clock") == "24"
    assert _field_value(page, "timezone") == "Asia/Tokyo"
    assert _field_value(page, "morning_time") == "06:15"
    assert _field_value(page, "style") == "smart casual"
    assert _field_value(page, "fit") == "relaxed tailored"
    assert _selected(page, "warmth") == "runs_cold"
    assert _field_value(page, "colors") == "navy, olive, cream"
    assert _notes(page) == "Prefers breathable natural fibers"


# ---- the page --------------------------------------------------------------------------------


def test_settings_page_is_linked_and_renders_a_csrf_protected_form(tmp_path, rsa_key):
    client = _client(_settings(tmp_path), rsa_key)
    headers = as_user(rsa_key, ALICE)

    home = client.get("/", headers=headers).text
    assert 'href="/settings"' in home

    res = client.get("/settings", headers=headers)
    assert res.status_code == 200
    page = res.text
    form = re.search(r'<form method="post" action="/settings"[^>]*>(.*?)</form>', page, re.S)
    assert form, "settings form missing"
    body = form.group(1)
    assert re.search(r'<input type="hidden" name="csrf_token" value="[^"]+">', body)
    for name in (
        "location",
        "country",
        "units",
        "clock",
        "timezone",
        "morning_time",
        "style",
        "fit",
        "warmth",
        "colors",
        "style_notes",
    ):
        assert f'name="{name}"' in body, name
        assert f'<label for="{name}">' in body, name
    assert '<button type="submit">Save settings</button>' in body
    # Defaults before anything is saved.
    assert _field_value(page, "country") == "US"
    assert _selected(page, "units") == "us"
    assert _selected(page, "clock") == "12"
    assert _field_value(page, "timezone") == "UTC"
    assert _field_value(page, "morning_time") == "07:00"


def test_saving_settings_persists_and_shows_saved_values(tmp_path, rsa_key):
    client = _client(_settings(tmp_path), rsa_key)
    headers = as_user(rsa_key, ALICE)

    res = _save(client, headers, ALICE_FORM)
    assert res.status_code == 303
    assert res.headers["location"] == "/settings?notice=saved"

    page = client.get("/settings?notice=saved", headers=headers).text
    assert "Settings saved." in page
    _assert_alice_values(page)

    # Reopening the page (a fresh client, as a new browser session) shows the same values.
    again = _client(_settings(tmp_path), rsa_key).get("/settings", headers=headers).text
    _assert_alice_values(again)

    # The home page reads the same per-user context: 24-hour clock in Tokyo time, °C units.
    home = client.get("/", headers=headers).text
    assert "02108 (US)" in home and "°C" in home and "Asia/Tokyo" in home
    assert "06:15" in home and "smart casual" in home

    # Saved timestamp is stored offset-aware and rendered in the user's timezone and clock.
    store = WebStorage(_settings(tmp_path).data_dir, SecretBox(SECRET)).for_user(
        Identity("user", ALICE)
    )
    saved_ts = store.get_preferences().updated
    assert datetime.fromisoformat(saved_ts).tzinfo is not None
    expected_saved = store.context().format_datetime(saved_ts)
    assert f"Last saved {expected_saved}." in page


def test_partial_update_keeps_other_saved_fields(tmp_path, rsa_key):
    client = _client(_settings(tmp_path), rsa_key)
    headers = as_user(rsa_key, ALICE)
    assert _save(client, headers, ALICE_FORM).status_code == 303
    assert _save(client, headers, {"location": "Boston, MA", "style": "preppy"}).status_code == 303

    page = client.get("/settings", headers=headers).text
    assert _field_value(page, "location") == "Boston, MA"
    assert _field_value(page, "style") == "preppy"
    assert _selected(page, "units") == "metric"
    assert _notes(page) == "Prefers breathable natural fibers"


def test_settings_reload_after_server_restart(tmp_path, rsa_key):
    settings = _settings(tmp_path)
    headers = as_user(rsa_key, ALICE)
    with _client(settings, rsa_key) as first:
        assert _save(first, headers, ALICE_FORM).status_code == 303
    del first

    # A new app object over the same OUTFIT_WEB_DATA is a restarted server.
    restarted = _client(_settings(tmp_path), rsa_key)
    _assert_alice_values(restarted.get("/settings", headers=headers).text)

    # And the row lives in Alice's own SQLite file, keyed by her canonical owner.
    store = WebStorage(settings.data_dir, SecretBox(SECRET)).for_user(Identity("user", ALICE))
    conn = sqlite3.connect(store.db_path)
    try:
        rows = conn.execute("SELECT owner, location, timezone FROM user_preferences").fetchall()
    finally:
        conn.close()
    assert rows == [(f"user:{ALICE}", "02108", "Asia/Tokyo")]


# ---- isolation ---------------------------------------------------------------------------------


def test_settings_are_isolated_per_user(tmp_path, rsa_key):
    settings = _settings(tmp_path)
    client = _client(settings, rsa_key)
    alice = as_user(rsa_key, ALICE)
    bob = as_user(rsa_key, BOB)
    assert _save(client, alice, ALICE_FORM).status_code == 303

    bob_page = client.get("/settings", headers=bob).text
    assert "02108" not in bob_page
    assert "natural fibers" not in bob_page
    assert "Asia/Tokyo" not in _field_value(bob_page, "timezone")
    assert _selected(bob_page, "units") == "us"
    assert "02108" not in client.get("/", headers=bob).text

    # A write that explicitly names another user is rejected with 403 and changes neither record.
    hostile = {
        "location": "90210",
        "style_notes": "Bob minimalist surfer",
        "owner": f"user:{ALICE}",
        "email": ALICE,
        "user": ALICE,
    }
    assert _save(client, bob, hostile).status_code == 403
    token = _token(client, bob)
    query_attack = client.post(
        f"/settings?user={ALICE}",
        data={"location": "90210", "csrf_token": token},
        headers={**bob, "Origin": ORIGIN},
    )
    assert query_attack.status_code == 403
    alice_page = client.get("/settings", headers=alice).text
    _assert_alice_values(alice_page)
    assert "Bob minimalist surfer" not in alice_page
    bob_page = client.get("/settings", headers=bob).text
    assert _field_value(bob_page, "location") == ""
    assert "Bob minimalist surfer" not in bob_page
    assert "Prefers breathable" not in bob_page

    # No per-user URL exists to reach someone else's settings.
    for path in (f"/settings/{ALICE}", "/settings/user:alice@example.com", "/settings/1"):
        assert client.get(path, headers=bob).status_code in (403, 404)
    assert client.get(f"/settings?owner=user:{ALICE}", headers=bob).status_code == 403

    # Service tokens are not users: no settings page, no writes.
    svc = {"Cf-Access-Jwt-Assertion": rsa_key.sign(claims(None, common_name="ci-probe"))}
    assert client.get("/settings", headers=svc).status_code == 403
    svc_post = client.post(
        "/settings", data={"location": "00000"}, headers={**svc, "Origin": ORIGIN}
    )
    assert svc_post.status_code == 403
    _assert_alice_values(client.get("/settings", headers=alice).text)


def test_store_queries_are_owner_scoped_even_on_another_users_file(tmp_path):
    storage = WebStorage(tmp_path / "web", SecretBox(SECRET))
    alice_store = storage.for_user(Identity("user", ALICE))
    alice_store.save_preferences({"location": "05401", "notes": "Alice unique tailoring note"})
    assert alice_store.root != storage.for_user(Identity("user", BOB)).root

    # Even pointed at Alice's directory, Bob's identity reads and writes only his own row.
    misrouted = UserStorage(Identity("user", BOB), alice_store.root, SecretBox(SECRET))
    assert misrouted.get_preferences() == Preferences()
    misrouted.save_preferences({"location": "90210"})
    assert alice_store.get_preferences().location == "05401"
    assert alice_store.get_preferences().notes == "Alice unique tailoring note"

    with pytest.raises(PermissionError):
        storage.for_user(Identity("service", service="ci-probe")).get_preferences()


# ---- CSRF --------------------------------------------------------------------------------------


def test_settings_writes_require_csrf_token_and_same_origin(tmp_path, rsa_key):
    client = _client(_settings(tmp_path), rsa_key)
    alice = as_user(rsa_key, ALICE)
    assert _save(client, alice, ALICE_FORM).status_code == 303
    token = _token(client, alice)
    bob_token = _token(client, as_user(rsa_key, BOB))
    change = {"location": "99999", "style": "forged"}

    attempts = [
        ({"Origin": ORIGIN}, {}),  # no token
        ({"Origin": ORIGIN}, {"csrf_token": "123.abc.def"}),  # made-up token
        ({"Origin": ORIGIN}, {"csrf_token": bob_token}),  # another user's token
        ({"Origin": "https://evil.example"}, {"csrf_token": token}),  # cross-site
        ({"Referer": "https://evil.example/x"}, {"csrf_token": token}),
        ({}, {"csrf_token": token}),  # neither Origin nor Referer
    ]
    for extra, form in attempts:
        res = client.post("/settings", data={**change, **form}, headers={**alice, **extra})
        assert res.status_code == 403, (extra, form)

    page = client.get("/settings", headers=alice).text
    _assert_alice_values(page)
    assert "forged" not in page

    ok = client.post(
        "/settings", data={**change, "csrf_token": token}, headers={**alice, "Origin": ORIGIN}
    )
    assert ok.status_code == 303


# ---- validation --------------------------------------------------------------------------------


def test_invalid_settings_are_refused_and_nothing_is_saved(tmp_path, rsa_key):
    client = _client(_settings(tmp_path), rsa_key)
    alice = as_user(rsa_key, ALICE)
    assert _save(client, alice, ALICE_FORM).status_code == 303

    bad = {
        "location": '<script>alert("x")</script>',
        "country": "United States",
        "units": "kelvin",
        "clock": "36",
        "timezone": "Mars/Olympus_Mons",
        "morning_time": "25:99",
    }
    res = _save(client, alice, bad)
    assert res.status_code == 422
    for message in ("two-letter code", "units", "clock", "America/New_York", "07:00"):
        assert message in res.text
    assert "<script>alert" not in res.text
    assert "&lt;script&gt;" in res.text  # the typed value is echoed back, escaped
    assert 'aria-invalid="true"' in res.text

    _assert_alice_values(client.get("/settings", headers=alice).text)


def test_clean_preferences_normalizes_input():
    prefs = clean_preferences(
        {
            "location": "  Boston,   MA ",
            "country": "uk",
            "units": "Metric",
            "clock": " 24 ",
            "timezone": "Europe/London",
            "morning_time": "6:05",
            "warmth": "Runs cold",
            "colors": "navy;; olive\ncream, navy",
            "notes": "  line one \r\n\r\n line   two ",
        }
    )
    assert prefs.location == "Boston, MA"
    assert prefs.country == "GB"
    assert (prefs.units, prefs.clock, prefs.timezone) == ("metric", "24", "Europe/London")
    assert prefs.morning_time == "06:05"
    assert prefs.warmth == "runs_cold"
    assert prefs.colors == "navy, olive, cream"
    assert prefs.notes == "line one\nline two"

    with pytest.raises(PreferencesValidationError) as err:
        clean_preferences({"style": "x" * 300, "fit": "y" * 300, "notes": "z" * 2000})
    assert set(err.value.errors) == {"style", "fit", "notes"}
    with pytest.raises(PreferencesValidationError) as err:
        clean_preferences({"timezone": "../../etc/passwd"})
    assert "timezone" in err.value.errors
    with pytest.raises(PreferencesValidationError) as err:
        clean_preferences({"timezone": "America"})
    assert "timezone" in err.value.errors
    for bad_morning in ("06:15:99", "23:59:60"):
        with pytest.raises(PreferencesValidationError) as err:
            clean_preferences({"morning_time": bad_morning})
        assert "morning_time" in err.value.errors
    assert clean_preferences({"morning_time": "06:15:59"}).morning_time == "06:15"
    assert clean_preferences({"morning_time": "06:١٥"}).morning_time == "06:15"


# ---- per-user context --------------------------------------------------------------------------


def _alice_context(tmp_path: Path) -> UserContext:
    store = WebStorage(tmp_path / "web", SecretBox(SECRET)).for_user(Identity("user", ALICE))
    store.save_preferences({**ALICE_FORM, "notes": ALICE_FORM["style_notes"]})
    return store.context()


def test_user_context_formats_time_and_temperatures_in_user_settings(tmp_path):
    ctx = _alice_context(tmp_path)
    assert (ctx.location, ctx.country, ctx.units, ctx.clock, ctx.timezone) == (
        "02108",
        "US",
        "metric",
        "24",
        "Asia/Tokyo",
    )
    noon_utc = datetime(2026, 12, 13, 12, 5, tzinfo=UTC)
    assert ctx.format_time(noon_utc) == "21:05"  # Tokyo is UTC+9
    assert ctx.format_datetime("2026-12-13T20:05:00+00:00") == "2026-12-14 05:05"
    assert ctx.local(noon_utc).utcoffset().total_seconds() == 9 * 3600
    assert ctx.format_time(ctx.morning) == "06:15"
    assert ctx.morning == time(6, 15, tzinfo=ctx.tz)
    assert ctx.temp(50) == "10°C"
    assert ctx.degree_sign == "°C"
    assert ctx.now().utcoffset().total_seconds() == 9 * 3600

    us = UserContext(owner="user:bob@example.com", preferences=Preferences())
    assert us.format_time(time(18, 30)) == "6:30 pm"
    assert us.format_datetime("2026-12-13T20:05:00+00:00") == "2026-12-13 8:05 pm"
    assert us.temp(50) == "50°F"
    assert us.tz.key == "UTC"


def test_user_context_drives_weather_lookup_and_summary(tmp_path):
    ctx = _alice_context(tmp_path)
    asked = []

    def get(url, params=None):
        asked.append(url)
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

    place = ctx.place(get)
    assert asked == ["https://api.zippopotam.us/us/02108"]
    assert place.name == "Boston, MA"

    day = date(2026, 12, 13)
    wx = ctx.day_weather(hourly(day, temp=50), day)
    assert wx.units == "metric"
    assert "10°C" in wx.line()
    assert "08:00 10°C" in wx.hours and "am" not in wx.hours

    # City lookups from settings constrain the search to the user's saved country.
    seen_params: list[dict] = []

    def city_get(url, params=None):
        seen_params.append(dict(params or {}))
        return {
            "results": [
                {
                    "name": "London",
                    "admin1": "England",
                    "country": "United Kingdom",
                    "country_code": "GB",
                    "latitude": 51.5,
                    "longitude": -0.12,
                },
                {
                    "name": "London",
                    "admin1": "Ontario",
                    "country": "Canada",
                    "country_code": "CA",
                    "latitude": 42.98,
                    "longitude": -81.25,
                },
            ]
        }

    ca_ctx = UserContext(
        owner=f"user:{ALICE}",
        preferences=Preferences(location="London", country="CA"),
    )
    ca_place = ca_ctx.place(city_get)
    assert seen_params == [
        {"name": "London", "count": 10, "language": "en", "format": "json", "countryCode": "CA"}
    ]
    assert ca_place.name == "London, Ontario"


def test_user_context_feeds_preference_aware_prompts(tmp_path):
    ctx = _alice_context(tmp_path)
    day = date(2026, 12, 13)
    outfit_ctx = ctx.outfit_context(day, weather=ctx.day_weather(hourly(day, temp=50), day))
    assert outfit_ctx.place == "02108"
    assert outfit_ctx.style == "smart casual"
    prompt = outfit_prompt(outfit_ctx, [], [], restricted=False)
    assert "Location: 02108" in prompt
    assert "°C" in prompt
    assert "Intended style: smart casual" in prompt
    about = next(line for line in prompt.splitlines() if line.startswith("About the user:"))
    for text in ("relaxed tailored", "runs cold", "navy, olive, cream", "natural fibers"):
        assert text in about

    # Shared CLI code paths read a Config: the user's settings replace the host's.
    config = ctx.apply_to(load_config(tmp_path, env={"OUTFIT_ZIP": "10001"}))
    assert (config.zip, config.country, config.units, config.clock) == (
        "02108",
        "US",
        "metric",
        "24",
    )
    assert config.tz.key == "Asia/Tokyo"
    assert "natural fibers" in config.profile
