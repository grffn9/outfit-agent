"""Offline tests for web trip packing: trips planned from the user's closet, preferences and
own AI key, forecast weather within the 16-day horizon and past years' weather beyond it,
checked model answers, per-user isolation and CSRF. Weather and model calls go to fakes;
nothing touches the network or the user's `data/`."""

from __future__ import annotations

import calendar
import html
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from outfit_agent import weather, web, web_trips
from outfit_agent.access import AccessVerifier, Identity, SigningKeys
from outfit_agent.http import FetchError
from outfit_agent.secrets_box import SecretBox
from outfit_agent.web_closet import UserCloset
from outfit_agent.web_store import WebStorage
from outfit_agent.web_trips import (
    FAILED_NOTE,
    KEY_ERROR_NOTE,
    NO_KEY_NOTE,
    NO_WEATHER_NOTE,
    Trips,
    weather_basis,
)
from tests.test_web import FakeCerts, Key, as_user, good_env
from tests.test_web_closet import FakeProviders

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORIGIN = "http://testserver"
SECRET = "web-trips-test-secret-key-at-least-32-characters"
ALICE_KEY = "sk-alice-openai-key-for-trip-tests-123456"

WARDROBE = [
    {"name": "Navy Oxford Shirt", "category": "top", "colors": ["navy"], "formality": 3},
    {"name": "White Poplin Shirt", "category": "top", "colors": ["white"], "formality": 3},
    {"name": "Charcoal Cardigan", "category": "layer", "warmth": 3, "formality": 3},
    {"name": "Olive Waterproof Shell", "category": "outerwear", "warmth": 3, "waterproof": True},
    {"name": "Khaki Chinos", "category": "bottom", "formality": 3},
    {"name": "Brown Boots", "category": "shoes", "warmth": 3, "formality": 3, "waterproof": True},
]


def _today() -> date:
    return datetime.now(UTC).date()  # the seeded users' timezone is UTC


def _days(start: date, end: date) -> list[str]:
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def pack_answer(start: date, end: date, **extra: object) -> dict:
    return {
        "pack": ["TOP-001", "TOP-002", "BTM-001"],
        "wear_travel": ["OUT-001", "SHO-001"],
        "days": [
            {"date": d, "items": ["TOP-001", "BTM-001", "SHO-001"], "note": "Layer up"}
            for d in _days(start, end)
        ],
        "missing": ["suit: nothing formal enough for the wedding"],
        "tips": ["Roll shirts to save space."],
        **extra,
    }


class FakeWeather:
    """Stands in for `http.get_json`: place search, daily forecast and the archive, recording
    which service each call went to."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail = False
        self.broken = ""  # one service's URL that fails while the rest answer

    def services(self) -> list[str]:
        out = []
        for url, _ in self.calls:
            if url == weather.FORECAST_URL:
                out.append("forecast")
            elif url == weather.ARCHIVE_URL:
                out.append("archive")
            else:
                out.append("place")
        return out

    def __call__(self, url: str, params: dict | None = None):
        params = dict(params or {})
        self.calls.append((url, params))
        if self.fail or url == self.broken:
            raise FetchError("HTTP 503 from open-meteo")
        if url == weather.GEOCODE_URL:
            return {
                "results": [
                    {
                        "name": "Burlington",
                        "admin1": "Vermont",
                        "country_code": "US",
                        "country": "United States",
                        "latitude": 44.48,
                        "longitude": -73.21,
                    }
                ]
            }
        start = date.fromisoformat(params["start_date"])
        end = date.fromisoformat(params["end_date"])
        days = _days(start, end)
        n = len(days)
        archive = url == weather.ARCHIVE_URL
        if archive and end >= _today():
            raise FetchError("HTTP 400 from open-meteo archive: future dates have no observations")
        daily = {
            "time": days,
            "temperature_2m_max": [36.0 if archive else 58.0] * n,
            "temperature_2m_min": [28.0 if archive else 45.0] * n,
            "apparent_temperature_max": [30.0 if archive else 55.0] * n,
            "apparent_temperature_min": [22.0 if archive else 41.0] * n,
            "precipitation_sum": [0.1] * n,
            "snowfall_sum": [0.5 if archive else 0.0] * n,
            "wind_speed_10m_max": [10.0] * n,
            "weather_code": [71 if archive else 3] * n,
        }
        if not archive:
            daily["precipitation_probability_max"] = [20] * n
            daily["uv_index_max"] = [2.0] * n
        return {"daily": daily}


@pytest.fixture(scope="module")
def rsa_key() -> Key:
    return Key("trips-k1")


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "web-data"


@pytest.fixture
def providers() -> FakeProviders:
    return FakeProviders({})


@pytest.fixture
def wx() -> FakeWeather:
    return FakeWeather()


def _app(tmp_path, data_dir, rsa_key, llm_post, weather_get, *, secret: str = SECRET) -> TestClient:
    env = good_env(APP_SECRET_KEY=secret, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    keys = SigningKeys(settings.access.certs_url, fetch=FakeCerts(rsa_key))
    app = web.create_app(
        settings,
        AccessVerifier(settings.access, keys),
        llm_post=llm_post,
        weather_get=weather_get,
    )
    return TestClient(app, base_url=ORIGIN, follow_redirects=False)


@pytest.fixture
def client(tmp_path, data_dir, rsa_key, providers, wx) -> TestClient:
    return _app(tmp_path, data_dir, rsa_key, providers, wx)


def _storage(data_dir: Path, email: str = ALICE):
    return WebStorage(data_dir, SecretBox(SECRET)).for_user(Identity(kind="user", email=email))


def _seed(data_dir: Path, email: str = ALICE, key: bool = True, **prefs: str) -> None:
    store = _storage(data_dir, email)
    closet = UserCloset(store)
    for fields in WARDROBE:
        closet.add(fields)
    store.save_preferences({"location": "02108", "timezone": "UTC", **prefs})
    if key:
        store.add_key("openai", ALICE_KEY)


def _token(client: TestClient, headers: dict, path: str = "/trips") -> str:
    page = client.get(path, headers=headers)
    assert page.status_code == 200, page.text
    return re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)


def _post(client: TestClient, headers: dict, path: str, data: dict | None = None):
    token = _token(client, headers)
    return client.post(
        path, data={**(data or {}), "csrf_token": token}, headers={**headers, "Origin": ORIGIN}
    )


def _plan(client: TestClient, headers: dict, start: date, end: date, **fields: str):
    data = {
        "destination": "Burlington, VT",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "plans": "formal wedding Saturday, brewery tour Sunday",
        **fields,
    }
    return _post(client, headers, "/trips", data)


def _trip_url(res) -> str:
    assert res.status_code == 303, res.text
    url = res.headers["location"]
    assert re.fullmatch(r"/trips/[0-9a-f]{16}", url), url
    return url


def _prompt(call: dict) -> str:
    return json.dumps(call["body"])


# ---- the trips page --------------------------------------------------------------------------


def test_trips_section_is_linked_and_pack_redirects(client, rsa_key, data_dir):
    _seed(data_dir)
    alice = as_user(rsa_key)
    home = client.get("/", headers=alice).text
    assert 'href="/trips"' in home and "Trip packing will appear" not in home
    res = client.get("/pack", headers=alice)
    assert res.status_code == 303 and res.headers["location"] == "/trips"
    page = client.get("/trips", headers=alice).text
    for name in ("destination", "start", "end", "plans", "carry_on", "style", "csrf_token"):
        assert f'name="{name}"' in page, name
    assert 'action="/trips"' in page and "No trips yet." in page


def test_near_trip_uses_the_forecast_the_users_key_closet_and_preferences(
    client, rsa_key, data_dir, providers, wx
):
    _seed(data_dir, style="dark academia", fit="relaxed", colors="navy, olive")
    alice = as_user(rsa_key)
    start, end = _today() + timedelta(days=3), _today() + timedelta(days=5)
    providers.answer = pack_answer(start, end)
    url = _trip_url(_plan(client, alice, start, end, carry_on="1"))

    assert set(wx.services()) == {"place", "forecast"}  # within 16 days: no archive
    forecast = [p for u, p in wx.calls if u == weather.FORECAST_URL]
    assert forecast[0]["start_date"] == start.isoformat()
    assert forecast[0]["end_date"] == end.isoformat()

    assert len(providers.calls) == 1
    call = providers.calls[0]
    assert ALICE_KEY in str(call["headers"])
    assert "tools" not in call["body"]
    prompt = _prompt(call)
    for expected in (
        "Burlington, Vermont",
        "formal wedding Saturday",
        "Carry-on only",
        "dark academia",
        "relaxed",
        "navy, olive",
        "TOP-001",
        "OUT-001",
        start.isoformat(),
        end.isoformat(),
    ):
        assert expected in prompt, expected

    page = client.get(url, headers=alice).text
    assert "Packing for Burlington, Vermont" in page
    assert "Burlington, VT" in page and "formal wedding Saturday" in page
    assert "carry-on only" in page
    assert "the forecast for your destination" in page
    # The packing list, the transit outfit, each day's outfit and the gaps.
    assert "Pack (3)" in page and "White Poplin Shirt (TOP-002)" in page
    transit = page.split('id="transit"')[1].split("</ul>")[0]
    assert "Olive Waterproof Shell (OUT-001)" in transit and "Brown Boots (SHO-001)" in transit
    for day in _days(start, end):
        assert day in page
    assert "Navy Oxford Shirt (TOP-001), Khaki Chinos (BTM-001), Brown Boots (SHO-001)" in page
    assert "suit: nothing formal enough for the wedding" in page
    assert "Roll shirts to save space." in page
    assert "Packed by your openai key" in page


def test_far_trip_uses_past_years_weather_from_the_archive(
    client, rsa_key, data_dir, providers, wx
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start, end = _today() + timedelta(days=28), _today() + timedelta(days=30)
    providers.answer = pack_answer(start, end, missing=[])
    url = _trip_url(_plan(client, alice, start, end, plans="museum walk"))

    services = wx.services()
    assert "forecast" not in services  # beyond 16 days: never the forecast
    assert services.count("archive") == weather.CLIMATE_YEARS
    for _, params in (c for c in wx.calls if c[0] == weather.ARCHIVE_URL):
        yr = int(params["start_date"][:4])
        assert yr < start.year
        expected = (
            date(yr, 2, 28)
            if (start.month, start.day) == (2, 29) and not calendar.isleap(yr)
            else start.replace(year=yr)
        )
        assert params["start_date"] == expected.isoformat()  # the same dates, past years
    prompt = _prompt(providers.calls[0])
    assert "based on past years" in prompt

    page = client.get(url, headers=alice).text
    assert "typical for these dates, from past years" in page
    assert "days out, beyond the forecast" in page
    assert "based on past years" in page
    assert "Your closet covers this trip." in page


def test_trip_over_a_year_away_uses_archive_weather(client, rsa_key, data_dir, providers, wx):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=367)
    providers.answer = pack_answer(start, start, missing=[])
    url = _trip_url(_plan(client, alice, start, start, plans="anniversary dinner"))

    services = wx.services()
    assert "forecast" not in services
    assert services.count("archive") == weather.CLIMATE_YEARS
    for url_called, params in wx.calls:
        if url_called == weather.ARCHIVE_URL:
            assert date.fromisoformat(params["end_date"]) < _today()
    page = client.get(url, headers=alice).text
    assert "typical for these dates, from past years" in page
    assert html.escape(NO_WEATHER_NOTE) not in page


def test_trip_six_years_away_uses_observed_archive_weather(
    client, rsa_key, data_dir, providers, wx
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=365 * 6 + 10)
    end = start + timedelta(days=2)
    providers.answer = pack_answer(start, end, missing=[])
    url = _trip_url(_plan(client, alice, start, end, plans="eclipse trip"))

    services = wx.services()
    assert "forecast" not in services
    assert services.count("archive") == weather.CLIMATE_YEARS
    for url_called, params in wx.calls:
        if url_called == weather.ARCHIVE_URL:
            assert date.fromisoformat(params["end_date"]) < _today()
    page = client.get(url, headers=alice).text
    assert "typical for these dates, from past years" in page
    assert html.escape(NO_WEATHER_NOTE) not in page


def test_feb_29_trip_uses_feb_28_in_non_leap_archive_years(
    client, rsa_key, data_dir, providers, wx
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    today = _today()
    cutoff = today + timedelta(days=weather.FORECAST_HORIZON + 1)
    leap_year = next(
        y
        for y in range(cutoff.year, cutoff.year + 9)
        if calendar.isleap(y) and date(y, 2, 29) >= cutoff
    )
    start, end = date(leap_year, 2, 29), date(leap_year, 3, 1)
    providers.answer = pack_answer(start, end, missing=[])
    _trip_url(_plan(client, alice, start, end))

    latest_year = today.year if date(today.year, 3, 1) < today else today.year - 1
    archive_starts = {
        params["start_date"] for url, params in wx.calls if url == weather.ARCHIVE_URL
    }
    assert archive_starts == {
        date(yr, 2, 29).isoformat() if calendar.isleap(yr) else date(yr, 2, 28).isoformat()
        for yr in range(latest_year - weather.CLIMATE_YEARS + 1, latest_year + 1)
    }


def test_trip_across_the_horizon_mixes_forecast_and_past_years(
    client, rsa_key, data_dir, providers, wx
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=weather.FORECAST_HORIZON - 1)
    end = start + timedelta(days=3)
    providers.answer = pack_answer(start, end)
    page = client.get(_trip_url(_plan(client, alice, start, end)), headers=alice).text
    forecast = [p for u, p in wx.calls if u == weather.FORECAST_URL]
    archive = [p for u, p in wx.calls if u == weather.ARCHIVE_URL]
    horizon = _today() + timedelta(days=weather.FORECAST_HORIZON)
    assert forecast == [forecast[0]] and forecast[0]["end_date"] == horizon.isoformat()
    assert len(archive) == weather.CLIMATE_YEARS
    assert "then typical weather from past years" in page


@pytest.mark.parametrize("broken", [weather.FORECAST_URL, weather.ARCHIVE_URL])
def test_trip_keeps_the_weather_that_loaded_and_names_the_missing_days(
    client, rsa_key, data_dir, providers, wx, broken
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    horizon = _today() + timedelta(days=weather.FORECAST_HORIZON)
    start, end = horizon - timedelta(days=1), horizon + timedelta(days=2)
    providers.answer = pack_answer(start, end)
    wx.broken = broken
    page = client.get(_trip_url(_plan(client, alice, start, end)), headers=alice).text
    if broken == weather.FORECAST_URL:
        first, last, kept = start, horizon, "typical for these dates, from past years"
    else:
        first, last, kept = horizon + timedelta(days=1), end, "the forecast for your destination"
    assert f"There was no weather for {first:%b} {first.day} to {last:%b} {last.day}" in page
    assert kept in page and html.escape(NO_WEATHER_NOTE) not in page
    assert "days out, beyond the forecast" not in page  # the trip isn't: part of the weather failed
    assert _prompt(providers.calls[0]).count("weather unknown") == 2


def test_weather_basis_names_where_the_weather_came_from():
    def day(typical: bool) -> weather.DayWeather:
        return weather.DayWeather(
            "2026-12-20", 30, 40, 25, 35, None, 0, 0, 5, None, "", typical=typical
        )

    assert weather_basis([]) == ""
    assert weather_basis([day(False)]) == "forecast"
    assert weather_basis([day(True), day(True)]) == "typical"
    assert weather_basis([day(False), day(True)]) == "mixed"


def test_saved_trips_are_listed_and_revisited_without_new_requests(
    client, rsa_key, data_dir, providers, wx
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start, end = _today() + timedelta(days=2), _today() + timedelta(days=4)
    providers.answer = pack_answer(start, end)
    url = _trip_url(_plan(client, alice, start, end))
    weather_calls, model_calls = len(wx.calls), len(providers.calls)
    listing = client.get("/trips", headers=alice).text
    assert f'href="{url}"' in listing and "Burlington, VT" in listing
    page = client.get(url, headers=alice).text
    assert "Khaki Chinos (BTM-001)" in page and start.isoformat() in page
    assert len(wx.calls) == weather_calls and len(providers.calls) == model_calls


# ---- checked answers and the offline rules ----------------------------------------------------


def test_trip_answers_are_checked_against_the_closet_and_fall_back_to_rules(
    client, rsa_key, data_dir, providers
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start, end = _today() + timedelta(days=1), _today() + timedelta(days=2)
    providers.answer = {
        "pack": ["TOP-001", "TOP-999"],
        "wear_travel": ["OUT-777"],
        "days": [],
        "missing": ["Made-up gap"],
    }
    page = client.get(_trip_url(_plan(client, alice, start, end)), headers=alice).text
    assert len(providers.calls) == 2  # one retry after check_plan refused it
    assert "TOP-999" not in page and "OUT-777" not in page and "Made-up gap" not in page
    assert html.escape(FAILED_NOTE) in page and "Packed by the offline rules" in page
    # The rules still plan every day from the closet, and say they can't read the plans.
    for day in _days(start, end):
        assert day in page
    assert "can&#x27;t read your plans" in page


def test_without_a_key_trips_use_the_offline_rules(client, rsa_key, data_dir, providers, wx):
    _seed(data_dir, key=False)
    alice = as_user(rsa_key)
    start, end = _today() + timedelta(days=1), _today() + timedelta(days=3)
    page = client.get(_trip_url(_plan(client, alice, start, end)), headers=alice).text
    assert providers.calls == []
    assert html.escape(NO_KEY_NOTE) in page and "Packed by the offline rules" in page
    assert "forecast" in wx.services()


def test_undecryptable_key_reports_key_error_instead_of_missing_key(
    tmp_path, rsa_key, data_dir, providers, wx
):
    _seed(data_dir, key=True)
    # Re-open the app with a different APP_SECRET_KEY so the saved key cannot be decrypted.
    alice = as_user(rsa_key)
    start, end = _today() + timedelta(days=1), _today() + timedelta(days=3)
    with _app(
        tmp_path,
        data_dir,
        rsa_key,
        providers,
        wx,
        secret="a-different-secret-key-at-least-32-characters",
    ) as other_client:
        res = _plan(other_client, alice, start, end)
        page = other_client.get(_trip_url(res), headers=alice).text
    assert providers.calls == []
    assert html.escape(KEY_ERROR_NOTE) in page
    assert html.escape(NO_KEY_NOTE) not in page
    assert "Packed by the offline rules" in page


def test_without_weather_the_trip_is_still_planned_with_a_note(
    client, rsa_key, data_dir, providers, wx
):
    _seed(data_dir)
    wx.fail = True
    alice = as_user(rsa_key)
    start, end = _today() + timedelta(days=1), _today() + timedelta(days=2)
    providers.answer = pack_answer(start, end)
    page = client.get(_trip_url(_plan(client, alice, start, end)), headers=alice).text
    assert html.escape(NO_WEATHER_NOTE) in page and "Packed by your openai key" in page
    assert "weather unknown" in _prompt(providers.calls[0])


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"destination": ""}, "Enter where you"),
        ({"start": "next week"}, "as YYYY-MM-DD"),
        ({"start": "2000-01-01", "end": "2000-01-02"}, "start today or later"),
        ({"end": "START_MINUS_1"}, "end on or after the day it starts"),
        ({"end": "START_PLUS_40"}, "limited to 31 days"),
        ({"plans": "x" * 501}, "500 characters or fewer"),
    ],
)
def test_bad_trip_input_is_shown_on_the_form(client, rsa_key, data_dir, providers, fields, message):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=5)
    data = {"destination": "Burlington", "start": start.isoformat(), "end": start.isoformat()}
    for key, value in fields.items():
        if value == "START_MINUS_1":
            value = (start - timedelta(days=1)).isoformat()
        elif value == "START_PLUS_40":
            value = (start + timedelta(days=40)).isoformat()
        data[key] = value
    res = _post(client, alice, "/trips", data)
    assert res.status_code == 422
    assert message in html.unescape(res.text)
    assert 'aria-invalid="true"' in res.text
    assert providers.calls == []
    assert "No trips yet." in client.get("/trips", headers=alice).text


def test_an_empty_closet_cant_be_packed(client, rsa_key, data_dir):
    _storage(data_dir).save_preferences({"location": "02108", "timezone": "UTC"})
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=1)
    res = _plan(client, alice, start, start)
    assert res.status_code == 409 and "nothing available to pack" in res.text


# ---- isolation and CSRF --------------------------------------------------------------------


def test_another_users_trips_are_not_found(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    _seed(data_dir, BOB, key=False)
    alice, bob = as_user(rsa_key), as_user(rsa_key, BOB)
    start, end = _today() + timedelta(days=2), _today() + timedelta(days=4)
    providers.answer = pack_answer(start, end)
    url = _trip_url(_plan(client, alice, start, end, plans="Alice secret retreat"))

    bob_trips = client.get("/trips", headers=bob).text
    assert url not in bob_trips and "Alice secret retreat" not in bob_trips
    res = client.get(url, headers=bob)
    assert res.status_code == 404 and "Alice" not in res.text
    res = _post(client, bob, f"{url}/delete")
    assert res.status_code == 404
    assert "Alice secret retreat" in client.get(url, headers=alice).text  # untouched

    # Bob's own trip lives in his own store and is a 404 for Alice.
    bob_url = _trip_url(_plan(client, bob, start, end, plans="Bob surf week"))
    assert client.get(bob_url, headers=alice).status_code == 404
    assert "Bob surf week" not in client.get("/trips", headers=alice).text

    # A request naming another user is refused outright.
    assert client.get(f"/trips?user={BOB}", headers=alice).status_code == 403
    assert client.get(f"{url}?owner={BOB}", headers=alice).status_code == 403
    res = _plan(client, alice, start, end, owner=BOB)
    assert res.status_code == 403


def test_every_trip_write_needs_a_csrf_token_and_same_origin(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=1)
    providers.answer = pack_answer(start, start)
    url = _trip_url(_plan(client, alice, start, start))
    fields = {"destination": "Boston", "start": start.isoformat(), "end": start.isoformat()}
    for path in ("/trips", f"{url}/delete"):
        no_token = client.post(path, data=fields, headers={**alice, "Origin": ORIGIN})
        assert no_token.status_code == 403, path
        token = _token(client, alice)
        cross = client.post(
            path,
            data={**fields, "csrf_token": token},
            headers={**alice, "Origin": "https://evil.example"},
        )
        assert cross.status_code == 403, path
    assert client.get(url, headers=alice).status_code == 200  # nothing was deleted
    assert len(providers.calls) == 1  # and nothing more was planned


def test_deleting_a_trip(client, rsa_key, data_dir, providers):
    _seed(data_dir)
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=1)
    providers.answer = pack_answer(start, start)
    url = _trip_url(_plan(client, alice, start, start))
    res = _post(client, alice, f"{url}/delete")
    assert res.status_code == 303 and res.headers["location"] == "/trips?notice=deleted"
    assert client.get(url, headers=alice).status_code == 404
    assert "Trip deleted." in client.get("/trips?notice=deleted", headers=alice).text
    assert _post(client, alice, f"{url}/delete").status_code == 404


def test_keys_used_for_trips_are_redacted_from_logs(tmp_path, data_dir, rsa_key, caplog):
    _seed(data_dir)
    leaky = logging.getLogger("outfit_agent.web_trips")
    start = _today() + timedelta(days=1)

    def logging_post(url: str, data: bytes, headers: dict, **kw: object) -> bytes:
        leaky.warning("calling %s with %s", url, headers["Authorization"])
        return FakeProviders(pack_answer(start, start))(url, data, headers, **kw)

    test = _app(tmp_path, data_dir, rsa_key, logging_post, FakeWeather())
    with caplog.at_level(logging.WARNING, logger="outfit_agent.web_trips"):
        res = _plan(test, as_user(rsa_key), start, start)
    assert res.status_code == 303
    assert "calling https://api.openai.com" in caplog.text
    assert ALICE_KEY not in caplog.text and "[REDACTED]" in caplog.text


def test_user_trips_without_the_web_app(data_dir, providers):
    """The service layer on its own: one user's trips, the user's own key, checked plans."""
    _seed(data_dir)
    start, end = _today() + timedelta(days=20), _today() + timedelta(days=21)
    providers.answer = pack_answer(start, end)
    wx = FakeWeather()
    service = Trips(
        WebStorage(data_dir, SecretBox(SECRET)),
        _storage(data_dir).catalog,
        weather_get=wx,
        llm_post=providers,
    )
    trips = service.for_user(Identity(kind="user", email=ALICE))
    saved = trips.plan(
        {"destination": "Burlington", "start": start.isoformat(), "end": end.isoformat()}
    )
    assert saved.basis == "typical" and all(w.typical for w in saved.weather)
    assert saved.plan.wear_travel == ["OUT-001", "SHO-001"]
    assert [d.day for d in saved.plan.days] == _days(start, end)
    again = trips.trip(saved.ref)
    assert again.plan.pack == saved.plan.pack and again.basis == "typical"
    bob = service.for_user(Identity(kind="user", email=BOB))
    assert bob.trips() == []


def test_trips_list_paginates_past_fifty_saved_trips(tmp_path, data_dir, rsa_key):
    _seed(data_dir, key=False)
    test = _app(tmp_path, data_dir, rsa_key, None, FakeWeather())
    alice = as_user(rsa_key)
    user_trips = Trips(
        WebStorage(data_dir, SecretBox(SECRET)),
        _storage(data_dir).catalog,
        weather_get=FakeWeather(),
    ).for_user(Identity(kind="user", email=ALICE))
    near_start = _today() + timedelta(days=1)
    near = user_trips.plan(
        {
            "destination": "Nearer City",
            "start": near_start.isoformat(),
            "end": near_start.isoformat(),
        }
    )
    later_start = _today() + timedelta(days=5)
    for i in range(50):
        user_trips.plan(
            {
                "destination": f"Later City {i}",
                "start": later_start.isoformat(),
                "end": later_start.isoformat(),
            }
        )
    page1 = test.get("/trips", headers=alice)
    assert page1.status_code == 200
    assert "Page 1 of 2" in page1.text
    assert 'href="/trips?page=2"' in page1.text
    assert f"/trips/{near.ref}" not in page1.text

    page2 = test.get("/trips?page=2", headers=alice)
    assert page2.status_code == 200
    assert "Page 2 of 2" in page2.text
    assert 'href="/trips"' in page2.text
    assert "Nearer City" in page2.text and f"/trips/{near.ref}" in page2.text


def test_offline_trips_use_the_saved_warmth_and_colors(client, rsa_key, data_dir, monkeypatch):
    _seed(data_dir, key=False, warmth="runs_cold", colors="navy, olive")
    trips = []
    plan_trip = web_trips.plan_trip
    monkeypatch.setattr(
        web_trips, "plan_trip", lambda trip, *args: trips.append(trip) or plan_trip(trip, *args)
    )
    start = _today() + timedelta(days=1)
    _trip_url(_plan(client, as_user(rsa_key), start, start))
    assert trips[0].feels_shift < 0
    assert [c.strip() for c in trips[0].colors] == ["navy", "olive"]
