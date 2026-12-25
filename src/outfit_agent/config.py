"""Settings from environment variables, loaded from the project's .env file."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import tzinfo
from pathlib import Path, PureWindowsPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .llm import API_KEY_VARS, DEFAULT_CHAIN
from .weather import CLOCKS, UNIT_SYSTEMS

PACKAGE_ROOT = Path(__file__).resolve().parents[2]  # the repo folder when run with uv


class ConfigError(ValueError):
    pass


def project_root() -> Path:
    """OUTFIT_HOME if set, else this repo (where .env and data/ live), else the current folder."""
    home = os.environ.get("OUTFIT_HOME")
    if home:
        return Path(home).expanduser()
    if (PACKAGE_ROOT / "pyproject.toml").exists():
        return PACKAGE_ROOT
    return Path.cwd()


def load_env(path: Path) -> dict[str, str]:
    """KEY=value lines into os.environ; variables already set win over the file.

    Model API keys are returned instead of exported: a CLI we start (`claude`, say) would
    otherwise bill the key rather than use its own login."""
    api_keys: dict[str, str] = {}
    if not path.is_file():
        return api_keys
    try:
        text = path.read_text(encoding="utf-8-sig")  # Notepad may add a byte-order mark
    except UnicodeDecodeError as e:
        raise ConfigError(f"{path} must be saved as UTF-8") from e
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key in API_KEY_VARS.values():
            api_keys[key] = value
        else:
            os.environ.setdefault(key, value)
    return api_keys


@dataclass
class Config:
    root: Path
    data: Path
    zip: str
    country: str
    calendars: list[str]
    llm: str
    profile: str
    day_hours: tuple[int, int]
    ntfy_topic: str
    ntfy_server: str
    tz: tzinfo | None = None  # None: the machine's timezone
    units: str = "us"  # how weather is shown: "us" or "metric"
    clock: str = "12"  # weather hour labels: "12" (8am) or "24" (08:00)
    shop_stores: str = ""  # stores and currency for `outfit shop`, in place of the country's
    shop_currency: str = ""
    serve_token: str = ""  # signs the phone in to `outfit serve`
    serve_cert: Path | None = None  # PEM certificate and key: `outfit serve` uses HTTPS
    serve_key: Path | None = None
    api_keys: dict[str, str] = field(default_factory=dict, repr=False)  # env name -> key

    @property
    def db_path(self) -> Path:
        return self.data / "closet.db"

    @property
    def photos(self) -> Path:
        return self.data / "photos"

    @property
    def outfits_dir(self) -> Path:
        return self.data / "outfits"

    @property
    def trips_dir(self) -> Path:
        return self.data / "trips"

    @property
    def shopping_dir(self) -> Path:
        return self.data / "shopping"


def _hours(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", text)
    if not m:
        raise ConfigError(f"OUTFIT_DAY should look like 7-22, got '{text}'")
    start, end = int(m.group(1)), int(m.group(2))
    if not 0 <= start < end <= 23:
        raise ConfigError(f"OUTFIT_DAY hours must be 0-23 with start before end, got '{text}'")
    return start, end


def _tz(name: str) -> tzinfo | None:
    if not name.strip():
        return None
    try:
        return ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ConfigError(f"OUTFIT_TZ should be a name like America/New_York, got '{name}'") from e


def _units(text: str) -> str:
    units = text.strip().lower() or "us"
    if units not in UNIT_SYSTEMS:
        raise ConfigError(f"OUTFIT_UNITS should be us or metric, got '{text}'")
    return units


def _clock(text: str) -> str:
    clock = text.strip() or "12"
    if clock not in CLOCKS:
        raise ConfigError(f"OUTFIT_CLOCK should be 12 or 24, got '{text}'")
    return clock


def _path(text: str | None, root: Path) -> Path | None:
    """A file setting: empty means unset, ~ expands and relative paths start at the project."""
    text = (text or "").strip().strip("\"'")
    if not text:
        return None
    path = Path(text).expanduser()
    return path if path.is_absolute() else root / path


def split_calendars(text: str) -> list[str]:
    """Entries separated by commas, semicolons or new lines (paths may contain spaces);
    links may also be separated by spaces. Stray quotes and <> around an entry are dropped."""
    out = []
    for piece in re.split(r"[,;\n]+", text):
        for entry in re.split(r"\s+(?=(?:https?|webcal)://)", piece.strip()):
            entry = entry.strip().strip("\"'<>").strip()
            if entry:
                out.append(entry)
    return out


def _calendar(entry: str, root: Path) -> str:
    """A calendar entry with a relative path started at the project; links, absolute paths
    (a Windows one counts on any system) and ~ paths are unchanged."""
    if "://" in entry or entry.startswith("~") or PureWindowsPath(entry).is_absolute():
        return entry
    return str(root / entry)  # an absolute entry replaces the root


def load_config(root: Path | None = None, env: dict | None = None) -> Config:
    root = root or project_root()
    file_keys: dict[str, str] = {}
    if env is None:
        file_keys = load_env(root / ".env")
        env = dict(os.environ)
    data = Path(env.get("OUTFIT_DATA") or "data").expanduser()
    entries = split_calendars(env.get("OUTFIT_CALENDARS", ""))
    api_keys = {}
    for var in API_KEY_VARS.values():
        value = (env.get(var) or file_keys.get(var) or "").strip()
        if value:
            api_keys[var] = value
    return Config(
        root=root,
        data=data if data.is_absolute() else root / data,
        zip=env.get("OUTFIT_ZIP", "").strip(),
        country=(env.get("OUTFIT_COUNTRY") or "US").strip().upper(),
        calendars=[_calendar(entry, root) for entry in entries],
        llm=(env.get("OUTFIT_LLM") or DEFAULT_CHAIN).strip(),
        profile=env.get("OUTFIT_PROFILE", "").strip(),
        day_hours=_hours(env.get("OUTFIT_DAY") or "7-22"),
        ntfy_topic=env.get("OUTFIT_NTFY_TOPIC", "").strip(),
        ntfy_server=(env.get("OUTFIT_NTFY_SERVER") or "https://ntfy.sh").strip().rstrip("/"),
        tz=_tz(env.get("OUTFIT_TZ", "")),
        units=_units(env.get("OUTFIT_UNITS", "")),
        clock=_clock(env.get("OUTFIT_CLOCK", "")),
        shop_stores=env.get("OUTFIT_STORES", "").strip(),
        shop_currency=env.get("OUTFIT_CURRENCY", "").strip(),
        serve_token=env.get("OUTFIT_SERVE_TOKEN", "").strip(),
        serve_cert=_path(env.get("OUTFIT_SERVE_CERT"), root),
        serve_key=_path(env.get("OUTFIT_SERVE_KEY"), root),
        api_keys=api_keys,
    )
