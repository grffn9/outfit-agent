"""End to end through `outfit ...` with a temporary closet; no network or LLM calls."""

import sqlite3
import ssl
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from outfit_agent import cli, llm, notify, render, schedule, serve, weather
from outfit_agent.db import Closet, Outfit
from outfit_agent.recommend import Suggestion
from tests.conftest import CLOSET, FIXTURES, FakeChain, hourly, make_certificate


@pytest.fixture
def home(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        f"OUTFIT_ZIP=05401\nOUTFIT_CALENDARS={FIXTURES / 'school.ics'}\nOUTFIT_DAY=7-22\n"
        # Pin the timezone so event hours and rain totals don't depend on the machine's.
        "OUTFIT_TZ=America/New_York\n",
        encoding="utf-8",
    )
    for key in (
        "OUTFIT_ZIP",
        "OUTFIT_CALENDARS",
        "OUTFIT_DAY",
        "OUTFIT_DATA",
        "OUTFIT_LLM",
        "OUTFIT_NTFY_TOPIC",
        "OUTFIT_PROFILE",
        "OUTFIT_CLOCK",
        "OUTFIT_SERVE_CERT",
        "OUTFIT_SERVE_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OUTFIT_HOME", str(tmp_path))
    monkeypatch.setattr(
        weather, "geocode", lambda q, c="US": weather.Place("Springfield, MA", 42.3, -71.8)
    )
    monkeypatch.setattr(
        weather, "fetch_day", lambda place, day: hourly(day, 38, 30, 80, 0.3, code=63)
    )
    closet = Closet(tmp_path / "data" / "closet.db")
    for fields in CLOSET:
        closet.add(fields)
    closet.close()
    return tmp_path


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_serve_needs_a_token(home, capsys):
    code, _, err = run(capsys, "serve", "--host", "127.0.0.1")
    assert code == 1 and "OUTFIT_SERVE_TOKEN" in err


def test_serve_refuses_a_public_address(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_SERVE_TOKEN", "correct-horse-battery-staple")
    code, _, err = run(capsys, "serve", "--host", "0.0.0.0")
    assert code == 1 and "0.0.0.0" in err


def test_serve_listens_on_the_lan_address_by_default(home, capsys, monkeypatch):
    token = "correct-horse-battery-staple"
    monkeypatch.setenv("OUTFIT_SERVE_TOKEN", token)
    monkeypatch.setattr(serve, "lan_address", lambda: "192.168.1.20")
    calls = []
    monkeypatch.setattr(
        serve, "run", lambda app, host, port, tls: calls.append((host, port, tls, app.secure))
    )
    code, out, err = run(capsys, "serve", "--port", "9000")
    assert code == 0, err
    assert calls == [("192.168.1.20", 9000, None, False)] and token not in out + err


def use_certificate(home, name="localhost"):
    """make_certificate's files in data/tls, set in .env. They expire in a day."""
    tls_dir = home / "data" / "tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    cert, key = make_certificate(tls_dir, name=name)
    with (home / ".env").open("a", encoding="utf-8") as env:
        env.write("OUTFIT_SERVE_CERT=data/tls/cert.pem\nOUTFIT_SERVE_KEY=data/tls/key.pem\n")
    return cert, key


def test_serve_uses_https_with_a_certificate_and_key_from_env(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_SERVE_TOKEN", "correct-horse-battery-staple")
    cert, key = use_certificate(home)
    calls = []
    monkeypatch.setattr(
        serve, "run", lambda app, host, port, tls: calls.append((host, tls, app.secure))
    )
    code, _, err = run(capsys, "serve", "--host", "127.0.0.1")
    assert code == 0, err
    [(host, tls, secure)] = calls
    assert host == "127.0.0.1" and isinstance(tls, ssl.SSLContext) and secure
    # make_certificate's certificate expires tomorrow, well within the warning window
    assert "outfit serve: warning: the certificate expires on " in err
    assert "in less than a day" in err and "tailscale" not in err
    assert "BEGIN" not in err and cert.read_text() not in err and key.read_text() not in err


def test_serve_gives_the_tailscale_renew_command(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_SERVE_TOKEN", "correct-horse-battery-staple")
    use_certificate(home, name="laptop.tail1234.ts.net")
    monkeypatch.setattr(serve, "run", lambda app, host, port, tls: None)
    code, _, err = run(capsys, "serve", "--host", "127.0.0.1")
    assert code == 0, err
    assert "outfit serve: warning:" in err and "`tailscale cert --cert-file " in err
    assert "laptop.tail1234.ts.net`, then restart outfit serve" in err


def no_llm_clis(monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda n: None)
    monkeypatch.setattr(cli, "_find_agy", lambda: None)


def test_check_reports_plain_http(home, capsys, monkeypatch):
    no_llm_clis(monkeypatch)
    code, out, err = run(capsys, "check")
    assert code == 0, out + err
    assert "Phone page: plain HTTP (set OUTFIT_SERVE_CERT and OUTFIT_SERVE_KEY for HTTPS)" in out


def test_check_reports_https_and_warns_before_the_certificate_expires(home, capsys, monkeypatch):
    no_llm_clis(monkeypatch)
    cert, key = use_certificate(home)
    code, out, err = run(capsys, "check")
    assert code == 0, out + err  # a warning, not a failure, until it has expired
    where = str(Path("tls") / "cert.pem")
    assert "Phone page: HTTPS, certificate and key load (" in out
    assert f"{where}, expires " in out
    assert "Phone page: WARNING (the certificate expires on " in out
    assert "BEGIN" not in out and cert.read_text() not in out and key.read_text() not in out


@pytest.mark.parametrize(
    ("key", "message"),
    [
        ("", "for HTTPS set both OUTFIT_SERVE_CERT and OUTFIT_SERVE_KEY"),
        ("data/tls/nowhere.pem", "OUTFIT_SERVE_KEY: no file at "),
        ("data/tls/junk.pem", "couldn't load OUTFIT_SERVE_CERT and OUTFIT_SERVE_KEY"),
    ],
)
def test_check_fails_when_the_certificate_or_key_does_not_load(
    home, capsys, monkeypatch, key, message
):
    no_llm_clis(monkeypatch)
    use_certificate(home)
    junk = home / "data" / "tls" / "junk.pem"
    junk.write_text("-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n-----END PRIVATE KEY-----\n")
    monkeypatch.setenv("OUTFIT_SERVE_KEY", key)  # wins over .env
    code, out, _ = run(capsys, "check")
    assert code == 1
    assert f"Phone page: HTTPS, FAILED ({message}" in out and "c2VjcmV0" not in out


def test_check_fails_once_the_certificate_has_expired(home, capsys):
    cert_path, key_path = use_certificate(home, name="laptop.tail1234.ts.net")
    cfg = SimpleNamespace(serve_cert=cert_path, serve_key=key_path)
    expires = serve.read_certificate(cert_path, key_path).expires
    assert cli.check_phone_page(cfg, expires - timedelta(days=30))
    out = capsys.readouterr().out
    assert "Phone page: HTTPS, certificate and key load" in out and "WARNING" not in out
    assert not cli.check_phone_page(cfg, expires + timedelta(days=1))
    out = capsys.readouterr().out
    assert "Phone page: FAILED (the certificate expired on " in out
    assert "`tailscale cert --cert-file " in out


def test_serve_explains_a_certificate_without_a_key(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_SERVE_TOKEN", "correct-horse-battery-staple")
    monkeypatch.setenv("OUTFIT_SERVE_CERT", str(home / "cert.pem"))
    code, _, err = run(capsys, "serve", "--host", "127.0.0.1")
    assert code == 1 and "OUTFIT_SERVE_KEY" in err


def test_daily_pick_is_saved_and_shown_again(home, capsys):
    code, out, err = run(capsys, "today", "--date", "2026-11-24", "--no-llm")
    assert code == 0, err
    assert "# Outfit for Tue Nov 24" in out and "Springfield, MA" in out
    assert "CS 2102 Lecture @ Science Hall 120" in out and "OUT-002 Black puffer" in out
    assert (home / "data" / "outfits" / "2026-11-24.md").read_text(encoding="utf-8").strip() in out
    code, again, _ = run(capsys, "today", "--date", "2026-11-24", "--no-llm")
    assert code == 0 and "already picked" in again


def use_metric(home):
    with (home / ".env").open("a", encoding="utf-8") as env:
        env.write("OUTFIT_UNITS=metric\nOUTFIT_NTFY_TOPIC=test-topic\n")


def test_metric_today_and_notification(home, capsys, monkeypatch):
    use_metric(home)
    sent = []
    monkeypatch.setattr(notify, "send", lambda *args: sent.append(args))
    code, out, err = run(capsys, "today", "--date", "2026-11-24", "--no-llm", "--notify")
    assert code == 0, err
    assert "3-3°C (feels -1 to -1°C)" in out and "121.9 mm" in out and "°F" not in out
    body = sent[0][3]
    assert "3-3°C (feels -1 to -1°C)" in body and "121.9 mm" in body and "°F" not in body


def test_the_push_leaves_out_tips_because_they_quote_the_calendar(home, capsys, monkeypatch):
    with (home / ".env").open("a", encoding="utf-8") as env:
        env.write("OUTFIT_NTFY_TOPIC=test-topic\n")
    sent = []
    monkeypatch.setattr(notify, "send", lambda *args: sent.append(args))
    args = ("today", "--date", "2026-11-24", "--no-llm", "--notify")
    code, out, err = run(capsys, *args)
    assert code == 0, err
    assert "Tips:" in out and "Gym at 17:00" in out
    code, again, err = run(capsys, *args)  # the saved pick is pushed too
    assert code == 0 and "already picked" in again and "Gym at 17:00" in again, err
    assert len(sent) == 2
    for _, _, _, body in sent:
        assert "Dark jeans" in body
        assert "Gym at" not in body and "17:00" not in body


@pytest.mark.parametrize(
    "outer, precip, snow, umbrella",
    [
        ("OUT-002", 0.3, 0.0, True),
        ("OUT-001", 0.3, 0.0, False),  # the rain shell is waterproof
        ("OUT-002", 0.3, 3.0, False),
        ("OUT-002", 0.0, 0.0, False),
    ],
)
def test_the_push_builds_umbrella_advice_from_the_weather(stocked, outer, precip, snow, umbrella):
    day = date(2026, 11, 24)
    wx = weather.summarize_day(hourly(day, 38, precip=precip, snow=snow), day, 7, 22)
    sug = Suggestion(["TOP-001", outer], tips=["Dentist at 15:00: take an umbrella."])
    body = render.push_text(sug, {i.id: i for i in stocked.items()}, wx)
    assert ("Take an umbrella." in body) is umbrella
    assert "Dentist" not in body


def test_metric_with_and_check(home, capsys):
    use_metric(home)
    code, out, err = run(
        capsys, "with", "grey crew", "BTM-001", "--date", "2026-11-24", "--no-llm", "--no-calendar"
    )
    assert code == 0, err
    assert "3-3°C (feels -1 to -1°C)" in out and "°F" not in out
    _, out, _ = run(capsys, "check")
    assert "Weather today: 3-3°C (feels -1 to -1°C)" in out and "°F" not in out


def test_metric_pack(home, capsys, monkeypatch):
    use_metric(home)

    def trip_weather(place, start, end, now, units="us"):
        return [
            weather.DayWeather(
                start.isoformat(), 32, 50, 23, 41, 80, 0.5, 1.0, 20, None, "rain", units=units
            )
        ]

    monkeypatch.setattr(weather, "trip_weather", trip_weather)
    code, out, err = run(
        capsys, "pack", "10115", "--from", "2026-12-01", "--to", "2026-12-01", "--no-llm"
    )
    assert code == 0, err
    assert "0-10°C (feels -5 to 5°C)" in out and "12.7 mm" in out and "32 km/h" in out
    assert "°F" not in out


def test_bad_units_setting_is_an_error(home, capsys):
    with (home / ".env").open("a", encoding="utf-8") as env:
        env.write("OUTFIT_UNITS=kelvin\n")
    code, _, err = run(capsys, "items")
    assert code == 1 and "OUTFIT_UNITS" in err


def test_bad_clock_setting_is_an_error(home, capsys):
    with (home / ".env").open("a", encoding="utf-8") as env:
        env.write("OUTFIT_CLOCK=13\n")
    code, _, err = run(capsys, "items")
    assert code == 1 and "OUTFIT_CLOCK" in err


@pytest.mark.parametrize(
    ("setting", "label"), [("", "8am 38°F"), ("OUTFIT_CLOCK=24\n", "08:00 38°F")]
)
def test_clock_setting_reaches_the_prompt(home, capsys, monkeypatch, setting, label):
    with (home / ".env").open("a", encoding="utf-8") as env:
        env.write(setting)
    chain = FakeChain(llm.LLMError("offline"))
    monkeypatch.setattr(cli, "make_chain", lambda cfg, no_llm: chain)
    code, _, err = run(capsys, "today", "--date", "2026-11-24")
    assert code == 0, err
    assert f"By hour: {label}" in chain.prompts[0]


def test_logging_what_was_worn_feeds_history(home, capsys):
    assert run(capsys, "wore", "TOP-003", "jeans", "white sneakers", "--date", "2026-11-23")[0] == 0
    code, out, _ = run(capsys, "history", "--days", "400")
    assert code == 0 and "2026-11-23 Mon  worn" in out and "BTM-001 Dark jeans" in out
    code, out, _ = run(capsys, "today", "--date", "2026-11-24", "--no-llm")
    assert "Navy henley" not in out  # worn yesterday


@pytest.fixture
def wore_during_pick(home, monkeypatch):
    """Log other clothes as worn, from another connection, while `today` is making its pick."""
    real_suggest = cli.suggest

    def suggest(*args, **kwargs):
        sug = real_suggest(*args, **kwargs)
        other = Closet(home / "data" / "closet.db")
        other.save_outfit(Outfit("2026-11-24", ["TOP-002", "BTM-001"], "manual", status="worn"))
        other.close()
        return sug

    def use():
        monkeypatch.setattr(cli, "suggest", suggest)

    return use


def saved_outfit(home):
    closet = Closet(home / "data" / "closet.db")
    try:
        return closet.outfit_for("2026-11-24")
    finally:
        closet.close()


@pytest.mark.parametrize("before", [None, "today", "wore"])
def test_today_does_not_replace_what_was_logged_during_the_pick(
    home, capsys, wore_during_pick, before
):
    day = ("--date", "2026-11-24")
    if before == "today":
        assert run(capsys, "today", *day, "--no-llm")[0] == 0
    elif before == "wore":
        assert run(capsys, "wore", "TOP-003", "jeans", *day)[0] == 0
    wore_during_pick()
    code, _, err = run(capsys, "today", *day, "--no-llm", "--new")
    assert code == 1 and "worn" in err
    saved = saved_outfit(home)
    assert (saved.items, saved.status) == (["TOP-002", "BTM-001"], "worn")


def test_today_new_replaces_an_outfit_already_worn_at_the_start(home, capsys):
    day = ("--date", "2026-11-24")
    run(capsys, "wore", "TOP-003", "jeans", *day)
    code, _, err = run(capsys, "today", *day, "--no-llm", "--new")
    assert code == 0, err
    saved = saved_outfit(home)
    assert (saved.kind, saved.status) == ("daily", "planned")


def test_with_only_my_items(home, capsys):
    code, out, err = run(
        capsys,
        "with",
        "grey crew",
        "BTM-001",
        "hoodie",
        "--date",
        "2026-11-24",
        "--no-llm",
        "--no-calendar",
    )
    assert code == 0, err
    wear = out.split("Wear:")[1].split("\n\n")[0]
    assert set(line.split()[1] for line in wear.strip().splitlines()) == {
        "TOP-002",
        "BTM-001",
        "LYR-002",
    }


@pytest.mark.parametrize("days", ["999999999", "-999999999", "9999999999999"])
def test_history_days_out_of_range_is_an_error(home, capsys, days):
    code, out, err = run(capsys, "history", "--days", days)
    assert code == 1 and not out
    assert err.startswith("error: ") and "--days" in err


def test_a_locked_closet_is_an_error(home, capsys, monkeypatch):
    class ImpatientCloset(Closet):
        """Fails at once on a lock instead of waiting out SQLite's 5 seconds."""

        def __init__(self, path):
            super().__init__(path)
            self.conn.execute("PRAGMA busy_timeout = 0")

    monkeypatch.setattr(cli, "Closet", ImpatientCloset)
    other = sqlite3.connect(home / "data" / "closet.db")
    try:
        other.execute("BEGIN IMMEDIATE")
        code, _, err = run(capsys, "wore", "TOP-001")
    finally:
        other.close()
    assert code == 1 and err == "error: database is locked\n"


def test_statuses_and_errors(home, capsys):
    assert run(capsys, "status", "laundry", "TOP-001", "TOP-002")[0] == 0
    _, out, _ = run(capsys, "items", "--category", "top")
    assert "White oxford shirt [laundry]" in out
    _, out, _ = run(capsys, "status", "available", "--from", "laundry")
    assert "2 item(s) now available" in out
    code, _, err = run(capsys, "show", "TOP-999")
    assert code == 1 and "no item matches" in err
    code, _, err = run(capsys, "today", "--date", "Tuesday")
    assert code == 1 and "dates look like" in err


def test_add_with_review_and_edit(home, capsys, monkeypatch, tmp_path):
    photo = tmp_path / "IMG_0042.jpg"
    photo.write_bytes(b"fake jpeg")
    chain = FakeChain(
        {
            "name": "Black Levi's 511 jeans",
            "category": "jeans",
            "brand": "Levi's",
            "size": "32x32",
            "warmth": 2,
            "formality": 2,
            "unsure": ["size"],
        }
    )
    monkeypatch.setattr(cli, "make_chain", lambda cfg, no_llm: chain)
    answers = iter(["e", "notes=runs a bit large", "", "a"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    code, out, err = run(capsys, "add", str(photo), "--text", "my black jeans")
    assert code == 0, err
    assert "new ID BTM-004" in out and "guessed: size" in out and "Added BTM-004" in out
    closet = Closet(home / "data" / "closet.db")
    item = closet.get("BTM-004")
    closet.close()
    assert (item.brand, item.notes, item.photos) == (
        "Levi's",
        "runs a bit large",
        ["BTM-004-1.jpg"],
    )
    assert (home / "data" / "photos" / "BTM-004-1.jpg").exists()


SHELL_ANSWER = {
    "name": "Navy rain shell",
    "category": "outerwear",
    "brand": "REI",
    "colors": ["navy"],
    "warmth": 2,
    "formality": 2,
    "waterproof": True,
    "match_id": "OUT-001",
}


@pytest.fixture
def add_to_shell(home, capsys, monkeypatch):
    """Run `outfit add` with a description the model matches to OUT-001, giving `answers` at
    the prompts; returns the exit code, output, errors and the item as saved afterwards."""

    def add(*argv, answers=(), before=None, **model):
        closet = Closet(home / "data" / "closet.db")
        closet.update("OUT-001", {"size": "M", "notes": "tight hood"} | (before or {}))
        closet.close()
        chain = FakeChain(SHELL_ANSWER | model)
        monkeypatch.setattr(cli, "make_chain", lambda cfg, no_llm: chain)
        replies = iter(answers)
        monkeypatch.setattr("builtins.input", lambda prompt="": next(replies))
        code, out, err = run(capsys, "add", "--text", "my rain shell", *argv)
        closet = Closet(home / "data" / "closet.db")
        item = closet.get("OUT-001")
        closet.close()
        return code, out, err, item

    return add


def test_add_updates_a_match_with_the_set_fields(add_to_shell):
    sets = ("waterproof=no", "status=laundry", "size=", "colors=", "notes=")
    code, out, err, item = add_to_shell("--yes", *(a for s in sets for a in ("--set", s)))
    assert code == 0, err
    assert "Updated OUT-001" in out and "status     laundry" in out
    assert (item.waterproof, item.status, item.size, item.colors, item.notes) == (
        False,
        "laundry",
        "",
        [],
        "",
    )
    assert item.brand == "REI"


def test_add_updates_a_match_with_fields_typed_at_the_edit_prompt(add_to_shell):
    answers = ["e", "waterproof=no", "status=away", "", "e", "size=", "", "u"]
    code, _, err, item = add_to_shell("--set", "status=laundry", answers=answers)
    assert code == 0, err
    assert (item.waterproof, item.status, item.size) == (False, "away", "")


def test_add_keeps_a_matched_item_from_false_empty_and_status_guesses(add_to_shell):
    guesses = {"waterproof": False, "size": "", "colors": [], "status": "retired"}
    code, _, err, item = add_to_shell(
        "--yes", "--set", "notes=runs large", before={"colors": ["navy"]}, category="top", **guesses
    )
    assert code == 0, err
    assert (item.waterproof, item.size, item.colors) == (True, "M", ["navy"])
    assert (item.status, item.category) == ("available", "outerwear")
    assert item.notes == "tight hood; runs large"


@pytest.mark.parametrize(
    ("field", "message"),
    [("category=top", "changing an item's category"), ("name=", "an item needs a name")],
)
def test_add_refuses_an_edit_the_matched_item_cannot_take(add_to_shell, field, message):
    code, out, err, item = add_to_shell("--yes", "--set", field)
    assert code == 1 and message in err and "Updated" not in out
    assert (item.name, item.category, item.brand) == ("Navy rain shell", "outerwear", "")


def test_add_asks_again_for_a_blank_name_typed_at_the_edit_prompt(add_to_shell):
    code, out, err, item = add_to_shell(answers=["e", "name=", "size=L", "", "u"])
    assert code == 0, err
    assert "an item needs a name" in out
    assert (item.name, item.size) == ("Navy rain shell", "L")


@pytest.mark.parametrize("blank", ["name=", "name=   "])
def test_edit_refuses_a_blank_name(home, capsys, blank):
    code, _, err = run(capsys, "edit", "TOP-001", blank, "size=XL")
    assert code == 1 and "an item needs a name" in err
    with closing(Closet(home / "data" / "closet.db")) as closet:
        item = closet.get("TOP-001")
    assert item.name and item.size != "XL"


def test_add_without_llm_needs_name_and_category(home, capsys):
    code, _, err = run(capsys, "add", "--no-llm", "--set", "name=Red scarf")
    assert code == 1 and "category" in err
    code, out, _ = run(
        capsys,
        "add",
        "--no-llm",
        "--yes",
        "--set",
        "name=Red scarf",
        "--set",
        "category=accessory",
        "--set",
        "warmth=4",
    )
    assert code == 0 and "Added ACC-002 Red scarf" in out


def test_add_can_retry_after_a_photo_copy_failure(home, capsys, tmp_path):
    photo = tmp_path / "shirt.jpg"
    photo.write_bytes(b"shirt")
    photos_dir = home / "data" / "photos"
    photos_dir.write_text("a file where the folder should be", encoding="utf-8")
    args = (
        "add",
        str(photo),
        "--no-llm",
        "--yes",
        "--set",
        "name=Blue shirt",
        "--set",
        "category=top",
    )
    code, _, err = run(capsys, *args)
    # Windows says "already exists", macOS and Linux say "File exists".
    assert code == 1 and "exists" in err and "photos" in err
    photos_dir.unlink()
    code, out, err = run(capsys, *args)
    assert code == 0, err
    assert "Added TOP-005 Blue shirt" in out
    closet = Closet(home / "data" / "closet.db")
    try:
        assert [item.id for item in closet.items(None) if item.name == "Blue shirt"] == ["TOP-005"]
    finally:
        closet.close()


def test_pack_offline(home, capsys, monkeypatch):
    monkeypatch.setattr(weather, "trip_weather", lambda place, s, e, today, units="us": [])
    code, out, err = run(
        capsys, "pack", "Burlington, VT", "--from", "2026-12-18", "--to", "2026-12-20", "--no-llm"
    )
    assert code == 0, err
    assert "# Packing for Springfield, MA" in out and "Day by day:" in out
    assert list((home / "data" / "trips").glob("2026-12-18-*.md"))


def test_pack_says_which_days_have_no_weather(home, capsys, monkeypatch):
    def trip_weather(place, start, end, today, units="us"):
        return [weather.DayWeather("2026-12-18", 32, 50, 23, 41, 80, 0.5, 1.0, 20, None, "rain")]

    monkeypatch.setattr(weather, "trip_weather", trip_weather)
    pack = ("pack", "Burlington, VT", "--from", "2026-12-18", "--no-llm", "--to")
    code, out, err = run(capsys, *pack, "2026-12-20")
    assert code == 0, err
    assert "warning: no weather for Dec 19 to Dec 20; planning those days without it" in err
    assert "Fri Dec 18: 32-50°F" in out
    code, _, err = run(capsys, *pack, "2026-12-18")
    assert code == 0 and "no weather for" not in err


def test_today_with_a_style_is_shown_and_saved(home, capsys):
    code, out, err = run(capsys, "today", "--date", "2026-11-24", "--no-llm", "--style", "preppy")
    assert code == 0, err
    assert "Style: preppy" in out and "TOP-001 White oxford shirt" in out
    saved = (home / "data" / "outfits" / "2026-11-24.md").read_text(encoding="utf-8")
    assert "Style: preppy" in saved


def test_style_repicks_a_planned_outfit(home, capsys):
    run(capsys, "today", "--date", "2026-11-24", "--no-llm")
    code, out, err = run(capsys, "today", "--date", "2026-11-24", "--no-llm", "--style", "preppy")
    assert code == 0, err
    assert "already picked" not in out and "Style: preppy" in out


def test_blank_style_keeps_the_saved_pick(home, capsys):
    run(capsys, "today", "--date", "2026-11-24", "--no-llm")
    code, out, _ = run(capsys, "today", "--date", "2026-11-24", "--no-llm", "--style", "  ")
    assert code == 0 and "already picked" in out


def test_style_does_not_replace_a_worn_outfit_without_new(home, capsys):
    run(capsys, "wore", "TOP-003", "jeans", "white sneakers", "--date", "2026-11-24")
    args = ("today", "--date", "2026-11-24", "--no-llm", "--style", "preppy")
    code, _, err = run(capsys, *args)
    assert code == 1 and "--new" in err
    closet = Closet(home / "data" / "closet.db")
    assert closet.outfit_for("2026-11-24").items == ["TOP-003", "BTM-001", "SHO-001"]
    closet.close()
    code, out, err = run(capsys, *args, "--new")
    assert code == 0 and "Style: preppy" in out, err


def test_with_and_pack_take_a_style(home, capsys, monkeypatch):
    code, out, err = run(
        capsys,
        "with",
        "TOP-001",
        "TOP-002",
        "BTM-001",
        "BTM-002",
        "--date",
        "2026-11-24",
        "--no-llm",
        "--no-calendar",
        "--style",
        "preppy",
    )
    assert code == 0, err
    assert "Style: preppy" in out and "TOP-001" in out and "BTM-002" in out
    monkeypatch.setattr(weather, "trip_weather", lambda place, s, e, today, units="us": [])
    code, out, err = run(
        capsys,
        "pack",
        "Burlington, VT",
        "--from",
        "2026-12-18",
        "--to",
        "2026-12-19",
        "--no-llm",
        "--style",
        "preppy",
    )
    assert code == 0, err
    assert "Style: preppy" in out


def test_overlong_style_is_an_error(home, capsys):
    code, _, err = run(capsys, "today", "--no-llm", "--style", "x" * 201)
    assert code == 1 and "200 characters" in err


@pytest.mark.parametrize(
    ("platform", "expect"),
    [
        ("win32", "Register-ScheduledTask"),
        ("darwin", "StartCalendarInterval"),
        ("linux", "30 6 * * *"),
    ],
)
def test_schedule_instructions(platform, expect, tmp_path):
    text = schedule.instructions(tmp_path, "06:30", platform)
    assert expect in text and "today" in text and "--notify" in text and str(tmp_path) in text
    with pytest.raises(ValueError):
        schedule.instructions(tmp_path, "6.30", platform)


def test_parse_day():
    assert cli.parse_day("2026-11-24") == date(2026, 11, 24)
    assert cli.parse_day(None) == date.today()
