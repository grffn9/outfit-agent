from datetime import date, datetime

import pytest

from outfit_agent.db import Outfit
from outfit_agent.events import Event
from outfit_agent.llm import LLMError
from outfit_agent.recommend import (
    Context,
    SuggestionError,
    check_answer,
    day_needs,
    rules_outfit,
    suggest,
)
from outfit_agent.weather import summarize_day
from tests.conftest import FakeChain, hourly

TUE = date(2026, 11, 24)
SAT = date(2026, 11, 28)
LECTURE = Event(
    "CS 2102 Lecture",
    datetime(2026, 11, 24, 10),
    datetime(2026, 11, 24, 10, 50),
    "Science Hall 120",
)
GYM = Event("Gym", datetime(2026, 11, 24, 17), datetime(2026, 11, 24, 18), "Rec Center")


def ctx_for(day, temp, feels=None, chance=0, precip=0.0, events=(), occasion=""):
    w = summarize_day(hourly(day, temp, feels, chance, precip, code=63 if precip else 3), day)
    return Context(
        day=day, place="Springfield, MA", weather=w, events=list(events), occasion=occasion
    )


def names(stocked, ids):
    return {stocked.get(i).name for i in ids}


def test_cold_rainy_class_day(stocked):
    ctx = ctx_for(TUE, temp=38, feels=30, chance=80, precip=0.3, events=[LECTURE, GYM])
    history = [Outfit(day="2026-11-23", items=["TOP-003", "BTM-001", "SHO-001"])]
    sug = rules_outfit(ctx, stocked.items(), history)
    picked = names(stocked, sug.items)
    assert "Navy henley" not in picked  # worn yesterday
    assert {"Black puffer", "Leather boots", "Wool beanie"} <= picked  # warm, dry feet
    assert len([i for i in sug.items if i.startswith("LYR")]) == 1
    assert names(stocked, sug.bring) == {"Black running tee", "Running shorts"}
    assert any("Gym" in t for t in sug.tips) and any("umbrella" in t for t in sug.tips)
    assert sug.source == "rules"


def test_hot_free_saturday_is_light_and_relaxed(stocked):
    ctx = ctx_for(SAT, temp=88)
    sug = rules_outfit(ctx, stocked.items(), [])
    cats = [stocked.get(i).category for i in sug.items]
    assert "outerwear" not in cats and "layer" not in cats
    assert day_needs(ctx).day_kind == "free day"
    assert stocked.get(next(i for i in sug.items if i.startswith("TOP"))).warmth == 1


def test_interview_raises_formality(stocked):
    ctx = ctx_for(TUE, temp=60, occasion="career fair interview")
    picked = names(stocked, rules_outfit(ctx, stocked.items(), []).items)
    assert {"White oxford shirt", "Khaki chinos"} <= picked


def test_rotation_avoids_the_same_outfit_two_days_running(stocked):
    items, history = stocked.items(), []
    tops = []
    for n in range(3):
        day = date(2026, 11, 23 + n)
        sug = rules_outfit(ctx_for(day, temp=70, events=[LECTURE]), items, history)
        tops.append(next(i for i in sug.items if i.startswith("TOP")))
        history.insert(0, Outfit(day=day.isoformat(), items=sug.items))
    assert len(set(tops)) == 3


def test_llm_answer_is_checked_and_retried(stocked):
    bad = {"items": ["TOP-001", "BTM-009", "SHO-001"]}
    good = {
        "items": ["TOP-001", "BTM-002", "SHO-002"],
        "summary": "Smart for class",
        "why": "Chinos and an oxford.",
        "tips": "Bring an umbrella",
    }
    chain = FakeChain(bad, good, name="gemini")
    sug = suggest(ctx_for(TUE, 50, events=[LECTURE]), stocked.items(), [], chain)
    assert sug.items == ["TOP-001", "BTM-002", "SHO-002"] and sug.source == "gemini"
    assert sug.tips == ["Bring an umbrella"]
    assert "BTM-009" in chain.prompts[1] and "Science Hall 120" in chain.prompts[0]
    assert "runs a bit large" in chain.prompts[0]  # item notes reach the model


def test_falls_back_to_rules_when_no_llm_answers(stocked):
    chain = FakeChain(LLMError("all LLM backends failed: copilot: quota"))
    sug = suggest(ctx_for(TUE, 50), stocked.items(), [], chain)
    assert sug.source == "rules" and "quota" in sug.warnings[0]


def test_what_i_have_mode_only_uses_those_items(stocked):
    have = [stocked.get(i) for i in ("TOP-002", "BTM-003", "LYR-002")]
    chain = FakeChain({"items": ["TOP-002", "BTM-003", "LYR-002"], "tips": ["No shoes!"]})
    sug = suggest(ctx_for(TUE, 55), have, [], chain, restricted=True)
    assert sug.items == ["TOP-002", "BTM-003", "LYR-002"]
    assert "ONLY the items listed" in chain.prompts[0] and "OUT-001" not in chain.prompts[0]
    offline = suggest(ctx_for(TUE, 55), have, [], None, restricted=True)
    assert set(offline.items) <= {"TOP-002", "BTM-003", "LYR-002"}


def test_check_answer_rules(stocked):
    allowed = {it.id: it for it in stocked.items()}
    with pytest.raises(SuggestionError, match="more than one bottom"):
        check_answer({"items": ["TOP-001", "BTM-001", "BTM-002", "SHO-001"]}, allowed, True)
    with pytest.raises(SuggestionError, match="needs shoes"):
        check_answer({"items": ["TOP-001", "BTM-001"]}, allowed, True)
    with pytest.raises(SuggestionError, match="top and a bottom"):
        check_answer({"items": ["TOP-001", "SHO-001"]}, allowed, True)
    ok = check_answer(
        {"items": ["top-001", "BTM-001", "SHO-001", "TOP-001"], "bring": ["TOP-004", "TOP-001"]},
        allowed,
        True,
    )
    assert ok.items == ["TOP-001", "BTM-001", "SHO-001"] and ok.bring == ["TOP-004"]
