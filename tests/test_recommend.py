from datetime import date, datetime

import pytest

from outfit_agent.db import Outfit
from outfit_agent.events import Event
from outfit_agent.items import Item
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


@pytest.mark.parametrize(
    ("title", "big"),
    [
        ("Buy a present for Mom", False),
        ("Wrap birthday presents", False),
        ("Give a present to Mom", False),
        ("Mail birthday present to Sam", False),
        ("Pick up present at the mall", False),
        ("Presentation", True),
        ("Team presentations", True),
        ("Presenting to the board", True),
        ("Present to the board", True),
        ("Present our findings", True),
    ],
)
def test_presenting_is_formal_but_a_present_is_not(title, big):
    event = Event(title, datetime(2026, 11, 24, 12), datetime(2026, 11, 24, 13))
    assert (day_needs(ctx_for(TUE, 60, events=[event])).day_kind == "big day") is big


@pytest.mark.parametrize(
    ("title", "active"),
    [
        ("Lunch with Clifton", False),
        ("Forklift certification", False),
        ("Compliance training", False),
        ("New hire training", False),
        ("Team training", False),
        ("Training: Excel", False),
        ("Practice exam review", False),
        ("Practice-exam review", False),
        ("Dental practice visit", False),
        ("Gym", True),
        ("Lift", True),
        ("Lifting with Sam", True),
        ("Weightlifting", True),
        ("Practice", True),
        ("Practice at Field 2", True),
        ("Practice (away)", True),
        ("Practice - away", True),
        ("Training", True),
        ("Soccer practice", True),
        ("Volleyball practice", True),
        ("Team practice", True),
        ("Marathon training", True),
        ("Strength training", True),
        ("Cross-training", True),
        ("Grocery pickup", False),
        ("Pickup truck inspection", False),
        ("Pickup bike from the shop", False),
        ("Pick up football tickets", False),
        ("Return skis", False),
        ("Gymboree party", False),
        ("Return swimsuit", False),
        ("Hitchhiking documentary", False),
        ("Rate hike webinar", False),
        ("Run errands", False),
        ("Running late", False),
        ("Dry run", False),
        ("Grocery run", False),
        ("Pickup basketball", True),
        ("Pickup volleyball", True),
        ("Pick-up game", True),
        ("Hiking", True),
        ("Hike", True),
        ("Morning run", True),
        ("Trail running", True),
        ("Work out with Sam", True),
        ("Workouts", True),
        ("Gymnastics", True),
        ("Rock climbing", True),
        ("Swimming", True),
        ("Skiing", True),
        ("Intramurals", True),
    ],
)
def test_only_exercise_calls_for_workout_clothes(stocked, title, active):
    event = Event(title, datetime(2026, 11, 24, 17), datetime(2026, 11, 24, 18))
    sug = rules_outfit(ctx_for(TUE, 60, events=[event]), stocked.items(), [])
    assert bool(sug.bring) is active
    assert any("workout clothes" in tip for tip in sug.tips) is active


@pytest.mark.parametrize(
    ("title", "kind"),
    [
        ("Makeshift theater", "day out"),
        ("Redshift demo", "day out"),
        ("Work out with Sam", "day out"),
        ("Finalize taxes", "day out"),
        ("Classical concert", "day out"),
        ("Classic car show", "day out"),
        ("Example gallery", "day out"),
        ("Informal dinner", "day out"),
        ("Evening shift", "work day"),
        ("Shifts", "work day"),
        ("Night-shift", "work day"),
        ("Work", "work day"),
        ("Team meetings", "work day"),
        ("Advisory board", "work day"),
        ("Final exam", "class day"),
        ("Finals", "class day"),
        ("Exams", "class day"),
        ("Quizzes", "class day"),
        ("Yoga class", "class day"),
        ("Classes", "class day"),
        ("Masterclass", "class day"),
        ("Lectures", "class day"),
        ("Interviews", "big day"),
        ("Meet the clients", "big day"),
    ],
)
def test_event_words_set_the_kind_of_day(title, kind):
    event = Event(title, datetime(2026, 11, 24, 12), datetime(2026, 11, 24, 13))
    assert day_needs(ctx_for(TUE, 60, events=[event])).day_kind == kind


@pytest.mark.parametrize(
    ("name", "athletic"),
    [
        ("Navy sport coat", False),
        ("Navy sports coat", False),
        ("Sportcoat", False),
        ("Tweed sport jacket", False),
        ("Sport hoodie", True),
        ("Sports pullover", True),
        ("Sportswear zip-up", True),
        ("Passport travel vest", False),
        ("Soundtrack sweater", False),
        ("Tracksuit top", True),
        ("Gymshark hoodie", True),
    ],
)
def test_sport_coat_is_not_athletic_wear(name, athletic):
    # The two pieces tie unless the first is marked down as athletic, and a tie goes to the first.
    items = [Item("LYR-001", name, "layer"), Item("LYR-002", "Cardigan", "layer")]
    sug = rules_outfit(ctx_for(TUE, 55, occasion="client dinner"), items, [])
    assert sug.items == (["LYR-002"] if athletic else ["LYR-001"])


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


def test_warmth_shift_changes_advice_but_tips_quote_the_forecast(stocked):
    no_coat = [it for it in stocked.items() if it.category != "outerwear"]
    ctx = ctx_for(TUE, temp=40, feels=40)
    assert not any("bundle up" in t for t in rules_outfit(ctx, no_coat, []).tips)
    ctx.feels_shift = -8.0  # runs cold: 40°F feels like 32°F to them
    tips = rules_outfit(ctx, no_coat, []).tips
    [bundle] = [t for t in tips if "bundle up" in t]
    assert "40" in bundle and "32" not in bundle


def test_repick_retries_a_repeated_answer_then_uses_a_different_outfit(stocked):
    ctx, items = ctx_for(TUE, 60), stocked.items()
    last = rules_outfit(ctx, items, []).items
    same = {"items": last, "summary": "The same again"}

    chain = FakeChain(same, same, name="gemini")
    sug = suggest(ctx, items, [], chain, avoid=last)
    assert len(chain.prompts) == 2 and "repeated the outfit" in chain.prompts[1]
    assert sug.source == "rules" and set(sug.items) != set(last)

    other = rules_outfit(ctx, items, [], avoid=set(last)).items
    chain = FakeChain(same, {"items": other, "summary": "Something new"}, name="gemini")
    sug = suggest(ctx, items, [], chain, avoid=last)
    assert sug.source == "gemini" and sug.items == other


def test_repick_keeps_a_repeat_when_nothing_else_fits(stocked):
    have = [stocked.get(i) for i in ("TOP-002", "BTM-003", "SHO-001")]
    ids = [it.id for it in have]
    chain = FakeChain({"items": ids}, name="gemini")
    sug = suggest(ctx_for(TUE, 60), have, [], chain, restricted=True, avoid=ids)
    assert sug.source == "gemini" and len(chain.prompts) == 1


def test_repick_keeps_a_valid_answer_when_the_rules_find_no_outfit(stocked):
    cardigan = next(it for it in stocked.items() if it.category == "layer")
    ctx = ctx_for(TUE, 72)  # mild: the rules leave the only layer out and pick nothing
    assert rules_outfit(ctx, [cardigan], []).items == []
    chain = FakeChain({"items": [cardigan.id], "summary": "Just the cardigan"}, name="gemini")
    sug = suggest(ctx, [cardigan], [], chain, avoid=[cardigan.id])
    assert sug.source == "gemini" and sug.items == [cardigan.id] and len(chain.prompts) == 1


def test_vary_sends_back_a_recent_repeat_when_another_outfit_fits(stocked):
    ctx, items = ctx_for(TUE, 60), stocked.items()
    yesterday = rules_outfit(ctx, items, []).items
    history = [Outfit(day="2026-11-23", items=yesterday)]
    same = {"items": yesterday, "summary": "Yesterday again"}

    cli = suggest(ctx, items, history, FakeChain(same, name="gemini"))
    assert cli.source == "gemini" and cli.items == yesterday  # the CLI's behavior is unchanged

    chain = FakeChain(same, same, name="gemini")
    sug = suggest(ctx, items, history, chain, vary=True)
    assert len(chain.prompts) == 2 and "worn 1 day(s) ago" in chain.prompts[1]
    assert sug.source == "rules" and set(sug.items) != set(yesterday)
    top = next(i for i in yesterday if i.startswith("TOP"))
    assert top not in sug.items

    other = rules_outfit(ctx, items, history).items
    chain = FakeChain(same, {"items": other, "summary": "Something new"}, name="gemini")
    sug = suggest(ctx, items, history, chain, vary=True)
    assert sug.source == "gemini" and sug.items == other


def test_vary_keeps_a_repeat_when_nothing_else_fits(stocked):
    have = [stocked.get(i) for i in ("TOP-002", "BTM-003", "SHO-001")]
    ids = [it.id for it in have]
    history = [Outfit(day="2026-11-23", items=ids)]
    chain = FakeChain({"items": ids}, name="gemini")
    sug = suggest(ctx_for(TUE, 60), have, history, chain, restricted=True, vary=True)
    assert sug.source == "gemini" and len(chain.prompts) == 1
