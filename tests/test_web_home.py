"""Offline tests for the web home page and the item picker's form."""

from __future__ import annotations

from datetime import timedelta

import pytest

from outfit_agent.web_closet import UserCloset
from outfit_agent.web_home import _greeting
from tests.test_web import as_user
from tests.test_web_outfits import (  # noqa: F401 - pytest fixtures
    BOB,
    _outfits,
    _post,
    _seed,
    _storage,
    _today,
    client,
    data_dir,
    providers,
    rsa_key,
    wx,
)


def test_new_user_sees_every_setup_step(client, rsa_key):  # noqa: F811
    page = client.get("/", headers=as_user(rsa_key)).text
    assert "Finish setting up" in page and "0 of 4 done" in page
    assert "No outfit picked yet" in page and 'href="/closet/add">Add clothes' in page


def test_home_shows_the_pick_and_the_closet_in_numbers(
    client,  # noqa: F811
    rsa_key,  # noqa: F811
    data_dir,  # noqa: F811
    providers,  # noqa: F811
    wx,  # noqa: F811
):
    _seed(data_dir)
    alice = as_user(rsa_key)
    page = client.get("/", headers=alice).text
    assert "2 of 4 done" in page and "<dt>Ready to wear</dt><dd>5</dd>" in page
    assert _outfits(data_dir).for_day(_today()) is None  # looking at home never makes a pick
    assert providers.calls == [] and wx.urls == []

    _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    page = client.get("/", headers=alice).text
    assert "See today's outfit" in page
    assert "Navy Oxford Shirt" in page
    assert "Navy Oxford Shirt" not in client.get("/", headers=as_user(rsa_key, BOB)).text


def test_home_says_a_picked_day_was_skipped_until_undone(client, rsa_key, data_dir):  # noqa: F811
    _seed(data_dir)
    alice = as_user(rsa_key)
    _post(client, alice, "/today/pick", {"date": _today().isoformat()})
    picked = _outfits(data_dir).for_day(_today())
    assert picked is not None and picked.outfit.items

    _post(client, alice, f"/outfits/{picked.ref}/skip", {"next": "today"})
    page = client.get("/", headers=alice).text
    assert "You skipped today" in page and "undo the skip" in page
    assert "See today's outfit" not in page and "Navy Oxford Shirt" not in page

    _post(client, alice, f"/outfits/{picked.ref}/unlog", {"next": "today"})
    page = client.get("/", headers=alice).text
    assert "You skipped today" not in page and "Navy Oxford Shirt" in page


def test_home_says_a_day_without_an_outfit_was_skipped(client, rsa_key, data_dir):  # noqa: F811
    _seed(data_dir)
    alice = as_user(rsa_key)
    _post(client, alice, "/today/skip", {"date": _today().isoformat()})
    page = client.get("/", headers=alice).text
    assert "You skipped today" in page and "Open today to pick an outfit" in page
    assert "undo the skip" not in page  # there is no earlier pick to go back to


def test_home_names_the_next_trip(client, rsa_key, data_dir):  # noqa: F811
    _seed(data_dir)
    start = _today() + timedelta(days=30)
    form = {
        "destination": "Lisbon <b>",
        "start": start.isoformat(),
        "end": (start + timedelta(days=2)).isoformat(),
    }
    alice = as_user(rsa_key)
    assert _post(client, alice, "/trips", form).status_code == 303
    page = client.get("/", headers=alice).text
    assert "In 30 days" in page or "In 29 days" in page
    assert "Open packing list" in page and "Lisbon <b>" not in page


def test_shared_ai_means_no_nagging_for_a_key(client, rsa_key, monkeypatch):  # noqa: F811
    assert "Add an AI key" in client.get("/", headers=as_user(rsa_key)).text
    monkeypatch.setenv("SHARED_AI_URL", "https://ai.example.test")
    assert "Add an AI key" not in client.get("/", headers=as_user(rsa_key)).text


def test_ticked_items_and_typed_names_add_up(client, rsa_key, data_dir):  # noqa: F811
    _seed(data_dir)
    form = {
        "date": _today().isoformat(),
        "item": ["TOP-001", "BTM-001"],
        "names": "boots",
    }
    assert _post(client, as_user(rsa_key), "/today/worn", form).status_code == 303
    saved = _outfits(data_dir).for_day(_today())
    assert saved is not None and saved.outfit.items == ["TOP-001", "BTM-001", "SHO-001"]


def test_picker_offers_wearable_items_only(client, rsa_key, data_dir):  # noqa: F811
    _seed(data_dir)
    closet = UserCloset(_storage(data_dir))
    ref = next(e.ref for e in closet.entries() if e.item.id == "TOP-001")
    closet.set_status(ref, "retired")
    page = client.get("/with", headers=as_user(rsa_key)).text
    assert 'type="checkbox" value="TOP-002"' in page and 'value="TOP-001"' not in page


@pytest.mark.parametrize(
    ("hour", "text"),
    [(3, "evening"), (4, "morning"), (12, "afternoon"), (17, "afternoon"), (18, "evening")],
)
def test_greeting(hour, text):
    assert _greeting(hour) == f"Good {text}"


def test_home_names_the_soonest_of_many_trips(client, rsa_key, data_dir):  # noqa: F811
    _seed(data_dir)
    alice = as_user(rsa_key)
    start = _today() + timedelta(days=20)
    form = {"destination": "Soonest", "start": start.isoformat(), "end": start.isoformat()}
    assert _post(client, alice, "/trips", form).status_code == 303
    with _outfits(data_dir)._db() as closet:
        columns = [r[1] for r in closet.conn.execute("PRAGMA table_info(web_trips)")]
        swaps = {
            "ref": "lower(hex(randomblob(8)))",
            "destination": "'Later'",
            "start_day": f"'{(start + timedelta(days=5)).isoformat()}'",
            "end_day": f"'{(start + timedelta(days=5)).isoformat()}'",
        }
        values = ", ".join(swaps.get(c, c) for c in columns)
        for _ in range(50):
            closet.conn.execute(
                f"INSERT INTO web_trips ({', '.join(columns)}) SELECT {values} FROM web_trips "
                "WHERE destination = 'Soonest'"
            )
        closet.conn.commit()
    page = client.get("/", headers=alice).text
    assert "Soonest" in page and "Later" not in page


@pytest.mark.parametrize("day", ["", "2999-01-01"])
def test_a_refused_log_keeps_what_was_typed_and_ticked(client, rsa_key, data_dir, day):  # noqa: F811
    _seed(data_dir)
    form = {"date": day or _today().isoformat(), "item": ["TOP-001"], "names": 'my "lucky" kilt'}
    res = _post(client, as_user(rsa_key), "/today/worn", form)
    assert res.status_code == 422
    assert 'value="my &quot;lucky&quot; kilt"' in res.text
    assert 'value="TOP-001" checked' in res.text
