"""Regression tests for edge cases found in review."""

import os
import plistlib
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from outfit_agent import cli, config, events, http, llm, schedule, weather
from outfit_agent.db import Closet, Outfit
from outfit_agent.events import Event
from outfit_agent.intake import merge_update, propose, save_photos
from outfit_agent.items import ItemError
from outfit_agent.pack import Trip, plan_trip
from outfit_agent.recommend import Context, check_answer, day_needs, rules_outfit, suggest
from outfit_agent.weather import summarize_day
from tests.conftest import FakeChain, hourly

TUE = date(2026, 11, 24)
EASTERN = ZoneInfo("America/New_York")


def ctx_for(day, temp, chance=0, precip=0.0, events=(), occasion=""):
    w = summarize_day(hourly(day, temp, temp, chance, precip, code=95 if precip else 3), day)
    return Context(day=day, weather=w, events=list(events), occasion=occasion)


# ---- recommendations ---------------------------------------------------------------------


def test_dress_when_every_bottom_is_in_the_wash(stocked):
    dress = stocked.add({"name": "Navy knit dress", "category": "dress", "warmth": 2})
    stocked.set_status(["BTM-001", "BTM-002", "BTM-003"], "laundry")
    items = stocked.items()
    sug = rules_outfit(ctx_for(TUE, 66), items, [])
    assert dress.id in sug.items and not any(i.startswith("TOP") for i in sug.items)
    allowed = {it.id: it for it in items}
    with pytest.raises(Exception, match="or a dress"):
        check_answer({"items": ["TOP-003", "SHO-001"]}, allowed, complete=True)


def test_no_winter_coat_on_a_hot_rainy_day(stocked):
    stocked.set_status(["OUT-001"], "retired")  # only the puffer is left
    sug = rules_outfit(ctx_for(date(2026, 7, 14), 85, chance=60, precip=0.2), stocked.items(), [])
    assert "OUT-002" not in sug.items and any("umbrella" in t for t in sug.tips)
    stocked.set_status(["OUT-001"], "available")  # a rain shell is fine
    sug = rules_outfit(ctx_for(date(2026, 7, 14), 85, chance=60, precip=0.2), stocked.items(), [])
    assert "OUT-001" in sug.items


def test_a_waterproof_winter_coat_waits_for_cooler_rain(stocked):
    stocked.set_status(["OUT-001"], "retired")
    stocked.update("OUT-002", {"waterproof": True})  # the only waterproof coat is a puffer
    hot = rules_outfit(ctx_for(date(2026, 7, 14), 85, chance=60, precip=0.2), stocked.items(), [])
    assert "OUT-002" not in hot.items and any("umbrella" in t for t in hot.tips)
    cool = rules_outfit(ctx_for(TUE, 58, chance=60, precip=0.2), stocked.items(), [])
    assert "OUT-002" in cool.items


@pytest.mark.parametrize(
    ("title", "location", "big"),
    [
        ("Informal game night", "", False),
        ("Lunch with Sam", "Food Court", False),
        ("Pickup basketball", "Rec Center Court 2", False),
        ("Pizza with Sam", "12 Church St", False),
        ("Standup", "Conference Room B", False),
        ("Conference call", "", False),
        ("Sunday service", "First Church", True),
        ("Tech conference", "", True),
        ("Career fair", "Campus Center", True),
        ("Final presentation", "", True),
    ],
)
def test_formal_words_match_whole_words(title, location, big):
    event = Event(title, datetime(2026, 11, 28, 12), datetime(2026, 11, 28, 13), location)
    assert (day_needs(ctx_for(date(2026, 11, 28), 60, events=[event])).day_kind == "big day") is big


def test_with_mode_rejects_an_answer_that_drops_the_bottom(stocked):
    have = [stocked.get(i) for i in ("TOP-002", "BTM-001", "SHO-001")]
    chain = FakeChain(
        {"items": ["TOP-002", "SHO-001"]}, {"items": ["TOP-002", "BTM-001", "SHO-001"]}
    )
    sug = suggest(ctx_for(TUE, 70), have, [], chain, restricted=True)
    assert sug.items == ["TOP-002", "BTM-001", "SHO-001"] and "rejected" in sug.warnings[0]


def test_with_mode_says_when_nothing_is_needed(stocked):
    sug = rules_outfit(ctx_for(TUE, 70), [stocked.get("LYR-002")], [])
    assert sug.items == [] and "None of these items" in sug.tips[-1]


def test_offline_trip_packs_gym_clothes(stocked):
    gym = Event("Gym", datetime(2026, 12, 19, 17), datetime(2026, 12, 19, 18), "Rec Center")
    trip = Trip("Burlington, VT", date(2026, 12, 18), date(2026, 12, 20), events=[gym])
    plan = plan_trip(trip, stocked.items(), [], None)
    assert {"TOP-004", "BTM-003"} <= set(plan.pack)
    assert any("workout" in t for t in plan.tips)


# ---- calendars and weather ---------------------------------------------------------------

LATE = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:late@test
SUMMARY:Evening review session
DTSTART:20261125T003000Z
DTEND:20261125T013000Z
END:VEVENT
BEGIN:VEVENT
UID:bad@test
SUMMARY:Broken series
DTSTART:20261101T100000Z
DTEND:20261101T110000Z
RRULE:FREQ=WEEKLY;BYDAY=XX
END:VEVENT
BEGIN:VEVENT
UID:party@test
SUMMARY:Party
DTSTART;TZID=America/New_York:20261123T220000
DTEND;TZID=America/New_York:20261124T010000
END:VEVENT
END:VCALENDAR
"""


def test_events_use_the_users_timezone_and_skip_broken_series():
    tue = events.parse_events("\ufeff" + LATE, TUE, date(2026, 11, 25), tz=EASTERN)
    assert [e.title for e in tue] == ["Evening review session"]  # 7:30pm Eastern on Tuesday
    assert tue[0].start.hour == 19
    wed = events.parse_events(LATE, date(2026, 11, 25), date(2026, 11, 26), tz=EASTERN)
    assert wed == []
    # Monday night's party running past midnight isn't a Tuesday event.


def test_missing_values_are_unknown_not_zero():
    raw = hourly(TUE, 40)
    raw["hourly"]["temperature_2m"] = [None] * 24
    with pytest.raises(weather.WeatherError):
        summarize_day(raw, TUE)
    assert weather.at_time(raw, datetime(2026, 11, 24, 9)) == ""

    def get(url, params=None):
        return {
            "daily": {
                "time": ["2026-11-25", "2026-11-26"],
                "temperature_2m_max": [None, 45],
                "temperature_2m_min": [None, 30],
                "weather_code": [None, 3],
            }
        }

    days = weather.trip_weather(
        weather.Place("X", 0, 0), date(2026, 11, 25), date(2026, 11, 26), TUE, get=get
    )
    assert [d.day for d in days] == ["2026-11-26"] and days[0].conditions == "overcast"


# ---- LLM CLIs, HTTP, config --------------------------------------------------------------


def test_extract_json_skips_brackets_in_prose_and_other_fences():
    assert llm.extract_json('Rules [see above] apply. {"items": ["TOP-001"]}') == {
        "items": ["TOP-001"]
    }
    text = '```python\nprint(1)\n```\nHere: ```json\n{"a": 1}\n```'
    assert llm.extract_json(text) == {"a": 1}
    with pytest.raises(llm.LLMError):
        llm.extract_json("no json here [at all")


def test_extract_json_prefers_a_real_object_to_a_stray_empty_one():
    text = 'I left {} out of the options. {"items": ["TOP-001"]}'
    assert llm.extract_json(text) == {"items": ["TOP-001"]}
    assert llm.extract_json('```json\n{}\n```\nCorrected: {"a": 1}') == {"a": 1}


def test_extract_json_still_returns_an_empty_object_when_that_is_all():
    assert llm.extract_json("Nothing to change: {}") == {}
    assert llm.extract_json("See [1]: {}") == {}  # an object still beats an array


def test_timeout_kills_the_cli():
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        llm.run_command([sys.executable, "-c", "import time; time.sleep(60)"], None, 1, ".")
    assert time.monotonic() - began < 15


@pytest.mark.parametrize("error", [KeyboardInterrupt, ValueError])
def test_an_interrupted_call_kills_the_cli_and_what_it_started(monkeypatch, tmp_path, error):
    base = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
    monkeypatch.setattr(os, "environ", base)
    beat = tmp_path / "beat.txt"
    # The grandchild writes to a file for as long as it lives (at most 30 seconds).
    grandchild = (
        "import pathlib, time\n"
        "for n in range(300):\n"
        f"    pathlib.Path({str(beat)!r}).write_text(str(n)); time.sleep(0.1)\n"
    )
    child = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {grandchild!r}])"
    started = []

    def interrupted(self, *args, **kwargs):
        started.append(self)
        deadline = time.monotonic() + 20
        while not beat.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        raise error("stop")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess.Popen, "communicate", interrupted)
        # taskkill is run with subprocess.run, which needs the real communicate.
        real_kill = llm._kill_tree

        def kill(proc):
            patch.undo()
            real_kill(proc)

        patch.setattr(llm, "_kill_tree", kill)
        with pytest.raises(error):
            llm.run_command([sys.executable, "-c", child], None, 60, str(tmp_path))
    proc = started[0]
    try:
        assert beat.exists()
        assert proc.poll() is not None
        time.sleep(0.5)
        last = beat.read_text()
        time.sleep(0.5)
        assert beat.read_text() == last  # the grandchild has stopped too
    finally:
        real_kill(proc)
        proc.wait(timeout=10)


def run_with_env(monkeypatch, tmp_path, env):
    """The names of the variables a CLI child sees when the app's environment is `env`."""
    base = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
    monkeypatch.setattr(os, "environ", {**base, **env})
    show = "import os; print(*sorted(os.environ))"
    code, out, _ = llm.run_command([sys.executable, "-c", show], None, 60, str(tmp_path))
    assert code == 0
    return set(out.split())


@pytest.mark.parametrize(
    "name",
    [
        "AI_PROFILE_TOKEN",
        "SHARED_AI_TOKEN",
        "APP_SECRET_KEY",
        "TUNNEL_TOKEN",
        "GOOGLE_CLIENT_SECRET",
        "MICROSOFT_CLIENT_SECRET",
        "OUTFIT_CALENDARS",
        "OUTFIT_SERVE_TOKEN",
        "OUTFIT_NTFY_TOPIC",
    ],
)
def test_clis_never_see_the_app_secrets(monkeypatch, tmp_path, name):
    assert name not in run_with_env(monkeypatch, tmp_path, {name: "made-up"})


def test_clis_keep_exported_api_keys_and_unrelated_variables(monkeypatch, tmp_path):
    kept = {"ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_CLIENT_ID", "GH_TOKEN", "OUTFIT_ZIP"}
    assert kept <= run_with_env(monkeypatch, tmp_path, dict.fromkeys(kept, "made-up"))


def test_an_answer_survives_a_helper_still_in_the_work_folder(monkeypatch, tmp_path):
    helpers = []

    def answer_and_leave_a_helper(cmd, stdin, timeout, cwd):
        env = {k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}
        sleep = [sys.executable, "-c", "import time; print(flush=True); time.sleep(60)"]
        helpers.append(subprocess.Popen(sleep, cwd=cwd, env=env, stdout=subprocess.PIPE))
        helpers[0].stdout.readline()  # it's running, and Windows locks the folder it runs in
        return 0, '{"ok": true}', ""

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(llm.shutil, "which", lambda name: name)
    monkeypatch.setattr(llm, "run_command", answer_and_leave_a_helper)
    try:
        assert llm.Backend("claude").run("hi") == '{"ok": true}'
    finally:
        for helper in helpers:
            helper.kill()
            helper.wait()
            helper.stdout.close()


def test_claude_gets_absolute_image_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(llm.shutil, "which", lambda name: name)
    cmd, prompt = llm.Backend("claude").command("hi", [Path("image1.jpg")], tmp_path)
    assert str(tmp_path / "image1.jpg") in prompt and str(tmp_path) in cmd


def test_http_errors_never_show_secrets():
    assert (
        http._host("https://me:hunter2@cal.example.com/private-abc/basic.ics") == "cal.example.com"
    )
    with pytest.raises(http.FetchError) as e:
        http.request("https://cal.example.com:notaport/private-abc", retries=1)
    assert "private-abc" not in str(e.value) and "notaport" not in str(e.value)


def test_env_with_bom_and_bad_timezone(tmp_path):
    (tmp_path / ".env").write_text("\ufeffOUTFIT_ZIP=10001\n", encoding="utf-8")
    config.load_env(tmp_path / ".env")  # the clean_env fixture undoes this afterwards
    assert os.environ["OUTFIT_ZIP"] == "10001"
    with pytest.raises(config.ConfigError, match="OUTFIT_TZ"):
        config.load_config(tmp_path, {"OUTFIT_TZ": "Mars/Olympus"})
    cfg = config.load_config(
        tmp_path,
        {"OUTFIT_TZ": "America/New_York", "OUTFIT_CALENDARS": '"C:/My Cals/a.ics", <https://x/y>'},
    )
    assert cfg.tz == EASTERN and cfg.calendars == ["C:/My Cals/a.ics", "https://x/y"]


def test_relative_calendar_paths_start_at_the_project(tmp_path, monkeypatch):
    project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    (project / "data").mkdir(parents=True)
    elsewhere.mkdir()
    feed = Path(__file__).parent / "fixtures" / "school.ics"
    (project / "data" / "my school.ics").write_bytes(feed.read_bytes())
    monkeypatch.chdir(elsewhere)
    cfg = config.load_config(project, {"OUTFIT_CALENDARS": "data/my school.ics"})
    problems = []
    assert events.day_events(cfg.calendars, TUE, warn=problems.append, tz=EASTERN)
    assert problems == []


def test_calendar_links_absolute_and_home_paths_are_unchanged(tmp_path):
    entries = [
        "https://cal.example.com/a.ics",
        "WEBCAL://cal.example.com/b.ics",
        str(tmp_path / "c.ics"),
        "C:/My Cals/d.ics",
        "~/e.ics",
    ]
    cfg = config.load_config(tmp_path, {"OUTFIT_CALENDARS": ",".join(entries)})
    assert cfg.calendars == entries


# ---- closet data -------------------------------------------------------------------------


def test_photo_edits_and_merges_keep_data(stocked, tmp_path):
    with pytest.raises(ItemError, match="photos"):
        stocked.update("OUT-001", {"photos": "x.jpg"})
    update = merge_update(stocked.get("OUT-001"), {"waterproof": False, "brand": "REI"})
    assert update == {"brand": "REI"}  # a tag photo doesn't make the shell not waterproof
    img = tmp_path / "a.jpg"
    img.write_bytes(b"x")
    photos = tmp_path / "photos"
    assert save_photos([img], "TOP-001", photos) == ["TOP-001-1.jpg"]
    assert save_photos([img], "TOP-001", photos) == ["TOP-001-2.jpg"]  # never overwrites


def test_unsure_as_a_string(stocked):
    chain = FakeChain({"name": "Red scarf", "category": "accessory", "unsure": "size"})
    assert propose([], "red scarf", [], chain).unsure == ["size"]


# ---- CLI ---------------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        f"OUTFIT_ZIP=05401\nOUTFIT_CALENDARS={tmp_path / 'missing.ics'}\n"
        "OUTFIT_NTFY_TOPIC=test-topic-123\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        weather, "geocode", lambda q, c="US": weather.Place("Burlington, VT", 44, -73)
    )
    monkeypatch.setattr(weather, "fetch_day", lambda place, day: hourly(day, 70))
    closet = Closet(tmp_path / "data" / "closet.db")
    closet.add({"name": "Grey tee", "category": "top"})
    closet.add({"name": "Dark jeans", "category": "bottom"})
    closet.add({"name": "Grey hoodie", "category": "layer"})
    closet.close()
    return tmp_path


def test_scheduled_run_still_pushes_a_pick_made_last_night(home, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli.notify, "send", lambda *a: sent.append(a))
    assert cli.main(["--home", str(home), "today", "--date", "2026-11-24", "--no-llm"]) == 0
    assert sent == []
    assert (
        cli.main(["--home", str(home), "today", "--date", "2026-11-24", "--notify", "--no-llm"])
        == 0
    )
    assert len(sent) == 1 and "Grey tee" in sent[0][3]


def test_check_fails_on_a_missing_calendar(home, capsys, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda n: None)
    monkeypatch.setattr(cli, "_find_agy", lambda: None)
    assert cli.main(["--home", str(home), "check"]) == 1
    out = capsys.readouterr().out
    assert "Calendar 1: FAILED" in out and "missing.ics" not in out


def test_with_wear_refuses_an_empty_outfit(home, capsys):
    cli.main(["--home", str(home), "today", "--date", "2026-11-24", "--no-llm"])
    code = cli.main(
        [
            "--home",
            str(home),
            "with",
            "hoodie",
            "--date",
            "2026-11-24",
            "--no-llm",
            "--no-calendar",
            "--wear",
        ]
    )
    assert code == 1 and "nothing was saved" in capsys.readouterr().err
    closet = Closet(home / "data" / "closet.db")
    assert closet.outfit_for("2026-11-24").items  # the day's real pick is still there
    closet.close()


def test_add_rejects_a_typo_before_asking_the_model(home, capsys, monkeypatch):
    chain = FakeChain()
    monkeypatch.setattr(cli, "make_chain", lambda cfg, no_llm: chain)
    code = cli.main(["--home", str(home), "add", "--text", "red scarf", "--set", "note=itchy"])
    assert code == 1 and "unknown field" in capsys.readouterr().err and chain.prompts == []


def test_schedule_doesnt_create_a_database(tmp_path, capsys):
    assert cli.main(["--home", str(tmp_path), "schedule"]) == 0
    out = capsys.readouterr().out
    assert "--home" in out and str(tmp_path) in out
    assert not (tmp_path / "data").exists()


def test_schedule_snippets_escape_paths():
    odd = Path("/Users/o'neil/R&D 100%/outfit-agent")
    win = schedule.instructions(odd, platform="win32", home=odd)
    assert "o''neil" in win and "-AllowStartIfOnBatteries" in win
    mac = schedule.instructions(odd, platform="darwin", path_env="/opt/homebrew/bin:/usr/bin")
    assert "R&amp;D" in mac and "/opt/homebrew/bin" in mac
    cron = schedule.instructions(odd, platform="linux", path_env="/usr/local/bin:/usr/bin")
    assert "PATH=/usr/local/bin:/usr/bin" in cron and "100\\%" in cron


def cron_command(text):
    """The shell command cron would run from the printed crontab line."""
    return text.splitlines()[-1].split(" * * * ", 1)[1].replace("\\%", "%")


def launchd_command(text):
    """The shell command launchd would run from the printed plist."""
    plist = text[text.index("<?xml") : text.index("</plist>") + len("</plist>")]
    shell, flag, command = plistlib.loads(plist.encode())["ProgramArguments"]
    assert (shell, flag) == ("/bin/sh", "-c")
    return command


SHELL_JOBS = [("linux", cron_command), ("darwin", launchd_command)]


@pytest.mark.parametrize("by_flag", [True, False])
@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_schedule_makes_a_relative_home_absolute(platform, by_flag, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(schedule, "sys", SimpleNamespace(platform=platform))
    if not by_flag:
        monkeypatch.setenv("OUTFIT_HOME", "closet")
    assert cli.main([*(["--home", "closet"] if by_flag else []), "schedule"]) == 0
    out = capsys.readouterr().out
    home = tmp_path / "closet"
    if platform == "win32":
        assert f"--home {home} today" in out
    else:
        command = dict(SHELL_JOBS)[platform](out)
        words = shlex.split(command)
        assert words[words.index("--home") + 1] == str(home)
        assert words[words.index(">>") + 1] == str(home / "data" / "schedule.log")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(("platform", "job"), SHELL_JOBS)
@pytest.mark.parametrize("relative", [True, False])
def test_schedule_logs_to_the_configured_data_folder(
    platform, job, relative, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(schedule, "sys", SimpleNamespace(platform=platform))
    home, data = tmp_path / "home", tmp_path / "my closet"
    home.mkdir()
    setting = "../my closet" if relative else data
    (home / ".env").write_text(f"OUTFIT_DATA={setting}\n", encoding="utf-8")
    assert cli.main(["--home", str(home), "schedule"]) == 0
    words = shlex.split(job(capsys.readouterr().out))
    log = Path(words[words.index(">>") + 1])
    assert log.is_absolute() and log.resolve() == (data / "schedule.log").resolve()
    assert words[:4] == ["mkdir", "-p", str(log.parent), "&&"]
    assert not data.exists() and [p.name for p in home.iterdir()] == [".env"]


@pytest.mark.skipif(sys.platform == "win32", reason="cron and launchd jobs run in a POSIX shell")
@pytest.mark.parametrize(("platform", "job"), SHELL_JOBS)
def test_scheduled_command_runs_without_a_data_folder(platform, job, tmp_path, monkeypatch):
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\necho oops >&2\n", encoding="utf-8")
    uv.chmod(0o755)
    monkeypatch.setattr(schedule.shutil, "which", lambda name: str(uv))
    home, data = tmp_path / "o'neil & co", tmp_path / "100% mine" / "data"
    command = job(schedule.instructions(tmp_path, platform=platform, home=home, data=data))
    subprocess.run(["/bin/sh", "-c", command], cwd="/", check=True)
    lines = (data / "schedule.log").read_text(encoding="utf-8").splitlines()
    assert lines[:3] == ["run", "--project", str(tmp_path)]
    assert lines[-5:] == ["--home", str(home), "today", "--notify", "oops"]


def test_history_planned_outfit_counts(closet):
    closet.save_outfit(Outfit(day="2026-11-23", items=["TOP-001"]))
    assert closet.history(TUE)[0].items == ["TOP-001"]
