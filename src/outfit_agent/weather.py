"""Weather from Open-Meteo (free, no key) and place lookup from a postal code or city name.

Weather data by Open-Meteo.com (CC BY 4.0); postal codes by Zippopotam.us, then OpenStreetMap
Nominatim (data © OpenStreetMap contributors, ODbL); place names by GeoNames via Open-Meteo.
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import quote

from . import http

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
ZIP_URL = "https://api.zippopotam.us/{country}/{zip}"
# Last resort for postal codes: no key, but at most 1 request a second and an identifying
# User-Agent (http.USER_AGENT). resolve_place caches every answer, so each code is asked once.
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_TOWN = ("city", "town", "village", "suburb", "hamlet", "municipality", "county", "state")
FORECAST_HORIZON = 15  # days after today that Open-Meteo forecasts (16 days including today)
CLIMATE_YEARS = 5  # past years averaged for trip days beyond the forecast
# The internal unit: everything is fetched, stored and compared in these, and converted only
# for display and the LLM prompt, so the rules' thresholds mean the same in every OUTFIT_UNITS.
UNITS = {"temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch"}
UNIT_SYSTEMS = ("us", "metric")
CLOCKS = ("12", "24")  # OUTFIT_CLOCK: how hour labels read, "8am" or "08:00"
KMH_PER_MPH = 1.609344
MM_PER_INCH = 25.4
CM_PER_INCH = 2.54
HOURLY = (
    "temperature_2m,apparent_temperature,precipitation_probability,precipitation,snowfall,"
    "weather_code,wind_speed_10m,uv_index"
)
DAILY = (
    "temperature_2m_max,temperature_2m_min,apparent_temperature_max,apparent_temperature_min,"
    "precipitation_probability_max,precipitation_sum,snowfall_sum,wind_speed_10m_max,"
    "uv_index_max,weather_code"
)
ARCHIVE_DAILY = (
    "temperature_2m_max,temperature_2m_min,apparent_temperature_max,apparent_temperature_min,"
    "precipitation_sum,snowfall_sum,wind_speed_10m_max,weather_code"
)
WET_INCHES = 0.04  # a day or hour with at least this much precipitation counts as wet

WMO = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle",
    57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
    66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
    77: "snow grains", 80: "rain showers", 81: "rain showers", 82: "heavy rain showers",
    85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms",
    96: "thunderstorms with hail", 99: "thunderstorms with hail",
}  # fmt: skip

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina", "ND": "North Dakota",
    "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island",
    "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico",
}  # fmt: skip

# Short forms people write after a city elsewhere, matched as well as US_STATES.
OTHER_REGIONS = {
    "AB": "Alberta", "BC": "British Columbia", "MB": "Manitoba", "NB": "New Brunswick",
    "NL": "Newfoundland and Labrador", "NS": "Nova Scotia", "NT": "Northwest Territories",
    "NU": "Nunavut", "ON": "Ontario", "PE": "Prince Edward Island", "QC": "Quebec",
    "SK": "Saskatchewan", "YT": "Yukon", "ACT": "Australian Capital Territory",
    "NSW": "New South Wales", "QLD": "Queensland", "SA": "South Australia", "TAS": "Tasmania",
    "VIC": "Victoria", "WA": "Western Australia",
}  # fmt: skip

COUNTRY_ALIASES = {"UK": "GB"}  # the common name for the ISO code both lookups expect
# Other names for a country in 'Portland, Maine, USA', spelled as _plain leaves them.
COUNTRY_NAMES = {
    "usa": "US", "america": "US", "unitedstatesofamerica": "US",
    "uk": "GB", "greatbritain": "GB", "britain": "GB",
    "uae": "AE", "holland": "NL", "thenetherlands": "NL", "czechrepublic": "CZ",
    "turkey": "TR", "korea": "KR",
}  # fmt: skip

Getter = Callable[..., object]


class WeatherError(RuntimeError):
    pass


@dataclass
class Place:
    name: str
    lat: float
    lon: float


def _degrees(fahrenheit: float, units: str) -> int:
    """Whole degrees to show (an int, so a small negative never prints as '-0')."""
    return round((fahrenheit - 32) * 5 / 9 if units == "metric" else fahrenheit)


def _degree_sign(units: str) -> str:
    return "°C" if units == "metric" else "°F"


def temp_text(fahrenheit: float, units: str = "us") -> str:
    """An internal temperature for display, e.g. '38°F' or '3°C'."""
    return f"{_degrees(fahrenheit, units)}{_degree_sign(units)}"


def _temp_range(low: float, high: float, units: str) -> str:
    a, b = _degrees(low, units), _degrees(high, units)
    joiner = " to " if a < 0 or b < 0 else "-"  # "-5 to -1°C", not "-5--1°C"
    return f"{a}{joiner}{b}{_degree_sign(units)}"


def unit_note(units: str = "us") -> str:
    """Tells the model which units the weather numbers are in."""
    if units == "metric":
        return "Units: temperatures in °C, wind in km/h, rain in mm, snow in cm."
    return "Units: temperatures in °F, wind in mph, rain and snow in inches."


@dataclass
class DayWeather:
    """Values are always in the internal unit; `units` only picks how `line()` shows them."""

    day: str
    temp_low: float  # °F
    temp_high: float  # °F
    feels_low: float  # °F
    feels_high: float  # °F
    precip_chance: int | None  # highest chance of precipitation, %
    precip: float  # inches
    snow: float  # inches
    wind_max: float  # mph
    uv_max: float | None
    conditions: str
    hours: str = ""  # a few hours across the day, for the prompt (already in display units)
    typical: bool = False  # True: estimated from past years, not a forecast
    units: str = "us"  # display units: "us" or "metric"

    @property
    def wet(self) -> bool:
        return (self.precip_chance or 0) >= 50 or self.precip >= WET_INCHES

    def line(self) -> str:
        metric = self.units == "metric"
        parts = [
            f"{_temp_range(self.temp_low, self.temp_high, self.units)} "
            f"(feels {_temp_range(self.feels_low, self.feels_high, self.units)})",
            self.conditions,
        ]
        if self.precip_chance is not None and self.precip_chance >= 20:
            parts.append(f"{self.precip_chance}% chance of precipitation")
        if self.precip >= WET_INCHES:
            parts.append(
                f"{self.precip * MM_PER_INCH:.1f} mm" if metric else f"{self.precip:.2f} in"
            )
        if self.snow >= 0.1:
            parts.append(
                f"{self.snow * CM_PER_INCH:.1f} cm snow" if metric else f"{self.snow:.1f} in snow"
            )
        if self.wind_max >= 15:
            parts.append(
                f"wind to {self.wind_max * KMH_PER_MPH:.0f} km/h"
                if metric
                else f"wind to {self.wind_max:.0f} mph"
            )
        if self.uv_max is not None and self.uv_max >= 6:
            parts.append(f"UV {self.uv_max:.0f}")
        text = ", ".join(p for p in parts if p)
        return f"typically {text} (based on past years)" if self.typical else text


# ---- places -------------------------------------------------------------------------------


def place_key(query: str, country: str, *, country_only: bool = False) -> str:
    """The cache key for a geocode answer. Keys used to start 'geo:'; those answers could be the
    wrong city, so they are left behind."""
    scope = "home" if country_only else "any"
    return f"place:{scope}:{country}:{query.strip().lower()}"


def geocode(
    query: str, country: str = "US", get: Getter = http.get_json, *, country_only: bool = False
) -> Place:
    """A postal code ('10001', 'SW1A 1AA') or place ('Boston, MA', 'Paris, France') -> Place."""
    query = query.strip()
    if not query:
        raise WeatherError("no location given (set OUTFIT_ZIP or pass --zip)")
    country = country.strip().upper()
    country = COUNTRY_ALIASES.get(country, country)
    if _is_postal(query, country):
        try:
            return _zip_lookup(_postal_form(query, country), country, get)
        except (
            http.FetchError,
            WeatherError,
            KeyError,
            ValueError,
            IndexError,
            TypeError,
            AttributeError,
        ):
            pass  # fall back to the name search, which also knows many postal codes
        try:
            return _name_lookup(query, country, get, country_only=country_only)
        except WeatherError as e:
            try:
                return _nominatim_lookup(query, country, get)
            except (http.FetchError, WeatherError, KeyError, ValueError, TypeError, AttributeError):
                raise e from None  # keep the hint to try a town name
    return _name_lookup(query, country, get, country_only=country_only)


def _is_postal(text: str, country: str) -> bool:
    """Whether this looks like a postal code for the country rather than a place name."""
    if country == "US":
        return re.fullmatch(r"\d{5}(-\d{4})?", text) is not None
    return (
        re.fullmatch(r"[A-Z]{2}", country) is not None
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]{1,9}", text) is not None
        and re.search(r"\d", text) is not None
        and re.search(r"[A-Za-z]{4}", text) is None  # 'Dublin 2' is a place
    )


def _postal_form(code: str, country: str) -> str:
    """The code as Zippopotam lists it: it has only the first part for GB, CA and NL."""
    if country == "US":
        return code[:5]
    code = code.upper()
    compact = re.sub(r"[ -]", "", code)
    if country == "GB":
        return compact[:-3] if len(compact) > 4 else compact  # 'SW1A 1AA' -> 'SW1A'
    if country == "CA":
        return compact[:3]  # 'M5V 3L9' -> 'M5V'
    if country == "NL":
        return compact[:4]  # '1012 AB' -> '1012'
    return code


def _zip_lookup(code: str, country: str, get: Getter) -> Place:
    data = get(ZIP_URL.format(country=country.lower(), zip=quote(code, safe="")))
    place = data["places"][0]  # type: ignore[index]
    name = place["place name"].split(" (")[0].strip()  # Canada lists whole districts in brackets
    if country == "US":
        region = place["state abbreviation"]
    else:
        region = data.get("country") or place.get("state") or ""  # type: ignore[union-attr]
    return Place(
        name=f"{name}, {region}" if region else name,
        lat=float(place["latitude"]),
        lon=float(place["longitude"]),
    )


def _nominatim_lookup(code: str, country: str, get: Getter) -> Place:
    """OpenStreetMap's postcodes, for countries Zippopotam and GeoNames don't cover (IE, SG)."""
    params = {
        "postalcode": code,
        "countrycodes": country.lower(),
        "format": "jsonv2",
        "addressdetails": 1,
        "accept-language": "en",
        "limit": 1,
    }
    results = get(NOMINATIM_URL, params)
    if not isinstance(results, list) or not results:
        raise WeatherError(f"OpenStreetMap has no place for '{code}'")
    hit = results[0]
    address = hit.get("address") or {}
    region = address.get("country") or ""
    towns = (address.get(k) for k in NOMINATIM_TOWN)
    town = next((t for t in towns if t and t != region), "")  # not 'Singapore, Singapore'
    name = ", ".join(p for p in (town, region) if p) or code
    return Place(name=name, lat=float(hit["lat"]), lon=float(hit["lon"]))


def _plain(text: object) -> str:
    """Letters and digits only, without case or accents: 'U.S.A.' -> 'usa'."""
    return "".join(c for c in unicodedata.normalize("NFKD", str(text)) if c.isalnum()).casefold()


def _matches(result: dict, part: str) -> bool:
    """Whether a place search result lies in the county, region or country the part names."""
    plain = _plain(part)
    code = plain.upper()
    names = (part, US_STATES.get(code), OTHER_REGIONS.get(code), COUNTRY_NAMES.get(plain))
    fields = ("admin1", "admin2", "admin3", "admin4", "country", "country_code")
    wanted = {_plain(n) for n in names if n} - {""}
    return any(_plain(result.get(f) or "") in wanted for f in fields)


def _name_lookup(query: str, country: str, get: Getter, *, country_only: bool = False) -> Place:
    name, *rest = (s.strip() for s in query.split(","))
    parts = [p for p in rest if p]
    # A qualified place may be far from the best known of its name, so look through more.
    count = 100 if parts else 10
    params: dict = {"name": name, "count": count, "language": "en", "format": "json"}
    regions = [p for p in parts if COUNTRY_NAMES.get(_plain(p), _plain(p).upper()) != "US"]
    state = len(regions) == 1 and _plain(regions[0]).upper() in US_STATES
    # Outside the US a two-letter qualifier may be a country (DE, CA), so it can't narrow the
    # search to the US; the loop below matches it against both states and countries.
    if country_only and re.fullmatch(r"[A-Z]{2}", country):
        params["countryCode"] = country
    elif country == "US" and state:
        params["countryCode"] = "US"
    elif _is_postal(name, country):
        params["countryCode"] = country
    try:
        results = get(GEOCODE_URL, params).get("results") or []  # type: ignore[union-attr]
    except http.FetchError as e:
        raise WeatherError(f"could not look up '{query}': {e}") from e
    if (
        country_only
        and re.fullmatch(r"[A-Z]{2}", country)
        and any("country_code" in r for r in results)
    ):
        results = [r for r in results if str(r.get("country_code", "")).upper() == country]
    if not results:
        hint = "; try a town name instead" if _is_postal(name, country) else ""
        raise WeatherError(f"no place found for '{query}'{hint}")
    for part in parts:
        results = [r for r in results if _matches(r, part)]
        if not results:
            raise WeatherError(f"no '{name}' found in '{part}'; check the state or country")
    pick = results[0]
    region = pick.get("admin1") or pick.get("country") or ""
    label = f"{pick['name']}, {region}" if region else pick["name"]
    return Place(name=label, lat=float(pick["latitude"]), lon=float(pick["longitude"]))


# ---- forecasts ----------------------------------------------------------------------------


def fetch_day(place: Place, day: date, get: Getter = http.get_json) -> dict:
    """Hourly forecast for one day (today up to 15 days ahead)."""
    params = {
        "latitude": place.lat,
        "longitude": place.lon,
        "hourly": HOURLY,
        "timezone": "auto",
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
        **UNITS,
    }
    try:
        return get(FORECAST_URL, params)  # type: ignore[return-value]
    except http.FetchError as e:
        raise WeatherError(f"weather forecast unavailable: {e}") from e


def _hour_label(hour: int, clock: str = "12") -> str:
    if clock == "24":
        return f"{hour:02d}:00"
    suffix = "am" if hour < 12 else "pm"
    return f"{hour % 12 or 12}{suffix}"


def _rows(raw: dict, day: date, start_hour: int, end_hour: int) -> list[dict]:
    hourly = raw.get("hourly") or {}
    times = hourly.get("time") or []
    rows = []
    for i, stamp in enumerate(times):
        moment = datetime.fromisoformat(stamp)
        if moment.date() != day or not start_hour <= moment.hour <= end_hour:
            continue
        rows.append(
            {k: (v[i] if i < len(v) else None) for k, v in hourly.items()} | {"_h": moment.hour}
        )
    return rows


def _num(values: list, default: float = 0.0) -> list[float]:
    return [float(v) for v in values if v is not None] or [default]


def _conditions(codes: list) -> str:
    """The day's two most severe conditions, joined without claiming which came first."""
    codes = sorted({int(c) for c in codes if c is not None}, reverse=True)
    names = []
    for code in codes:
        name = WMO.get(code, f"code {code}")
        if name not in names:
            names.append(name)
    return " and ".join(names[:2])


def summarize_day(
    raw: dict,
    day: date,
    start_hour: int = 7,
    end_hour: int = 22,
    units: str = "us",
    clock: str = "12",
) -> DayWeather:
    """Summarize the hours the user is up and about."""
    rows = _rows(raw, day, start_hour, end_hour)
    if not rows:
        raise WeatherError(f"the forecast has no hours for {day}")
    temps = [float(t) for t in (r.get("temperature_2m") for r in rows) if t is not None]
    if not temps:
        raise WeatherError(f"the forecast has no temperatures for {day}")
    feels = [float(f) for f in (r.get("apparent_temperature") for r in rows) if f is not None]
    feels = feels or temps
    chances = [int(c) for c in (r.get("precipitation_probability") for r in rows) if c is not None]
    uv = [float(u) for u in (r.get("uv_index") for r in rows) if u is not None]
    marks = [r for r in rows if r["_h"] in (8, 12, 16, 20)] or rows[:: max(1, len(rows) // 4)]
    hours = []
    for r in marks:
        if r.get("temperature_2m") is None:
            continue
        text = f"{_hour_label(r['_h'], clock)} {temp_text(float(r['temperature_2m']), units)}"
        chance = r.get("precipitation_probability")
        if chance is not None and chance >= 30:
            text += f" ({chance}% precip)"
        hours.append(text)
    return DayWeather(
        day=day.isoformat(),
        temp_low=min(temps),
        temp_high=max(temps),
        feels_low=min(feels),
        feels_high=max(feels),
        precip_chance=max(chances) if chances else None,
        precip=round(sum(_num([r.get("precipitation") for r in rows])), 2),
        snow=round(sum(_num([r.get("snowfall") for r in rows])), 1),
        wind_max=max(_num([r.get("wind_speed_10m") for r in rows])),
        uv_max=max(uv) if uv else None,
        conditions=_conditions([r.get("weather_code") for r in rows]),
        hours=", ".join(hours),
        units=units,
    )


def at_time(raw: dict, moment: datetime, units: str = "us") -> str:
    """Conditions at the hour of an event start, e.g. '38°F (feels 31°F), 60% precip'."""
    rows = _rows(raw, moment.date(), moment.hour, moment.hour)
    if not rows:
        return ""
    r = rows[0]
    if r.get("temperature_2m") is None:
        return ""
    temp = float(r["temperature_2m"])
    feels = float(r["apparent_temperature"]) if r.get("apparent_temperature") is not None else temp
    text = f"{temp_text(temp, units)} (feels {temp_text(feels, units)})"
    chance = r.get("precipitation_probability")
    if chance is not None and chance >= 30:
        text += f", {chance}% precip"
    return text


# ---- trips --------------------------------------------------------------------------------

# What reading a malformed answer raises.
BAD_ANSWER = (AttributeError, KeyError, IndexError, TypeError, ValueError)


def trip_weather(
    place: Place,
    start: date,
    end: date,
    today: date,
    get: Getter = http.get_json,
    units: str = "us",
) -> list[DayWeather]:
    """One DayWeather per trip day: the forecast where it reaches, past years beyond it.

    If one of the two fails, the other's days are still returned (`missing_days_text` names the
    rest); WeatherError means nothing loaded.
    """
    if end < start:
        raise WeatherError("the trip ends before it starts")
    horizon = today + timedelta(days=FORECAST_HORIZON)
    days: list[DayWeather] = []
    errors: list[str] = []
    if start <= horizon:
        try:
            days += _forecast_days(place, max(start, today), min(end, horizon), get)
        except WeatherError as e:
            errors.append(str(e))
        except BAD_ANSWER as e:
            errors.append(f"trip forecast unreadable ({type(e).__name__})")
    if end > horizon:
        first = max(start, horizon + timedelta(days=1))
        try:
            days += _typical_days(place, first, end, get, today=today)
        except WeatherError as e:
            errors.append(str(e))
        except BAD_ANSWER as e:
            errors.append(f"past-years weather unreadable ({type(e).__name__})")
    if errors and not days:
        raise WeatherError("; ".join(errors))
    for d in days:
        d.units = units
    return days


def missing_days_text(days: list[DayWeather], start: date, end: date) -> str:
    """The trip days without weather, like "Dec 8 to Dec 10, Dec 12", or "" when none are."""
    known = {d.day for d in days}
    runs: list[list[date]] = []
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        if day.isoformat() in known:
            continue
        if runs and day - runs[-1][-1] == timedelta(days=1):
            runs[-1].append(day)
        else:
            runs.append([day])

    def label(day: date) -> str:
        return f"{day:%b} {day.day}"

    return ", ".join(
        label(run[0]) if len(run) == 1 else f"{label(run[0])} to {label(run[-1])}" for run in runs
    )


def _forecast_days(place: Place, start: date, end: date, get: Getter) -> list[DayWeather]:
    params = {
        "latitude": place.lat,
        "longitude": place.lon,
        "daily": DAILY,
        "timezone": "auto",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        **UNITS,
    }
    try:
        raw = get(FORECAST_URL, params)
    except http.FetchError as e:
        raise WeatherError(f"trip forecast unavailable: {e}") from e
    d = raw.get("daily") or {}  # type: ignore[union-attr]
    out = []
    for i, day in enumerate(d.get("time") or []):

        def v(key, default=0.0, i=i):
            values = d.get(key) or []
            return values[i] if i < len(values) and values[i] is not None else default

        low, high = v("temperature_2m_min", None), v("temperature_2m_max", None)
        if low is None or high is None:
            continue  # a day the model has no data for: better unknown than 0°F
        code = v("weather_code", None)
        out.append(
            DayWeather(
                day=day,
                temp_low=float(low),
                temp_high=float(high),
                feels_low=float(v("apparent_temperature_min", low)),
                feels_high=float(v("apparent_temperature_max", high)),
                precip_chance=_int_or_none(v("precipitation_probability_max", None)),
                precip=float(v("precipitation_sum")),
                snow=float(v("snowfall_sum")),
                wind_max=float(v("wind_speed_10m_max")),
                uv_max=v("uv_index_max", None),
                conditions=WMO.get(int(code), "") if code is not None else "",
            )
        )
    return out


def _int_or_none(value) -> int | None:
    return None if value is None else int(value)


def _years_back(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # Feb 29
        return day.replace(year=day.year - years, day=28)


def _first_observed_back(start: date, end: date, today: date) -> int:
    """Smallest year offset >= 1 whose shifted trip dates are all before today."""
    back = max(1, start.year - today.year)
    while _years_back(end, back) >= today:
        back += 1
    return back


def _typical_days(
    place: Place, start: date, end: date, get: Getter, today: date | None = None
) -> list[DayWeather]:
    """Median of the same dates over the last CLIMATE_YEARS observed years."""
    trip_days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    first_back = 1 if today is None else _first_observed_back(start, end, today)
    samples: dict[date, list[dict]] = {day: [] for day in trip_days}
    for back in range(first_back, first_back + CLIMATE_YEARS):
        params = {
            "latitude": place.lat,
            "longitude": place.lon,
            "daily": ARCHIVE_DAILY,
            "timezone": "auto",
            "start_date": _years_back(start, back).isoformat(),
            "end_date": _years_back(end, back).isoformat(),
            **UNITS,
        }
        try:
            raw = get(ARCHIVE_URL, params)
        except http.FetchError:
            continue
        d = raw.get("daily") or {}  # type: ignore[union-attr]
        row_by_date = {day: i for i, day in enumerate(d.get("time") or [])}
        for day, rows in samples.items():
            i = row_by_date.get(_years_back(day, back).isoformat())
            if i is not None:
                rows.append({k: (vals[i] if i < len(vals) else None) for k, vals in d.items()})
    if not any(samples.values()):
        raise WeatherError("no past-years weather available for those dates")
    out = []
    for day, rows in samples.items():
        if not any(r.get("temperature_2m_max") is not None for r in rows):
            continue

        def med(key, rows=rows, default=0.0):
            return statistics.median(_num([r.get(key) for r in rows], default))

        rain = [float(v) for v in (r.get("precipitation_sum") for r in rows) if v is not None]
        wet_years = sum(1 for inches in rain if inches >= WET_INCHES)
        low, high = med("temperature_2m_min"), med("temperature_2m_max")
        codes = [r.get("weather_code") for r in rows]
        out.append(
            DayWeather(
                day=day.isoformat(),
                temp_low=low,
                temp_high=high,
                feels_low=med("apparent_temperature_min", default=low),
                feels_high=med("apparent_temperature_max", default=high),
                precip_chance=round(100 * wet_years / len(rain)) if rain else None,
                precip=round(med("precipitation_sum"), 2),
                snow=round(med("snowfall_sum"), 1),
                wind_max=med("wind_speed_10m_max"),
                uv_max=None,
                conditions=_conditions(
                    [statistics.median_low([c for c in codes if c is not None])]
                    if any(c is not None for c in codes)
                    else []
                ),
                typical=True,
            )
        )
    return out
