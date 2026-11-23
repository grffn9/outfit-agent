"""The intended style (`--style`): what the model is told and how the offline rules lean."""

from datetime import date

import pytest

from outfit_agent import render
from outfit_agent.db import Outfit
from outfit_agent.pack import Trip, plan_trip
from outfit_agent.recommend import Context, SuggestionError, clean_style, rules_outfit, suggest
from outfit_agent.weather import summarize_day
from tests.conftest import FakeChain, hourly

TUE = date(2026, 11, 24)
GOOD = {"items": ["TOP-001", "BTM-002", "SHO-002"]}


def ctx_for(temp=66, style="", occasion=""):
    weather = summarize_day(hourly(TUE, temp), TUE)
    return Context(day=TUE, weather=weather, style=style, occasion=occasion)


def test_style_reaches_the_model_and_ranks_below_weather_and_events(stocked):
    chain = FakeChain(GOOD)
    suggest(ctx_for(style="preppy"), stocked.items(), [], chain)
    prompt = chain.prompts[0]
    assert "Intended style: preppy" in prompt
    assert "Weather, formal events and item notes still come first" in prompt


def test_no_style_leaves_the_prompt_unchanged(stocked):
    chain = FakeChain(GOOD)
    suggest(ctx_for(), stocked.items(), [], chain)
    assert "Intended style" not in chain.prompts[0]
    assert "intended style" not in chain.prompts[0]


def test_offline_rules_lean_toward_a_known_style(stocked):
    plain = rules_outfit(ctx_for(), stocked.items(), [])
    preppy = rules_outfit(ctx_for(style="preppy"), stocked.items(), [])
    assert "TOP-001" not in plain.items  # without a style, the tee or henley wins
    assert {"TOP-001", "BTM-002"} <= set(preppy.items)  # oxford and chinos
    assert "preppy" in preppy.why and not preppy.warnings


def test_offline_rules_match_the_users_own_words_against_items(stocked):
    plain = rules_outfit(ctx_for(), stocked.items(), [])
    sug = rules_outfit(ctx_for(style="white and clean"), stocked.items(), [])
    assert "TOP-001" not in plain.items
    assert "TOP-001" in sug.items and not sug.warnings  # White oxford shirt


def test_offline_rules_do_not_invert_a_negated_style(stocked):
    plain = rules_outfit(ctx_for(), stocked.items(), [])
    sug = rules_outfit(ctx_for(style="not preppy"), stocked.items(), [])
    assert sug.items == plain.items
    assert "not preppy" in sug.warnings[0]


def test_style_does_not_override_a_formal_event(stocked):
    ctx = ctx_for(style="athleisure", occasion="job interview")
    sug = rules_outfit(ctx, stocked.items(), [])
    assert {"TOP-001", "BTM-002"} <= set(sug.items)


def test_style_does_not_repeat_yesterdays_top(stocked):
    history = [Outfit(day="2026-11-23", items=["TOP-001", "BTM-002", "SHO-002"])]
    sug = rules_outfit(ctx_for(style="preppy"), stocked.items(), history)
    assert "TOP-001" not in sug.items


def test_offline_rules_warn_when_they_cannot_apply_a_style(stocked):
    sug = rules_outfit(ctx_for(style="cottagecore"), stocked.items(), [])
    assert sug.items and "cottagecore" in sug.warnings[0]
    assert "cottagecore" not in sug.why


def test_clean_style_collapses_whitespace_and_limits_length():
    assert clean_style("  dark\n  academia ") == "dark academia"
    assert clean_style("   ") == "" and clean_style(None) == ""
    with pytest.raises(SuggestionError, match="200 characters"):
        clean_style("x" * 201)


def trip(style=""):
    return Trip("Burlington, VT", date(2026, 12, 18), date(2026, 12, 20), style=style)


def test_style_reaches_the_trip_prompt_and_plan(stocked):
    chain = FakeChain({"pack": ["TOP-001", "BTM-002", "SHO-002"]})
    plan = plan_trip(trip("preppy"), stocked.items(), [], chain)
    assert "Intended style: preppy" in chain.prompts[0]
    assert "Weather, formal events and item notes still come first" in chain.prompts[0]
    assert plan.style == "preppy"
    assert "Style: preppy" in render.trip(plan, {it.id: it for it in stocked.items()}, [])


def test_trip_without_a_style_has_no_style_lines(stocked):
    chain = FakeChain({"pack": ["TOP-001", "BTM-002", "SHO-002"]})
    plan = plan_trip(trip(), stocked.items(), [], chain)
    assert "ntended style" not in chain.prompts[0]
    assert "Style:" not in render.trip(plan, {it.id: it for it in stocked.items()}, [])


def test_offline_trip_uses_the_style_and_warns_only_once(stocked):
    preppy = plan_trip(trip("preppy"), stocked.items(), [], None)
    assert "BTM-002" in preppy.pack and not preppy.warnings  # chinos
    unknown = plan_trip(trip("cottagecore"), stocked.items(), [], None)
    assert len([w for w in unknown.warnings if "cottagecore" in w]) == 1
