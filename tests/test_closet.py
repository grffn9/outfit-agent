import sqlite3
from contextlib import closing
from datetime import date

import pytest

from outfit_agent.db import Closet, Outfit, last_worn
from outfit_agent.items import ItemError, clean_fields, parse_assignments


def test_ids_count_up_per_category(closet):
    a = closet.add({"name": "Grey tee", "category": "top"})
    b = closet.add({"name": "Black tee", "category": "tee"})  # synonym for top
    c = closet.add({"name": "Dark jeans", "category": "bottom"})
    closet.set_status([b.id], "retired")
    d = closet.add({"name": "Blue tee", "category": "top"})
    assert [a.id, b.id, c.id, d.id] == ["TOP-001", "TOP-002", "BTM-001", "TOP-003"]


def test_model_output_is_cleaned_up():
    fields = clean_fields(
        {
            "name": "  Navy   fleece ",
            "category": "Hoodie",
            "colors": "navy / grey",
            "warmth": "4.6",
            "formality": 9,
            "waterproof": "yes",
            "confidence": 0.8,
        }
    )
    assert fields == {
        "name": "Navy fleece",
        "category": "layer",
        "colors": ["navy", "grey"],
        "warmth": 5,
        "formality": 5,
        "waterproof": True,
    }


def test_bad_fields_are_rejected():
    with pytest.raises(ItemError, match="unknown category"):
        clean_fields({"name": "Thing", "category": "spaceship"})
    with pytest.raises(ItemError, match="needs a name"):
        clean_fields({"category": "top"})
    with pytest.raises(ItemError, match="unknown field"):
        clean_fields(parse_assignments(["colour=red"]), partial=True)
    with pytest.raises(ItemError, match="field=value"):
        parse_assignments(["warmth"])


@pytest.mark.parametrize("name", ["", "  \t ", None])
def test_a_blank_name_is_refused_in_an_edit(stocked, name):
    with pytest.raises(ItemError, match="needs a name"):
        clean_fields({"name": name}, partial=True)
    with pytest.raises(ItemError, match="needs a name"):
        stocked.update("TOP-002", {"name": name, "size": "L"})
    item = stocked.get("TOP-002")
    assert (item.name, item.size) == ("Grey crew tee", "")
    assert clean_fields({"size": ""}, partial=True) == {"size": ""}


@pytest.mark.parametrize("field", ["warmth", "formality"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), "Infinity", float("nan"), "NaN"])
def test_non_finite_levels_are_rejected(field, value):
    with pytest.raises(ItemError, match=rf"{field} must be a number from 1 to 5"):
        clean_fields({"name": "Thing", "category": "top", field: value})


@pytest.mark.parametrize("field", ["warmth", "formality"])
@pytest.mark.parametrize(
    "value",
    [10**400, -(10**400), 10**5000, "9" * 5000],
    ids=["huge", "huge-negative", "too-long-to-print", "text"],
)
def test_a_huge_level_is_rejected_with_a_short_message(field, value):
    with pytest.raises(ItemError, match="1 to 5") as caught:
        clean_fields({"name": "Thing", "category": "top", field: value})
    assert len(str(caught.value)) < 120


def test_null_answers_count_as_absent():
    base = {"name": "Thing", "category": "top"}
    nulls = {"brand": None, "warmth": None, "formality": None, "status": None}
    assert clean_fields(base | nulls) == base
    assert clean_fields(nulls, partial=True) == {}
    with pytest.raises(ItemError, match="unknown category"):
        clean_fields(base | {"category": None})
    for field in ("warmth", "formality", "status"):  # a blank in a form is still a mistake
        with pytest.raises(ItemError):
            clean_fields(base | {field: ""})


def test_lists_in_an_answer_are_read_without_nulls():
    fields = clean_fields(
        {
            "name": "Thing",
            "category": "top",
            "material": ["60% cotton", None, " 40%  linen ", ""],
            "care": [None],
            "colors": [None, "Navy", " ", "white"],
        }
    )
    assert fields["material"] == "60% cotton, 40% linen"
    assert fields["care"] == "" and fields["colors"] == ["navy", "white"]


def test_resolve_by_id_or_unique_name(stocked):
    assert stocked.resolve("top-002").name == "Grey crew tee"
    assert stocked.resolve("merino").id == "LYR-001"
    with pytest.raises(ItemError, match="several items"):
        stocked.resolve("grey")
    with pytest.raises(ItemError, match="no item matches"):
        stocked.resolve("tuxedo")


def test_notes_append_and_edits_keep_the_id(stocked):
    stocked.add_note("LYR-001", "shrinks in the dryer")
    item = stocked.update("LYR-001", parse_assignments(["size=L", "warmth=4"]))
    assert item.notes == "runs a bit large; shrinks in the dryer"
    assert (item.size, item.warmth) == ("L", 4)
    with pytest.raises(ItemError, match="category"):
        stocked.update("LYR-001", {"category": "top"})


def test_an_edit_keeps_a_status_set_at_the_same_time(stocked, run_together):
    def edit(fields):
        with closing(Closet(stocked.path)) as closet:
            return closet.update("LYR-001", fields)

    results = run_together(lambda: edit({"size": "XL"}), lambda: edit({"status": "laundry"}))
    assert [r.id for r in results] == ["LYR-001", "LYR-001"]
    item = stocked.get("LYR-001")
    assert (item.size, item.status) == ("XL", "laundry")


def test_notes_added_at_the_same_time_are_all_kept(stocked, run_together):
    def add(note):
        with closing(Closet(stocked.path)) as closet:
            return closet.add_note("TOP-002", note)

    notes = ["one", "two", "three", "four"]
    before = stocked.get("TOP-002").notes
    run_together(*[lambda note=note: add(note) for note in notes])
    after = stocked.get("TOP-002").notes
    assert sorted(after.split("; ")) == sorted([*([before] if before else []), *notes])


def test_a_status_change_that_fails_partway_changes_nothing(stocked):
    with pytest.raises(ItemError, match="no item"):
        stocked.set_status(["TOP-002", "TOP-999"], "laundry")
    assert stocked.get("TOP-002").status == "available"
    assert not stocked.conn.in_transaction


def test_a_failed_write_is_rolled_back_and_releases_the_lock(stocked):
    stocked.conn.execute(
        "CREATE TRIGGER refuse AFTER UPDATE ON items BEGIN SELECT RAISE(FAIL, 'refused'); END"
    )
    with pytest.raises(sqlite3.Error, match="refused"):
        stocked.update("TOP-002", {"size": "XL"})
    stocked.conn.execute("DROP TRIGGER refuse")
    with closing(Closet(stocked.path)) as other:
        assert other.update("TOP-002", {"brand": "Acme"}).size != "XL"


def test_edits_join_the_callers_transaction(stocked):
    before = stocked.get("TOP-002")
    stocked.conn.execute("BEGIN IMMEDIATE")
    stocked.update("TOP-002", {"size": "XL"})
    stocked.add_note("TOP-002", "loose")
    stocked.set_status(["TOP-002"], "laundry")
    assert stocked.conn.in_transaction
    stocked.conn.rollback()
    assert stocked.get("TOP-002") == before


def test_history_counts_planned_outfits_but_not_skipped(closet):
    closet.save_outfit(Outfit(day="2026-11-20", items=["TOP-001", "BTM-001"]))
    closet.save_outfit(Outfit(day="2026-11-21", items=["TOP-002", "BTM-001"]))
    closet.save_outfit(Outfit(day="2026-11-21", items=["TOP-003", "BTM-001"], status="worn"))
    closet.save_outfit(Outfit(day="2026-11-22", items=["TOP-004"]))
    closet.set_outfit_status("2026-11-22", "skipped")
    history = closet.history(date(2026, 11, 23))
    assert [o.day for o in history] == ["2026-11-21", "2026-11-20"]  # one per day, newest first
    assert last_worn(history) == {
        "TOP-003": "2026-11-21",
        "BTM-001": "2026-11-21",
        "TOP-001": "2026-11-20",
    }
