from datetime import date, timedelta

import pytest

from outfit_agent import http, weather
from tests.conftest import hourly


def test_summary_covers_only_the_hours_out():
    day = date(2026, 11, 24)
    raw = hourly(day, temp=40, feels=33, chance=10)
    raw["hourly"]["temperature_2m"][15] = 52  # 3pm high
    raw["hourly"]["precipitation_probability"][17] = 70
    raw["hourly"]["temperature_2m"][3] = 20  # 3am: asleep, ignored
    w = weather.summarize_day(raw, day, 7, 22)
    assert (w.temp_low, w.temp_high, w.feels_low) == (40, 52, 33)
    assert w.precip_chance == 70 and w.wet
    assert "8am 40°F" in w.hours and "4pm 40°F" in w.hours
    assert "70% chance of precipitation" in w.line()


def test_24_hour_clock_labels():
    day = date(2026, 11, 24)
    w = weather.summarize_day(hourly(day, temp=40), day, 7, 22, clock="24")
    assert w.hours == "08:00 40°F, 12:00 40°F, 16:00 40°F, 20:00 40°F"


def test_12_hour_clock_is_the_default():
    day = date(2026, 11, 24)
    w = weather.summarize_day(hourly(day, temp=40), day, 7, 22)
    assert w.hours == "8am 40°F, 12pm 40°F, 4pm 40°F, 8pm 40°F"
    assert weather.summarize_day(hourly(day, temp=40), day, 7, 22, clock="12").hours == w.hours


def test_24_hour_clock_pads_hours_when_marks_are_missing():
    day = date(2026, 11, 24)
    w = weather.summarize_day(hourly(day, temp=40), day, 0, 3, clock="24")
    assert w.hours.startswith("00:00 40°F") and "am" not in w.hours


def test_summary_needs_hours_for_that_day():
    with pytest.raises(weather.WeatherError):
        weather.summarize_day(hourly(date(2026, 11, 24), 40), date(2026, 11, 25))


def test_zip_lookup_uses_zippopotam():
    def get(url, params=None):
        assert url == "https://api.zippopotam.us/us/05401"
        return {
            "places": [
                {
                    "place name": "Burlington",
                    "state abbreviation": "VT",
                    "latitude": "44.4759",
                    "longitude": "-73.2121",
                }
            ]
        }

    place = weather.geocode("05401", get=get)
    assert (place.name, place.lat, place.lon) == ("Burlington, VT", 44.4759, -73.2121)


def test_unknown_zip_falls_back_to_name_search():
    def get(url, params=None):
        if "zippopotam" in url:
            raise http.FetchError("HTTP 404")
        assert params["countryCode"] == "US"
        return {
            "results": [
                {"name": "Bar Harbor", "admin1": "Maine", "latitude": 44.4, "longitude": -68.2}
            ]
        }

    assert weather.geocode("04660", get=get).name == "Bar Harbor, Maine"


def test_city_and_state_picks_the_right_state():
    def get(url, params=None):
        assert params["name"] == "Portland"
        return {
            "results": [
                {
                    "name": "Portland",
                    "admin1": "Oregon",
                    "country": "United States",
                    "latitude": 45.5,
                    "longitude": -122.7,
                },
                {
                    "name": "Portland",
                    "admin1": "Maine",
                    "country": "United States",
                    "latitude": 43.7,
                    "longitude": -70.3,
                },
            ]
        }

    assert weather.geocode("Portland, ME", get=get).name == "Portland, Maine"


def _found(name, admin1, country, code, **more):
    more |= {"admin1": admin1, "country": country, "country_code": code}
    return {"name": name, "latitude": 1.0, "longitude": 2.0, **more}


CITIES = [
    _found("Portland", "Oregon", "United States", "US"),
    _found("Portland", "Maine", "United States", "US", admin2="Cumberland"),
    _found("Portland", "Victoria", "Australia", "AU"),
    _found("London", "England", "United Kingdom", "GB"),
    _found("London", "Ontario", "Canada", "CA"),
    _found("Paris", "Texas", "United States", "US"),
    _found("Paris", "Île-de-France", "France", "FR"),
]


def find_city(url, params=None):
    """The place search over CITIES, narrowed by country the way Open-Meteo does it."""
    assert url == weather.GEOCODE_URL
    only = params.get("countryCode")
    hits = [c for c in CITIES if c["name"] == params["name"]]
    return {"results": [c for c in hits if only in (None, c["country_code"])]}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Portland, Maine", "Portland, Maine"),
        ("Portland, ME", "Portland, Maine"),
        ("Portland, Maine, USA", "Portland, Maine"),
        ("Portland, me, u.s.a.", "Portland, Maine"),
        ("Portland, Cumberland, ME, US", "Portland, Maine"),
        ("Portland,, Maine,", "Portland, Maine"),
        ("Portland, VIC, Australia", "Portland, Victoria"),
        ("London, UK", "London, England"),
        ("London, England, Great Britain", "London, England"),
        ("London, ON", "London, Ontario"),
        ("London, ON, CA", "London, Ontario"),  # CA here is Canada, not California
        ("Paris, Ile de France, France", "Paris, Île-de-France"),
        ("Portland", "Portland, Oregon"),  # no qualifier: the best-known one
    ],
)
def test_every_part_after_the_city_is_matched(query, expected):
    assert weather.geocode(query, get=find_city).name == expected


@pytest.mark.parametrize(
    ("query", "unmatched"),
    [
        ("Portland, VT", "VT"),
        ("Portland, VT, USA", "VT"),
        ("Portland, Maine, France", "France"),
        ("Portland, Nowhere", "Nowhere"),
        ("Portland, ?", "?"),
    ],
)
def test_a_qualifier_no_result_matches_is_an_error(query, unmatched):
    with pytest.raises(weather.WeatherError) as e:
        weather.geocode(query, get=find_city)
    assert f"no 'Portland' found in '{unmatched}'" in str(e.value)


def test_a_qualified_search_looks_past_the_ten_best_known_places():
    towns = [_found("Springfield", f"State {n}", "United States", "US") for n in range(20)]
    towns.append(_found("Springfield", "Vermont", "United States", "US"))

    def get(url, params=None):
        return {"results": towns[: params["count"]]}

    assert weather.geocode("Springfield, VT", get=get).name == "Springfield, Vermont"


def test_place_keys_keep_home_only_lookups_apart():
    assert weather.place_key("Paris", "US") == weather.place_key(" paris ", "US")
    assert weather.place_key("Paris", "US") != weather.place_key("Paris", "FR")
    # A home in Paris, Texas must not answer for a trip to Paris.
    assert weather.place_key("Paris", "US") != weather.place_key("Paris", "US", country_only=True)


def zippopotam(place, country, state="", abbreviation=""):
    return {
        "country": country,
        "places": [
            {
                "place name": place,
                "state": state,
                "state abbreviation": abbreviation,
                "latitude": "52.5",
                "longitude": "13.4",
            }
        ],
    }


def test_non_us_postal_code_uses_zippopotam():
    def get(url, params=None):
        assert url == "https://api.zippopotam.us/de/10115"
        return zippopotam("Berlin", "Germany", "Berlin", "BE")

    place = weather.geocode("10115", "DE", get=get)
    assert (place.name, place.lat, place.lon) == ("Berlin, Germany", 52.5, 13.4)


@pytest.mark.parametrize(
    ("country", "code", "path"),
    [
        ("GB", "SW1A 1AA", "gb/SW1A"),  # Zippopotam only knows the first half of these
        ("GB", "m1 1ae", "gb/M1"),
        ("UK", "SW1A", "gb/SW1A"),
        ("CA", "M5V 3L9", "ca/M5V"),
        ("NL", "1012 AB", "nl/1012"),
        ("JP", "100-0001", "jp/100-0001"),
        ("CZ", "100 00", "cz/100%2000"),
    ],
)
def test_postal_codes_are_sent_in_the_form_zippopotam_knows(country, code, path):
    urls = []

    def get(url, params=None):
        urls.append(url)
        return zippopotam("Somewhere", "Somewhere Land")

    assert weather.geocode(code, country, get=get).name == "Somewhere, Somewhere Land"
    assert urls == [f"https://api.zippopotam.us/{path}"]


def test_long_postal_area_names_are_shortened():
    def get(url, params=None):
        return zippopotam("Downtown Toronto (CN Tower / King and Spadina)", "Canada", "Ontario")

    assert weather.geocode("M5V", "CA", get=get).name == "Downtown Toronto, Canada"


def test_unknown_non_us_postal_code_falls_back_to_place_search():
    seen = []

    def get(url, params=None):
        if "zippopotam" in url:
            raise http.FetchError("HTTP 404")
        seen.append(params)
        return {
            "results": [
                {"name": "Dublin 2", "country": "Ireland", "latitude": 53.3, "longitude": -6.2}
            ]
        }

    assert weather.geocode("D02 X285", "IE", get=get).name == "Dublin 2, Ireland"
    assert seen[0]["name"] == "D02 X285" and seen[0]["countryCode"] == "IE"


def test_place_names_abroad_skip_the_postal_lookup():
    def get(url, params=None):
        assert "zippopotam" not in url
        assert "countryCode" not in params  # a trip from Germany can go anywhere
        return {
            "results": [{"name": "Paris", "country": "France", "latitude": 48.9, "longitude": 2.3}]
        }

    assert weather.geocode("Paris, France", "DE", get=get).name == "Paris, France"


@pytest.mark.parametrize(
    ("query", "home", "expected"),
    [
        ("Berlin, DE", "DE", "Berlin, Land Berlin"),  # DE is also Delaware
        ("Toronto, CA", "CA", "Toronto, Ontario"),  # CA is also California
        ("Boston, MA", "DE", "Boston, Massachusetts"),  # a US state still works from abroad
    ],
)
def test_two_letter_qualifiers_abroad(query, home, expected):
    results = {
        "Berlin": [("Berlin", "Land Berlin", "Germany", "DE"), ("Berlin", "Delaware", "US", "US")],
        "Toronto": [("Toronto", "Ontario", "Canada", "CA"), ("Toronto", "Ohio", "US", "US")],
        "Boston": [("Boston", "England", "UK", "GB"), ("Boston", "Massachusetts", "US", "US")],
    }

    def get(url, params=None):
        assert "countryCode" not in params
        return {
            "results": [
                {
                    "name": name,
                    "admin1": admin1,
                    "country": country,
                    "country_code": code,
                    "latitude": 1.0,
                    "longitude": 2.0,
                }
                for name, admin1, country, code in results[params["name"]]
            ]
        }

    assert weather.geocode(query, home, get=get).name == expected


def test_place_name_with_a_number_is_not_a_postal_code():
    def get(url, params=None):
        assert "zippopotam" not in url and "countryCode" not in params
        return {
            "results": [
                {"name": "Dublin 2", "country": "Ireland", "latitude": 53.3, "longitude": -6.2}
            ]
        }

    assert weather.geocode("Dublin 2", "DE", get=get).name == "Dublin 2, Ireland"


def test_postal_code_nobody_knows_suggests_a_town_name():
    def get(url, params=None):
        if "zippopotam" in url:
            raise http.FetchError("HTTP 404")
        return {}

    with pytest.raises(weather.WeatherError, match="try a town name"):
        weather.geocode("D02 X285", "IE", get=get)


def nominatim(lat="53.33", lon="-6.26", **address):
    return [{"lat": lat, "lon": lon, "address": address}]


@pytest.mark.parametrize("place_search", ["no results", "unreachable"])
def test_postal_code_neither_source_knows_uses_nominatim(place_search):
    calls = []

    def get(url, params=None):
        calls.append(url)
        if "zippopotam" in url:
            raise http.FetchError("HTTP 404")
        if "open-meteo" in url:
            if place_search == "unreachable":
                raise http.FetchError("could not reach geocoding-api.open-meteo.com")
            return {}
        assert url == weather.NOMINATIM_URL
        assert params["postalcode"] == "D02 X285" and params["countrycodes"] == "ie"
        assert not any("key" in k for k in params)  # no API key needed
        return nominatim(city="Dublin", county="County Dublin", country="Ireland")

    place = weather.geocode("D02 X285", "IE", get=get)
    assert (place.name, place.lat, place.lon) == ("Dublin, Ireland", 53.33, -6.26)
    assert [u.split("/")[2] for u in calls] == [
        "api.zippopotam.us",
        "geocoding-api.open-meteo.com",
        "nominatim.openstreetmap.org",
    ]


def test_nominatim_is_not_asked_when_an_earlier_source_answers():
    urls = []

    def get(url, params=None):
        urls.append(url)
        if "zippopotam" in url:
            raise http.FetchError("HTTP 404")
        return {
            "results": [
                {"name": "Dublin 2", "country": "Ireland", "latitude": 53.3, "longitude": -6.2}
            ]
        }

    weather.geocode("D02 X285", "IE", get=get)
    assert not any("nominatim" in u for u in urls)


def test_place_names_are_never_sent_to_nominatim():
    def get(url, params=None):
        assert "nominatim" not in url
        return {}

    with pytest.raises(weather.WeatherError, match="no place found for 'Atlantis'"):
        weather.geocode("Atlantis", "IE", get=get)


@pytest.mark.parametrize("answer", [[], {}, http.FetchError("HTTP 503"), [{"lat": "x"}]])
def test_postal_code_nominatim_cannot_place_still_suggests_a_town_name(answer):
    def get(url, params=None):
        if "zippopotam" in url:
            raise http.FetchError("HTTP 404")
        if "nominatim" in url:
            if isinstance(answer, Exception):
                raise answer
            return answer
        return {}

    with pytest.raises(weather.WeatherError, match="try a town name"):
        weather.geocode("D02 X285", "IE", get=get)


def test_nominatim_label_skips_a_city_named_like_its_country():
    def get(url, params=None):
        if "nominatim" in url:
            return nominatim(
                "1.28", "103.86", city="Singapore", suburb="Downtown Core", country="Singapore"
            )
        if "zippopotam" in url:
            raise http.FetchError("HTTP 404")
        return {}

    assert weather.geocode("018956", "SG", get=get).name == "Downtown Core, Singapore"


def test_trip_uses_forecast_then_past_years():
    today, start, end = date(2026, 11, 22), date(2026, 12, 6), date(2026, 12, 9)
    calls = []

    def get(url, params=None):
        calls.append((url, params["start_date"], params["end_date"]))
        if "archive" in url:
            archive_start = date.fromisoformat(params["start_date"])
            archive_end = date.fromisoformat(params["end_date"])
            n = (archive_end - archive_start).days + 1
            year = archive_start.year
            return {
                "daily": {
                    "time": [(archive_start + timedelta(days=i)).isoformat() for i in range(n)],
                    "temperature_2m_max": [30 + (2025 - year)] * n,
                    "temperature_2m_min": [20] * n,
                    "apparent_temperature_max": [25] * n,
                    "apparent_temperature_min": [12] * n,
                    "precipitation_sum": [0.2 if year % 2 else 0.0] * n,
                    "snowfall_sum": [0] * n,
                    "wind_speed_10m_max": [10] * n,
                    "weather_code": [71] * n,
                }
            }
        return {
            "daily": {
                "time": ["2026-12-06", "2026-12-07"],
                "temperature_2m_max": [41, 38],
                "temperature_2m_min": [30, 28],
                "apparent_temperature_max": [36, 33],
                "apparent_temperature_min": [24, 22],
                "precipitation_probability_max": [80, 10],
                "precipitation_sum": [0.3, 0],
                "snowfall_sum": [0, 0],
                "wind_speed_10m_max": [12, 9],
                "uv_index_max": [2, 2],
                "weather_code": [63, 3],
            }
        }

    days = weather.trip_weather(
        weather.Place("Burlington, VT", 44.5, -73.2), start, end, today, get=get
    )
    assert [d.day for d in days] == ["2026-12-06", "2026-12-07", "2026-12-08", "2026-12-09"]
    assert [d.typical for d in days] == [False, False, True, True]
    assert days[0].wet and days[0].conditions == "rain"
    assert days[2].temp_high == 32  # median of 30..34 over five past years
    assert days[2].precip_chance == 60  # 3 of 5 past years were wet
    assert calls[0][1:] == ("2026-12-06", "2026-12-07")
    assert ("https://archive-api.open-meteo.com/v1/archive", "2025-12-08", "2025-12-09") in calls
    assert "based on past years" in days[3].line()


def test_archive_weather_matches_each_trip_date_across_leap_day():
    start, end, today = date(2028, 2, 28), date(2028, 3, 1), date(2027, 3, 2)
    highs = {(2, 28): 40.0, (2, 29): 45.0, (3, 1): 50.0, (3, 2): 60.0}
    archive_windows = []

    def get(url, params):
        assert url == weather.ARCHIVE_URL
        first = date.fromisoformat(params["start_date"])
        last = date.fromisoformat(params["end_date"])
        archive_windows.append((first, last))
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        return {
            "daily": {
                "time": [day.isoformat() for day in days],
                "temperature_2m_max": [highs[day.month, day.day] for day in days],
                "precipitation_sum": [0.2 if day.day == 29 else 0.0 for day in days],
            }
        }

    days = weather.trip_weather(
        weather.Place("Burlington, VT", 44.5, -73.2), start, end, today, get=get
    )
    assert archive_windows[0] == (date(2027, 2, 28), date(2027, 3, 1))
    assert [(day.day, day.temp_high, day.precip_chance) for day in days] == [
        ("2028-02-28", 40.0, 0),
        ("2028-02-29", 40.0, 20),
        ("2028-03-01", 50.0, 0),
    ]


def test_distant_trip_uses_most_recent_observed_archive_years():
    today = date(2026, 12, 15)
    calls = []

    def get(url, params=None):
        assert url == weather.ARCHIVE_URL
        s = date.fromisoformat(params["start_date"])
        e = date.fromisoformat(params["end_date"])
        assert e < today
        calls.append((s.isoformat(), e.isoformat()))
        n = (e - s).days + 1
        return {
            "daily": {
                "time": [(s + timedelta(days=i)).isoformat() for i in range(n)],
                "temperature_2m_max": [78.0] * n,
                "temperature_2m_min": [62.0] * n,
                "apparent_temperature_max": [80.0] * n,
                "apparent_temperature_min": [62.0] * n,
                "precipitation_sum": [0.0] * n,
                "snowfall_sum": [0.0] * n,
                "wind_speed_10m_max": [8.0] * n,
                "weather_code": [0] * n,
            }
        }

    # Six years ahead in July: 2026-07 is already observed; Dec 2026 is not yet observed.
    july = weather.trip_weather(
        weather.Place("Burlington, VT", 44.5, -73.2),
        date(2032, 7, 1),
        date(2032, 7, 3),
        today,
        get=get,
    )
    assert [d.day for d in july] == ["2032-07-01", "2032-07-02", "2032-07-03"]
    assert all(d.typical for d in july)
    assert calls == [(f"{yr}-07-01", f"{yr}-07-03") for yr in range(2026, 2021, -1)]

    calls.clear()
    new_year = weather.trip_weather(
        weather.Place("Burlington, VT", 44.5, -73.2),
        date(2032, 12, 30),
        date(2033, 1, 2),
        today,
        get=get,
    )
    assert len(new_year) == 4 and all(d.typical for d in new_year)
    assert calls == [(f"{yr}-12-30", f"{yr + 1}-01-02") for yr in range(2025, 2020, -1)]


def _half_failing_trip(broken, error):
    """A trip on Dec 6-9 seen from Nov 22: two forecast days, then two past-years days.
    The services in `broken` raise `error`, or answer with it if it isn't an exception."""

    def get(url, params=None):
        if url in broken:
            if isinstance(error, Exception):
                raise error
            return error
        s, e = (date.fromisoformat(params[k]) for k in ("start_date", "end_date"))
        n = (e - s).days + 1
        return {
            "daily": {
                "time": [(s + timedelta(days=i)).isoformat() for i in range(n)],
                "temperature_2m_max": [40.0] * n,
                "temperature_2m_min": [30.0] * n,
            }
        }

    return weather.trip_weather(
        weather.Place("Burlington, VT", 44.5, -73.2),
        date(2026, 12, 6),
        date(2026, 12, 9),
        date(2026, 11, 22),
        get=get,
        units="metric",
    )


@pytest.mark.parametrize("error", [http.FetchError("HTTP 429"), ["not", "a", "forecast"]])
@pytest.mark.parametrize(
    ("broken", "kept", "typical"),
    [
        (weather.ARCHIVE_URL, ["2026-12-06", "2026-12-07"], False),
        (weather.FORECAST_URL, ["2026-12-08", "2026-12-09"], True),
    ],
)
def test_trip_keeps_the_half_that_loaded(broken, kept, typical, error):
    days = _half_failing_trip({broken}, error)
    assert [d.day for d in days] == kept
    assert all(d.typical is typical and d.units == "metric" for d in days)


@pytest.mark.parametrize("error", [http.FetchError("HTTP 429"), ["not", "a", "forecast"]])
def test_trip_weather_fails_when_neither_half_loads(error):
    with pytest.raises(weather.WeatherError, match="trip forecast.*; .*past-years"):
        _half_failing_trip({weather.FORECAST_URL, weather.ARCHIVE_URL}, error)


def test_trip_weather_fails_when_one_half_fails_and_the_other_is_empty():
    with pytest.raises(weather.WeatherError, match="past-years"):
        weather.trip_weather(
            weather.Place("X", 0, 0),
            date(2026, 12, 6),
            date(2026, 12, 9),
            date(2026, 11, 22),
            get=lambda url, params=None: {"daily": {}},
        )


def test_missing_days_text_groups_runs_of_days():
    def days(*numbers):
        return [
            weather.DayWeather(f"2026-12-{n:02d}", 30, 40, 25, 35, None, 0, 0, 5, None, "")
            for n in numbers
        ]

    start, end = date(2026, 12, 6), date(2026, 12, 10)
    assert weather.missing_days_text(days(6, 7, 8, 9, 10), start, end) == ""
    assert weather.missing_days_text(days(6, 7), start, end) == "Dec 8 to Dec 10"
    assert weather.missing_days_text(days(7, 9, 10), start, end) == "Dec 6, Dec 8"


def test_conditions_do_not_claim_an_order_the_day_did_not_have():
    raw = hourly(date(2026, 12, 10), 40)
    raw["hourly"]["weather_code"] = [0] * 18 + [63] * 6  # rain only after a clear day
    assert weather.summarize_day(raw, date(2026, 12, 10)).conditions == "rain and clear"


def test_past_years_without_readings_are_not_counted_as_dry_or_freezing():
    readings = {2026: 0.2, 2025: 0.2, 2024: 0.0, 2023: 0.0, 2022: None}

    def get(url, params):
        return {
            "daily": {
                "time": [params["start_date"]],
                "temperature_2m_max": [50],
                "temperature_2m_min": [40],
                "apparent_temperature_max": [None],
                "apparent_temperature_min": [None],
                "precipitation_sum": [readings[int(params["start_date"][:4])]],
            }
        }

    place, day = weather.Place("Burlington, VT", 44.5, -73.2), date(2027, 12, 1)
    [typical] = weather.trip_weather(place, day, day, date(2026, 12, 25), get=get)
    assert typical.precip_chance == 50  # two of the four years with a reading
    assert (typical.feels_low, typical.feels_high) == (40, 50)

    readings = dict.fromkeys(readings)
    [unknown] = weather.trip_weather(place, day, day, date(2026, 12, 25), get=get)
    assert unknown.precip_chance is None
