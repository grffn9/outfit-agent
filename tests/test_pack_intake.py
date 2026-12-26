import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path

import pytest

from outfit_agent import intake
from outfit_agent.db import Closet
from outfit_agent.events import Event
from outfit_agent.intake import add_item, merge_update, propose, save_photos, update_item
from outfit_agent.items import ItemError, clean_fields
from outfit_agent.llm import LLMError, check_images
from outfit_agent.pack import Trip, check_plan, plan_trip
from outfit_agent.recommend import SuggestionError
from outfit_agent.weather import DayWeather
from tests.conftest import FakeChain


def cold_day(day: str) -> DayWeather:
    return DayWeather(day, 25, 35, 18, 30, 20, 0.0, 0.0, 10, 2, "overcast")


def trip(**kw) -> Trip:
    return Trip(
        "Burlington, VT",
        date(2026, 12, 18),
        date(2026, 12, 21),
        weather=[cold_day(f"2026-12-{d}") for d in range(18, 22)],
        **kw,
    )


def test_trip_plan_brings_anything_worn_on_a_trip_day(stocked):
    allowed = {it.id: it for it in stocked.items()}
    answer = {
        "pack": ["TOP-001"],
        "wear_travel": ["OUT-002", "SHO-002"],
        "days": [
            {"date": "2026-12-18", "items": ["TOP-001", "BTM-001", "OUT-002"]},
            {"date": "2027-01-01", "items": ["TOP-002"]},
        ],
        "missing": ["snow pants: none in the closet"],
    }
    plan = check_plan(answer, trip(), allowed)
    assert plan.pack == ["TOP-001", "BTM-001"]  # jeans were worn on day one, so they come
    assert [d.day for d in plan.days] == ["2026-12-18"]  # the out-of-trip day is dropped
    assert plan.missing == ["snow pants: none in the closet"]
    with pytest.raises(SuggestionError, match="TOP-999"):
        check_plan({"pack": ["TOP-999"]}, trip(), allowed)


@pytest.mark.parametrize("days", [3, True, "2026-12-18", {"date": "2026-12-18"}, 0])
def test_trip_plan_rejects_days_that_are_not_a_list(stocked, days):
    allowed = {i.id: i for i in stocked.items()}
    with pytest.raises(SuggestionError, match="days"):
        check_plan({"pack": ["TOP-001"], "days": days}, trip(), allowed)


def test_trip_plan_with_malformed_days_retries_then_uses_the_rules(stocked):
    bad = {"pack": ["TOP-001"], "days": 3}
    good = {"pack": ["TOP-001"], "days": []}
    chain = FakeChain(bad, good)
    plan = plan_trip(trip(), stocked.items(), [], chain)
    assert plan.pack == ["TOP-001"] and plan.source != "rules"
    assert len(chain.prompts) == 2 and "days" in plan.warnings[0]

    plan = plan_trip(trip(), stocked.items(), [], FakeChain(bad, bad))
    assert plan.source == "rules" and plan.days and len(plan.warnings) == 2


def test_trip_prompt_has_each_day_and_the_plans(stocked):
    chain = FakeChain({"pack": ["TOP-001", "BTM-001", "SHO-001"]}, name="copilot")
    plan = plan_trip(trip(plans="ski Saturday", carry_on=True), stocked.items(), [], chain)
    assert plan.source == "copilot"
    prompt = chain.prompts[0]
    assert "Sat 2026-12-19" in prompt and "ski Saturday" in prompt and "Carry-on" in prompt


def event_days(start, end) -> list[int]:
    t = trip(events=[Event("Party", start, end)])  # December 18 to 21
    return [d.day for d in t.dates() if t.events_on(d)]


@pytest.mark.parametrize(
    ("start", "end", "days"),
    [
        (datetime(2026, 12, 17, 17), datetime(2026, 12, 20, 12), [18, 19, 20]),
        (datetime(2026, 12, 19, 9), datetime(2026, 12, 23, 9), [19, 20, 21]),
        (datetime(2026, 12, 18, 17), datetime(2026, 12, 20, 0), [18, 19]),  # ends at midnight
        (datetime(2026, 12, 18, 21), datetime(2026, 12, 19, 6), [18]),  # a late night's tail
        (datetime(2026, 12, 18, 21), datetime(2026, 12, 19, 6, 1), [18, 19]),
        (datetime(2026, 12, 17, 21), datetime(2026, 12, 18, 2), []),
        (datetime(2026, 12, 19, 1), datetime(2026, 12, 19, 3), [19]),  # short, but not a tail
        (datetime(2026, 12, 19, 9), None, [19]),
        (date(2026, 12, 17), date(2026, 12, 20), [18, 19]),  # all-day ends are exclusive
    ],
)
def test_trip_event_counts_on_every_day_it_covers(start, end, days):
    assert event_days(start, end) == days


def test_offline_trip_plans_every_day_of_a_multi_day_event(stocked):
    wedding = Event("Wedding", datetime(2026, 12, 17, 17), datetime(2026, 12, 20, 12))
    free = plan_trip(trip(), stocked.items(), [], None)
    plan = plan_trip(trip(events=[wedding]), stocked.items(), [], None)
    changed = [a.day for a, b in zip(plan.days, free.days, strict=True) if a.note != b.note]
    assert changed[:3] == ["2026-12-18", "2026-12-19", "2026-12-20"]


def test_trip_prompt_dates_a_multi_day_event(stocked):
    wedding = Event("Wedding", datetime(2026, 12, 17, 17), datetime(2026, 12, 20, 12))
    brunch = Event("Brunch", datetime(2026, 12, 21, 10), datetime(2026, 12, 21, 12))
    chain = FakeChain({"pack": ["TOP-001"]}, name="copilot")
    plan_trip(trip(events=[wedding, brunch]), stocked.items(), [], chain)
    lines = chain.prompts[0].splitlines()
    dated = [ln for ln in lines if "Wedding (runs 2026-12-17 to 2026-12-20)" in ln]
    assert [ln[:16] for ln in dated] == ["- Fri 2026-12-18", "- Sat 2026-12-19", "- Sun 2026-12-20"]
    assert any(ln.endswith("10:00-12:00 Brunch") for ln in lines)


def test_offline_trip_rewears_bottoms_and_shoes(stocked):
    plan = plan_trip(trip(), stocked.items(), [], None)
    assert plan.source == "rules" and len(plan.days) == 4
    bottoms = [i for i in plan.pack if i.startswith("BTM")]
    tops = [i for i in plan.pack if i.startswith("TOP")]
    assert len(bottoms) == 1 and len(tops) >= 3
    assert all(set(d.items) <= set(plan.pack) for d in plan.days)


def test_intake_proposal_from_tag_photo(stocked, tmp_path):
    tag = tmp_path / "tag.png"
    tag.write_bytes(b"\x89PNG fake")
    answer = {
        "name": "Green Uniqlo merino sweater",
        "category": "sweater",
        "brand": "Uniqlo",
        "size": "M",
        "material": "100% merino wool",
        "warmth": 3,
        "formality": 3,
        "colors": ["green"],
        "tag_text": "UNIQLO M 100% MERINO",
        "unsure": [],
        "match_id": "lyr-001",
        "match_reason": "same green merino sweater",
    }
    chain = FakeChain(answer, name="gemini")
    prop = propose([tag], "", stocked.items(None), chain)
    assert prop.match_id == "LYR-001" and prop.fields["category"] == "layer"
    assert chain.images[0] == [tag] and "LYR-001 | Green merino sweater" in chain.prompts[0]
    update = merge_update(stocked.get("LYR-001"), prop.fields | {"notes": "itchy"})
    assert update["brand"] == "Uniqlo" and update["notes"] == "runs a bit large; itchy"
    assert "category" not in update


def test_intake_ignores_an_unknown_match_and_retries_bad_answers(stocked):
    chain = FakeChain(
        {"name": "Mystery"}, {"name": "Red scarf", "category": "scarf", "match_id": "ACC-404"}
    )
    prop = propose([], "red scarf from my grandma", stocked.items(None), chain)
    assert prop.match_id is None and prop.fields["category"] == "accessory"
    assert "needs a category" in chain.prompts[1]
    with pytest.raises(LLMError):
        propose([], "x", [], FakeChain({"name": "x"}, {"category": "top"}))


def test_intake_retries_an_infinite_level():
    chain = FakeChain(
        {"name": "Red scarf", "category": "accessory", "warmth": "Infinity"},
        {"name": "Red scarf", "category": "accessory", "warmth": 2},
    )
    assert propose([], "red scarf", [], chain).fields["warmth"] == 2
    assert "warmth must be a number from 1 to 5" in chain.prompts[1]


def test_intake_drops_lone_surrogates_anywhere_in_an_answer(stocked):
    half = "\ud83d"  # half of an emoji's escape pair, which no page or database can encode
    chain = FakeChain(
        {
            "name": f"Red {half}scarf",
            "category": "accessory",
            "colors": [f"red{half}"],
            "brand": f"Ac{half}me \U0001f9e3",
            "tag_text": f"ACME{half}\n100% wool",
            "unsure": [f"size{half}", half],
            "match_id": "ACC-001",
            "match_reason": f"same{half} tag",
        }
    )
    prop = propose([], "red scarf", stocked.items(None), chain)
    assert (prop.fields["name"], prop.fields["colors"]) == ("Red scarf", ["red"])
    assert prop.fields["brand"] == "Acme \U0001f9e3"  # a whole emoji stays
    assert (prop.tag_text, prop.unsure) == ("ACME\n100% wool", ["size"])
    assert (prop.match_id, prop.match_reason) == ("ACC-001", "same tag")


def test_nulls_from_a_tag_photo_change_nothing_they_leave_out(stocked, tmp_path):
    before = stocked.update("LYR-001", {"colors": "green", "brand": "Acme", "warmth": "4"})
    answer = {
        "name": "Green merino sweater",
        "category": "layer",
        "material": ["wool", None],
        "colors": [None],
        "brand": [None],
        "warmth": None,
        "formality": None,
        "status": None,
        "match_id": "LYR-001",
    }
    chain = FakeChain(answer)
    prop = propose([], "its tag", stocked.items(None), chain)
    item = update_item(stocked, before, prop.fields, [], tmp_path / "photos")
    assert len(chain.prompts) == 1 and item.material == "wool"
    before.material = "wool"
    assert item == before
    cleared = clean_fields({"material": "", "colors": ""}, partial=True)  # typed by the user
    item = update_item(stocked, before, prop.fields, [], tmp_path / "photos", cleared)
    assert (item.material, item.colors) == ("", [])


def test_photo_checks_and_saving(tmp_path):
    heic, jpg = tmp_path / "IMG_1.HEIC", tmp_path / "IMG 2.JPG"
    heic.write_bytes(b"x")
    jpg.write_bytes(b"x")
    with pytest.raises(LLMError, match="HEIC"):
        check_images([heic])
    with pytest.raises(LLMError, match="no such file"):
        check_images([tmp_path / "missing.jpg"])
    assert check_images([jpg]) == [jpg]
    names = save_photos([jpg], "TOP-001", tmp_path / "photos", start=3)
    assert names == ["TOP-001-3.jpg"] and Path(tmp_path / "photos" / names[0]).exists()


def test_failed_photo_copy_leaves_no_item_or_files(closet, tmp_path, monkeypatch):
    first, second = tmp_path / "first.jpg", tmp_path / "second.jpg"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    original_copy = intake.shutil.copyfile
    calls = 0

    def fail_on_second_copy(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            Path(destination).write_bytes(b"partial")
            raise OSError("disk full")
        return original_copy(source, destination)

    monkeypatch.setattr(intake.shutil, "copyfile", fail_on_second_copy)
    photos = tmp_path / "photos"
    with pytest.raises(OSError, match="disk full"):
        add_item(
            closet,
            {"name": "Blue shirt", "category": "top"},
            [first, second],
            photos,
        )
    assert closet.items(None) == []
    assert not list(photos.iterdir())


def test_add_item_cleans_fields_before_copying_photos(closet, tmp_path):
    photo = tmp_path / "shirt.jpg"
    photo.write_bytes(b"shirt")
    photos = tmp_path / "photos"
    with pytest.raises(ItemError, match="warmth must be a number"):
        add_item(
            closet, {"name": "Blue shirt", "category": "top", "warmth": "hot"}, [photo], photos
        )
    assert closet.items(None) == [] and not (photos.exists() and list(photos.iterdir()))
    item = add_item(closet, {"name": "Blue shirt", "category": "Shirt"}, [photo], photos)
    assert (item.id, item.photos) == ("TOP-001", ["TOP-001-1.jpg"])
    assert closet.get("TOP-001").photos == ["TOP-001-1.jpg"]


def test_an_update_keeps_the_name_when_the_model_leaves_it_empty(stocked, tmp_path):
    match = stocked.get("OUT-001")
    item = update_item(stocked, match, {"name": "", "brand": "Acme"}, [], tmp_path / "photos")
    assert (item.name, item.brand) == (match.name, "Acme")


def test_failed_update_removes_the_photos_it_copied(stocked, tmp_path, monkeypatch):
    photo = tmp_path / "tag.jpg"
    photo.write_bytes(b"tag")
    photos = tmp_path / "photos"
    match = stocked.get("TOP-002")

    def broken_update(item_id, fields):
        raise OSError("database is locked")

    monkeypatch.setattr(stocked, "update", broken_update)
    with pytest.raises(OSError, match="locked"):
        update_item(stocked, match, {"name": match.name, "category": "top"}, [photo], photos)
    assert not list(photos.iterdir())


def photo_named(folder: Path, name: str) -> Path:
    photo = folder / f"{name}.jpg"
    photo.write_bytes(name.encode())
    return photo


def test_items_added_at_the_same_time_keep_their_own_photos(closet, tmp_path, run_together):
    photos = tmp_path / "photos"

    def add(name):
        with closing(Closet(closet.path)) as mine:
            image = photo_named(tmp_path, name)
            return add_item(mine, {"name": name, "category": "top"}, [image], photos)

    results = run_together(lambda: add("blue"), lambda: add("red"))
    assert [r for r in results if isinstance(r, Exception)] == []
    items = closet.items(None)
    assert [it.id for it in items] == ["TOP-001", "TOP-002"]
    assert {it.name for it in items} == {"blue", "red"}
    for item in items:
        assert item.photos == [f"{item.id}-1.jpg"]
        assert (photos / item.photos[0]).read_bytes() == item.name.encode()


def test_updates_at_the_same_time_keep_all_photos_and_notes(stocked, tmp_path, run_together):
    photos = tmp_path / "photos"
    before = stocked.get("LYR-001")

    def update(name):
        with closing(Closet(stocked.path)) as mine:
            match = mine.get("LYR-001")
            image = photo_named(tmp_path, name)
            return update_item(mine, match, {"notes": name}, [image], photos)

    results = run_together(lambda: update("front"), lambda: update("tag"))
    assert [r for r in results if isinstance(r, Exception)] == []
    item = stocked.get("LYR-001")
    assert item.photos == ["LYR-001-1.jpg", "LYR-001-2.jpg"]
    assert {(photos / name).read_bytes() for name in item.photos} == {b"front", b"tag"}
    assert sorted(item.notes.split("; ")) == sorted([before.notes, "front", "tag"])


@pytest.mark.parametrize("action", ["add", "update"])
@pytest.mark.parametrize("step", ["write", "commit"])
def test_a_failed_save_leaves_no_photos_or_changes(stocked, tmp_path, monkeypatch, action, step):
    before = stocked.items(None)
    if step == "write":
        for event in ("INSERT", "UPDATE"):
            stocked.conn.execute(
                f"CREATE TRIGGER refuse_{event} AFTER {event} ON items "
                "BEGIN SELECT RAISE(FAIL, 'refused'); END"
            )
    else:
        transaction = stocked.transaction

        @contextmanager
        def refused_commit():
            with transaction():
                yield
                raise sqlite3.OperationalError("refused")

        monkeypatch.setattr(stocked, "transaction", refused_commit)
    photos = tmp_path / "photos"
    image = photo_named(tmp_path, "tag")
    with pytest.raises(sqlite3.Error, match="refused"):
        if action == "add":
            add_item(stocked, {"name": "Blue shirt", "category": "top"}, [image], photos)
        else:
            update_item(stocked, before[0], {"brand": "Acme"}, [image], photos)
    assert not list(photos.iterdir())
    assert stocked.items(None) == before
    assert not stocked.conn.in_transaction


def test_offline_trip_dresses_for_someone_who_runs_cold(stocked):
    mild = [DayWeather("2026-12-18", 54, 64, 54, 64, 0, 0.0, 0.0, 5, 2, "clear")]
    day = date(2026, 12, 18)
    usual = plan_trip(Trip("Boston", day, day, weather=mild), stocked.items(), [], None)
    cold = plan_trip(
        Trip("Boston", day, day, weather=mild, feels_shift=-8.0), stocked.items(), [], None
    )
    assert not any(i.startswith("OUT") for i in usual.pack)
    assert any(i.startswith("OUT") for i in cold.pack)
