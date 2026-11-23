"""OUTFIT_UNITS: one internal unit (°F, mph, inches), converted only for display and prompts."""

from datetime import date, datetime

import pytest

from outfit_agent import weather
from outfit_agent.pack import Trip, trip_prompt
from outfit_agent.recommend import Context, outfit_prompt, rules_outfit
from outfit_agent.weather import DayWeather
from tests.conftest import hourly

TUE = date(2026, 11, 24)


def day_weather(**overrides) -> DayWeather:
    fields = {
        "day": TUE.isoformat(),
        "temp_low": 32.0,
        "temp_high": 50.0,
        "feels_low": 23.0,
        "feels_high": 41.0,
        "precip_chance": 80,
        "precip": 0.5,
        "snow": 1.0,
        "wind_max": 20.0,
        "uv_max": 7.0,
        "conditions": "rain",
    }
    return DayWeather(**(fields | overrides))


def test_us_line_is_unchanged():
    assert day_weather().line() == (
        "32-50°F (feels 23-41°F), rain, 80% chance of precipitation, 0.50 in, 1.0 in snow, "
        "wind to 20 mph, UV 7"
    )


def test_metric_line_converts_every_quantity():
    assert day_weather(units="metric").line() == (
        "0-10°C (feels -5 to 5°C), rain, 80% chance of precipitation, 12.7 mm, 2.5 cm snow, "
        "wind to 32 km/h, UV 7"
    )


def test_ranges_below_zero_stay_readable():
    w = day_weather(temp_low=14, temp_high=23, feels_low=5, feels_high=31.9, units="metric")
    assert w.line().startswith("-10 to -5°C (feels -15 to 0°C)")  # never "-0"


def test_metric_hours_and_event_weather():
    raw = hourly(TUE, 50, 41, chance=60)
    w = weather.summarize_day(raw, TUE, units="metric")
    assert "8am 10°C (60% precip)" in w.hours
    assert w.temp_low == 50  # stored in the internal unit
    assert weather.at_time(raw, datetime(2026, 11, 24, 9), "metric") == (
        "10°C (feels 5°C), 60% precip"
    )


def test_trip_days_carry_the_units():
    def get(url, params=None):
        assert params["temperature_unit"] == "fahrenheit"  # always fetched in the internal unit
        return {
            "daily": {
                "time": [TUE.isoformat()],
                "temperature_2m_max": [50],
                "temperature_2m_min": [32],
            }
        }

    place = weather.Place("Berlin, Germany", 52.5, 13.4)
    days = weather.trip_weather(place, TUE, TUE, TUE, get=get, units="metric")
    assert days[0].line().startswith("0-10°C")


@pytest.mark.parametrize("temp", [10, 23, 30, 34, 40, 49, 55, 61, 70, 76, 79, 90])
@pytest.mark.parametrize("wet", [False, True])
def test_rules_pick_the_same_for_the_same_real_temperature(stocked, temp, wet):
    picks = []
    for units in weather.UNIT_SYSTEMS:
        raw = hourly(TUE, temp, chance=70 if wet else 0, precip=0.1 if wet else 0.0)
        w = weather.summarize_day(raw, TUE, units=units)
        s = rules_outfit(Context(day=TUE, weather=w), stocked.items(), [])
        picks.append((s.items, s.bring, s.summary))
    assert picks[0] == picks[1]


def test_rules_tip_uses_the_display_unit(stocked):
    no_outerwear = [it for it in stocked.items() if it.category != "outerwear"]
    w = weather.summarize_day(hourly(TUE, 23), TUE, units="metric")
    tips = rules_outfit(Context(day=TUE, weather=w), no_outerwear, []).tips
    assert any("Feels like -5°C" in t for t in tips)
    assert not any("°F" in t for t in tips)


@pytest.mark.parametrize(
    ("units", "expected"),
    [
        ("us", "Units: temperatures in °F, wind in mph, rain and snow in inches."),
        ("metric", "Units: temperatures in °C, wind in km/h, rain in mm, snow in cm."),
    ],
)
def test_prompts_state_the_units(stocked, units, expected):
    w = day_weather(units=units)
    assert expected in outfit_prompt(Context(day=TUE, weather=w), stocked.items(), [], False)
    trip = Trip(destination="Berlin, Germany", start=TUE, end=TUE, weather=[w])
    assert expected in trip_prompt(trip, stocked.items(), [])


def test_prompts_without_weather_name_no_units(stocked):
    assert "Units:" not in outfit_prompt(Context(day=TUE), stocked.items(), [], False)
    trip = Trip(destination="Berlin, Germany", start=TUE, end=TUE)
    assert "Units:" not in trip_prompt(trip, stocked.items(), [])
