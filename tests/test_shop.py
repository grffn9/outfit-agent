"""Going-shopping mode: budgets, store choice, model answers, product links and the CLI."""

import io
import urllib.error
from datetime import date
from pathlib import Path

import pytest

from outfit_agent import links, llm, shop


@pytest.mark.parametrize(
    ("name", "exe", "expected"),
    [
        ("claude", "claude", ["--tools", "WebSearch,WebFetch"]),
        ("gemini", "agy", ["--mode", "plan"]),
    ],
)
def test_web_calls_get_read_only_search_tools(name, exe, expected, monkeypatch):
    monkeypatch.setattr(llm.shutil, "which", lambda cmd: f"/bin/{exe}" if cmd == exe else None)
    cmd, _ = llm.Backend(name).command("find a coat", [], Path("."), web=True)
    joined = " ".join(cmd)
    assert " ".join(expected) in joined
    assert "Bash" not in joined and "Write" not in joined


def test_web_calls_skip_backends_without_verified_search(monkeypatch):
    called = []

    def fake_run(self, prompt, images=None, web=False):
        called.append((self.name, web))
        return '{"picks": []}'

    monkeypatch.setattr(llm.Backend, "run", fake_run)
    chain = llm.Chain.parse("copilot,claude")
    assert chain.ask_json("find a coat", web=True) == {"picks": []}
    assert called == [("claude", True)] and chain.last_backend == "claude"
    with pytest.raises(llm.LLMError, match="web search"):
        llm.Chain.parse("copilot").ask_json("find a coat", web=True)


# ---- product links -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://www.uniqlo.com/us/en/products/E422992-000/00", True),
        ("https://uniqlo.com/us/en/products/E1", True),
        ("http://www.uniqlo.com/us/en/products/E1", False),  # not https
        ("https://www.uniqlo.com/", False),  # the home page isn't a product
        ("https://uniqlo.com.evil.example/products/E1", False),
        ("https://notuniqlo.com/products/E1", False),
        ("https://www.uniqlo.com@evil.example/products/E1", False),
        ("https://user:pw@www.uniqlo.com/products/E1", False),
        ("https://www.uniqlo.com:8443/products/E1", False),
        ("https://www.uniqlo.com/products/E1\nhttps://evil.example/", False),
        ("https://127.0.0.1/products/E1", False),
        ("not a url", False),
    ],
)
def test_links_must_be_https_product_paths_on_the_store(url, ok):
    assert links.on_domain(url, "uniqlo.com") is ok


URL = "https://www.uniqlo.com/us/en/products/E1"
NAME = "Crew Neck T-Shirt"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, "<title>Unisex Crew Neck T-Shirt | UNIQLO US</title>", "ok"),
        (200, '<title data-x="1">Crew &amp; Neck Tee</title>', "ok"),
        (404, "", "dead"),
        (410, "", "dead"),
        (200, "<title>Product not found</title>", "dead"),
        (200, "<title>This item is no longer available</title>", "dead"),
        (403, "", "unchecked"),  # many stores block scripts: that says nothing about the page
        (429, "", "unchecked"),
        (503, "", "unchecked"),
        (0, "", "unchecked"),  # network failure
        (200, "<title>Black Slim Jeans | UNIQLO US</title>", "unchecked"),  # a different product
        (200, "<html>no title</html>", "unchecked"),
    ],
)
def test_check_link_reports_what_the_page_shows(status, body, expected):
    assert links.check_link(URL, "uniqlo.com", NAME, lambda u, d: (status, u, body)) == expected


def test_check_link_never_fetches_a_url_off_the_store():
    def explode(url, domain):
        raise AssertionError("should not fetch")

    assert links.check_link("https://evil.example/p/1", "uniqlo.com", NAME, explode) == "dead"


class Page(io.BytesIO):
    status = 200


class FakeOpener:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.urls = []

    def open(self, req, timeout=None):
        self.urls.append(req.full_url)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def redirect(url, location):
    return urllib.error.HTTPError(url, 302, "Found", {"Location": location}, io.BytesIO())


def test_fetch_follows_redirects_inside_the_store():
    opener = FakeOpener(redirect(URL, "/us/en/products/E2"), Page(b"<title>Crew</title>"))
    status, final, body = links.fetch_page(URL, "uniqlo.com", opener)
    assert (status, final) == (200, "https://www.uniqlo.com/us/en/products/E2")
    assert "Crew" in body and len(opener.urls) == 2


@pytest.mark.parametrize(
    "location", ["https://evil.example/p", "http://127.0.0.1/admin", "https://www.uniqlo.com/"]
)
def test_fetch_stops_at_a_redirect_off_the_store_or_to_the_home_page(location):
    opener = FakeOpener(redirect(URL, location))
    assert links.fetch_page(URL, "uniqlo.com", opener)[0] == 404
    assert opener.urls == [URL]


def test_fetch_gives_up_on_a_redirect_loop_and_network_errors():
    opener = FakeOpener(*[redirect(URL, URL) for _ in range(10)])
    assert links.fetch_page(URL, "uniqlo.com", opener)[0] == 0
    assert len(opener.urls) <= 6
    opener = FakeOpener(urllib.error.URLError("no route"))
    assert links.fetch_page(URL, "uniqlo.com", opener)[0] == 0


# ---- money, stores and wants -------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "cents"),
    [("200", 20000), ("$200", 20000), ("$ 49.90", 4990), ("1,200.50", 120050), ("0.99", 99)],
)
def test_parse_money(text, cents):
    assert shop.parse_money(text) == cents


@pytest.mark.parametrize("text", ["", "0", "-5", "abc", "1e3", "12.345", "1,20", "nan", "inf"])
def test_parse_money_rejects_anything_but_a_positive_amount(text):
    with pytest.raises(shop.ShopError):
        shop.parse_money(text)


def test_money_formatting():
    assert shop.money(20000) == "$200"
    assert shop.money(4990) == "$49.90"
    assert shop.money(120050) == "$1,200.50"


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("navy chore coat $68", 6800),
        ("wool scarf $ 24.50 on sale", 2450),
        ("rain jacket 80 dollars", 8000),
        ("Levi's 501 jeans", None),  # a model number isn't a price
    ],
)
def test_price_in_text(text, cents):
    assert shop.price_in_text(text) == cents


def test_named_stores_match_the_catalog_and_unknown_ones_are_kept():
    stores = shop.parse_stores("h&m, LL Bean, Bob's Thrift, H and M")
    assert [s.name for s in stores] == ["H&M", "L.L.Bean", "Bob's Thrift"]
    assert stores[1].domain == "llbean.com"
    assert stores[2].domain == "" and stores[2].search_url("jeans") == ""


def test_store_search_links_encode_the_query():
    uniqlo = shop.find_store("uniqlo")
    assert uniqlo.search_url("rain jacket & hat") == (
        "https://www.uniqlo.com/us/en/search?q=rain+jacket+%26+hat"
    )


@pytest.mark.parametrize(
    ("text", "category"),
    [
        ("jeans", "bottom"),
        ("winter coat", "outerwear"),
        ("dress shirt", "top"),
        ("dress shoes", "shoes"),
        ("black dresses", "dress"),
        ("t-shirts", "top"),
        ("wool beanie", "accessory"),
        ("chelsea boots", "shoes"),
        ("navy blazer", "outerwear"),
        ("mystery thing", "top"),
    ],
)
def test_want_category(text, category):
    assert shop.want_category(text) == category


def test_parse_wants_splits_and_dedupes():
    wants = shop.parse_wants("jeans, rain jacket and boots; Jeans")
    assert [(w.kind, w.category) for w in wants] == [
        ("jeans", "bottom"),
        ("rain jacket", "outerwear"),
        ("boots", "shoes"),
    ]


def test_gaps_in_a_full_closet_and_an_empty_one(stocked):
    assert [g.kind for g in shop.wardrobe_gaps(stocked.items())] == ["dress shirt"]
    kinds = {g.category for g in shop.wardrobe_gaps([])}
    assert {"top", "bottom", "shoes", "outerwear", "layer"} <= kinds


def test_gaps_notice_missing_rain_and_winter_coats(stocked):
    stocked.set_status(["OUT-001", "OUT-002"], "retired")
    kinds = [g.kind for g in shop.wardrobe_gaps(stocked.items())]
    assert "rain jacket" in kinds and "warm winter coat" in kinds


@pytest.mark.parametrize(
    ("category", "share", "store"),
    [
        ("outerwear", 250_00, "L.L.Bean"),  # room for the best quality
        ("outerwear", 110_00, "Uniqlo"),  # best quality that fits, not the priciest
        ("outerwear", 60_00, "Old Navy"),
        ("outerwear", 10_00, None),
        ("shoes", 80_00, "Quince"),  # Uniqlo doesn't really do shoes
    ],
)
def test_best_store_balances_quality_and_price(category, share, store):
    pick = shop.best_store(category, share, list(shop.STORES))
    assert (pick.name if pick else None) == store


def request(mode="online", budget=150_00, stores=None, wants="", items=()):
    return shop.ShopRequest(
        mode=mode,
        budget=budget,
        items=list(items),
        day=date(2026, 11, 23),
        stores=list(stores) if stores is not None else list(shop.STORES),
        wants=shop.parse_wants(wants),
    )


def test_offline_plan_uses_the_budget_without_going_over(stocked):
    req = request(wants="jeans, rain jacket", items=stocked.items())
    plan = shop.rules_plan(req)
    assert [p.category for p in plan.picks] == ["bottom", "outerwear"]
    assert plan.total <= req.budget and plan.total >= 120_00
    assert plan.source == "rules"
    assert all(p.link == "search" and p.url.startswith("https://") for p in plan.picks)


def test_offline_in_person_plan_stays_in_the_named_stores():
    req = request("in-person", 80_00, shop.parse_stores("Target"), "jeans, tee")
    plan = shop.rules_plan(req)
    assert {p.store for p in plan.picks} == {"Target"} and plan.total <= 80_00
    assert all(p.url == "" for p in plan.picks)  # no links for a walk-in plan


def test_offline_plan_says_what_a_tiny_budget_cannot_cover():
    plan = shop.rules_plan(request(budget=5_00, wants="winter coat"))
    assert plan.picks == [] and any("winter coat" in t for t in plan.tips)
