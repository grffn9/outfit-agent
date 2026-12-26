"""Going-shopping mode: budgets, store choice, model answers, product links and the CLI."""

import io
import json
import re
import urllib.error
from datetime import date
from pathlib import Path

import pytest

from outfit_agent import cli, links, llm, shop
from outfit_agent.db import Closet
from tests.conftest import CLOSET, FakeChain


def claude_web_command(monkeypatch, domains):
    monkeypatch.setattr(llm.shutil, "which", lambda cmd: "/bin/claude" if cmd == "claude" else None)
    cmd, _ = llm.Backend("claude").command("find a coat", [], Path("."), web=True, domains=domains)
    return cmd


def flag_values(cmd: list[str], flag: str) -> list[str]:
    """The arguments after `flag`, up to the next flag."""
    start = cmd.index(flag) + 1
    end = next((i for i in range(start, len(cmd)) if cmd[i].startswith("--")), len(cmd))
    return cmd[start:end]


def test_web_calls_get_read_only_search_tools(monkeypatch):
    cmd = claude_web_command(monkeypatch, ("hm.com",))
    joined = " ".join(cmd)
    assert flag_values(cmd, "--tools") == ["WebSearch,WebFetch"]
    assert "Bash" not in joined and "Write" not in joined


def test_claude_web_fetch_is_limited_to_the_store_sites_and_their_subdomains(monkeypatch):
    cmd = claude_web_command(monkeypatch, ("hm.com", "Target.com"))
    assert flag_values(cmd, "--allowedTools") == [
        "WebSearch",
        "WebFetch(domain:hm.com)",
        "WebFetch(domain:*.hm.com)",  # www2.hm.com: the bare rule doesn't match subdomains
        "WebFetch(domain:target.com)",
        "WebFetch(domain:*.target.com)",
    ]
    # Anything else is denied without a prompt, and no settings file can allow more.
    assert flag_values(cmd, "--permission-mode") == ["dontAsk"]
    assert flag_values(cmd, "--setting-sources") == [""]
    assert "--strict-mcp-config" in cmd


def test_claude_web_search_without_store_sites_gets_no_web_tools(monkeypatch):
    cmd = claude_web_command(monkeypatch, ())
    assert flag_values(cmd, "--tools") == [""]  # the search hook would deny every search
    assert not any("Web" in arg for arg in cmd)


@pytest.mark.parametrize(
    "bad", ["evil.example) Bash(*", "hm.com,Bash", "*.hm.com", "localhost", "hm com", "-x.com", ""]
)
def test_claude_web_skips_domains_that_are_not_plain_hostnames(monkeypatch, bad):
    cmd = claude_web_command(monkeypatch, (bad, "uniqlo.com"))
    assert flag_values(cmd, "--allowedTools") == [
        "WebSearch",
        "WebFetch(domain:uniqlo.com)",
        "WebFetch(domain:*.uniqlo.com)",
    ]


def test_web_calls_pass_the_store_domains_to_the_claude_cli(monkeypatch):
    seen = []

    def fake_run(self, prompt, images=None, web=False, domains=()):
        seen.append((self.name, web, domains))
        return '{"picks": []}'

    monkeypatch.setattr(llm.Backend, "run", fake_run)
    chain = llm.Chain.parse("claude")
    assert chain.ask_json("find a coat", web=True, domains=["hm.com"]) == {"picks": []}
    assert seen == [("claude", True, ("hm.com",))]


def test_agy_rejects_web_search_to_keep_all_tools_disabled(monkeypatch):
    monkeypatch.setattr(llm, "_find_agy", lambda: "/bin/agy")
    with pytest.raises(llm.LLMError, match="no web search"):
        llm.Backend("gemini").command("find a coat", [], Path("."), web=True)


def test_web_calls_skip_backends_without_verified_search(monkeypatch):
    called = []

    def fake_run(self, prompt, images=None, web=False, domains=()):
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


@pytest.mark.parametrize(
    "location", ["https://[bad/p", "//[bad/p", "https://www.uniqlo.com:bad/products/E2"]
)
def test_a_malformed_redirect_leaves_the_link_unchecked(location):
    opener = FakeOpener(redirect(URL, location))
    assert links.fetch_page(URL, "uniqlo.com", opener) == (0, URL, "")
    assert opener.urls == [URL]

    def fetch(url, domain):
        return links.fetch_page(url, domain, FakeOpener(redirect(URL, location)))

    assert links.check_link(URL, "uniqlo.com", NAME, fetch) == "unchecked"


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/us/en/crew neck/E2?color=dark blue", "/us/en/crew%20neck/E2?color=dark%20blue"),
        ("https://www.uniqlo.com/crew neck%20tee#size m", "/crew%20neck%20tee#size%20m"),
        (" /us/en/products/E2 ", "/us/en/products/E2"),
    ],
)
def test_fetch_percent_encodes_spaces_in_a_redirect(location, expected):
    opener = FakeOpener(redirect(URL, location), Page(b"<title>Crew</title>"))
    status, final, _ = links.fetch_page(URL, "uniqlo.com", opener)
    assert (status, final) == (200, f"https://www.uniqlo.com{expected}")
    assert opener.urls == [URL, final]


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/crew neck",
        "https://evil.example .uniqlo.com/p",  # a space in the host is never encoded away
        "https://www.uniqlo.com\\@evil.example/crew neck",
        "https://www.uniqlo.com/ ",
    ],
)
def test_encoding_a_redirect_does_not_loosen_the_domain_check(location):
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


EURO = shop.market_for("FR").currency
POUND = shop.market_for("GB").currency


@pytest.mark.parametrize(
    ("text", "cents"),
    [("49,90", 4990), ("€49,90", 4990), ("€ 49,9", 4990), ("1.299,00", 129900),
     ("1.299", 129900), ("1.234.567,89", 123456789), ("1,20", 120), ("49.90", 4990),
     ("1,200", 120000), ("1,200.50", 120050), ("€200", 20000)],
)  # fmt: skip
def test_parse_money_reads_decimal_commas_in_the_euro_area(text, cents):
    assert shop.parse_money(text, EURO) == cents


@pytest.mark.parametrize("currency", [shop.USD, POUND])
def test_outside_the_euro_area_a_comma_still_groups_thousands(currency):
    assert shop.parse_money("1,200", currency) == 120000
    assert shop.parse_money("1,200.50", currency) == 120050
    for text in ("49,90", "1.299,00", "1,20"):
        with pytest.raises(shop.ShopError):
            shop.parse_money(text, currency)


@pytest.mark.parametrize("text", ["0,00", "1.2,50", "1,234,5", "1.23.456", "49,90,1", "abc"])
def test_parse_money_rejects_broken_euro_amounts(text):
    with pytest.raises(shop.ShopError):
        shop.parse_money(text, EURO)


CANADIAN = shop.market_for("CA").currency
AUSTRALIAN = shop.market_for("AU").currency


@pytest.mark.parametrize(
    ("cur", "text", "cents"),
    [(shop.USD, "200 dollars", 20000), (shop.USD, "200 USD", 20000), (shop.USD, "USD 200", 20000),
     (shop.USD, "$49.90 usd", 4990), (shop.USD, "USD $1,200.50", 120050),
     (shop.USD, "US$200 USD", 20000), (shop.USD, "1 dollar", 100), (shop.USD, "50 bucks", 5000),
     (CANADIAN, "200 CAD", 20000), (CANADIAN, "CAD 200", 20000), (CANADIAN, "C$200 CAD", 20000),
     (CANADIAN, "200 dollars", 20000), (AUSTRALIAN, "200 AUD", 20000),
     (AUSTRALIAN, "AUD 200", 20000), (AUSTRALIAN, "A$200 AUD", 20000),
     (AUSTRALIAN, "200 dollars", 20000), (POUND, "49.90 GBP", 4990), (POUND, "GBP 49.90", 4990),
     (POUND, "200 pounds", 20000), (POUND, "24 quid", 2400), (EURO, "49,90 EUR", 4990),
     (EURO, "EUR 1.299,00", 129900), (EURO, "200 euros", 20000), (EURO, "200 euro", 20000)],
)  # fmt: skip
def test_parse_money_takes_the_markets_own_code_or_word(cur, text, cents):
    assert shop.parse_money(text, cur) == cents


@pytest.mark.parametrize(
    ("cur", "text"),
    [(shop.USD, "200 CAD"), (shop.USD, "EUR 200"), (shop.USD, "200 pounds"),
     (shop.USD, "€200 USD"), (shop.USD, "USD C$200"), (CANADIAN, "200 USD"),
     (CANADIAN, "US$200 CAD"), (AUSTRALIAN, "CAD 200"), (POUND, "200 euros"),
     (POUND, "200 dollars"), (EURO, "GBP 200"), (EURO, "$200 EUR"), (shop.USD, "dollars"),
     (shop.USD, "0 USD"), (shop.USD, "200 USD CAD")],
)  # fmt: skip
def test_parse_money_refuses_another_currencys_code_or_word(cur, text):
    with pytest.raises(shop.ShopError):
        shop.parse_money(text, cur)


NEW_ZEALAND = shop.market_for("NZ").currency
SINGAPORE = shop.custom_market("SG", currency="SGD 1.3").currency


@pytest.mark.parametrize(
    ("cur", "text"),
    [(NEW_ZEALAND, t) for t in ("200 dollars", "200 bucks", "$200 dollars", "NZ$200 dollars",
                                "200 NZD", "NZD 200", "NZ$200", "NZD 200 dollars")]
    + [(SINGAPORE, t) for t in ("200 dollars", "200 bucks", "$200 dollars", "S$200 dollars",
                                "200 SGD", "SGD 200", "S$200")],
)  # fmt: skip
def test_parse_money_takes_dollars_beside_a_marked_dollar_code(cur, text):
    assert shop.parse_money(text, cur) == 20000


@pytest.mark.parametrize(
    ("cur", "text"),
    [(NEW_ZEALAND, "200 AUD"), (NEW_ZEALAND, "US$200 dollars"), (NEW_ZEALAND, "€200 dollars"),
     (NEW_ZEALAND, "200 AUD dollars"), (NEW_ZEALAND, "dollars"), (SINGAPORE, "200 AUD"),
     (SINGAPORE, "US$200 dollars"), (shop.market_for("MX").currency, "200 dollars"),
     (shop.custom_market("PL", currency="PLN 3.8").currency, "200 dollars")],
)  # fmt: skip
def test_parse_money_with_a_marked_code_refuses_another_currencys_name(cur, text):
    with pytest.raises(shop.ShopError):
        shop.parse_money(text, cur)


def test_money_errors_show_an_example_in_the_markets_own_style():
    with pytest.raises(shop.ShopError, match=r"like 200 or 49,90, got 'abc'"):
        shop.parse_money("abc", EURO)
    with pytest.raises(shop.ShopError, match=r"like 200 or 49\.90, got '49,90'"):
        shop.parse_money("49,90", POUND)


@pytest.mark.parametrize(
    ("text", "cents"),
    [("wool scarf €49,90", 4990), ("wool scarf 49,90 €", 4990), ("rain jacket 49,90 euros", 4990),
     ("wool coat €1.299,00", 129900), ("wool coat 1.299,00 € on sale", 129900),
     ("wool scarf €24.50", 2450), ("coat €1,200", 120000), ("Levi's 501 jeans", None)],
)  # fmt: skip
def test_price_in_text_reads_decimal_commas_in_the_euro_area(text, cents):
    assert shop.price_in_text(text, EURO) == cents


@pytest.mark.parametrize(
    ("text", "cents"),
    [("wool coat €1.299,00", None), ("wool coat 1.299,50 €", None), ("scarf $49,90", None),
     ("coat $1,200", 120000), ("coat $68, size M", 6800), ("coat $68.", 6800)],
)  # fmt: skip
def test_price_in_text_outside_the_euro_area_reads_no_part_of_a_euro_style_price(text, cents):
    assert shop.price_in_text(text) == cents


def test_without_price_drops_a_whole_euro_style_price():
    assert shop.without_price("wool coat €1.299,00", EURO) == "wool coat"
    assert shop.without_price("grey scarf 49,90 €", EURO) == "grey scarf"


@pytest.mark.parametrize(
    ("cur", "text"),
    [(EURO, "jeans size 38 €49,90"), (EURO, "jeans size 38€49,90"), (EURO, "jeans 38 € 49,90"),
     (EURO, "boots size 38,5 €49,90"), (EURO, "jeans size 38 EUR 49,90"),
     (POUND, "jeans size 32 £40"), (POUND, "boots size 8.5 £40"), (POUND, "belt size 32 £.99"),
     (POUND, "jeans size 32 GBP 40"), (shop.USD, "jeans size 32 £40")],
)  # fmt: skip
def test_a_number_on_each_side_of_a_euro_or_pound_sign_is_asked_about(cur, text):
    assert shop.price_in_text(text, cur) is None
    assert shop.without_price(text, cur) == text


@pytest.mark.parametrize(
    ("cur", "text", "cents", "name"),
    [(EURO, "jeans size 38, €49,90", 4990, "jeans size 38"),
     (EURO, "jeans €49,90 size 38", 4990, "jeans size 38"),
     (EURO, "jeans size 38 49,90 €", 4990, "jeans size 38"),
     (EURO, "jeans €80 €49,90", 4990, "jeans"),  # the old price, then the new one
     (POUND, "jeans £40 size 32", 4000, "jeans size 32"),
     (POUND, "jeans 40£", 4000, "jeans")],
)  # fmt: skip
def test_a_clear_euro_or_pound_price_is_still_read_beside_a_size(cur, text, cents, name):
    assert shop.price_in_text(text, cur) == cents
    assert shop.without_price(text, cur) == name


@pytest.mark.parametrize(
    ("cur", "text", "cents"),
    [(EURO, "49,90 €", 4990), (EURO, "49,90€", 4990), (EURO, "49,90\u00a0€", 4990),
     (EURO, "1.299,00 €", 129900), (EURO, "200 €", 20000), (POUND, "49.90 £", 4990)],
)  # fmt: skip
def test_parse_money_takes_the_markets_own_sign_after_the_amount(cur, text, cents):
    assert shop.parse_money(text, cur) == cents


@pytest.mark.parametrize(
    ("cur", "text"),
    [(EURO, "38 €49,90"), (EURO, "€"), (EURO, "0 €"), (EURO, "49,90 £"), (POUND, "49.90 €"),
     (shop.USD, "49.90 €")],
)  # fmt: skip
def test_parse_money_rejects_a_foreign_or_misplaced_sign_after_the_amount(cur, text):
    with pytest.raises(shop.ShopError):
        shop.parse_money(text, cur)


def test_a_euro_area_model_answer_may_write_its_price_with_a_comma():
    germany = shop.market_for("DE")
    req = shop.ShopRequest(
        mode="in-person",
        budget=100_00,
        items=[],
        day=date(2026, 3, 2),
        stores=[shop.find_store("Zara", germany)],
        market=germany,
    )
    answer = {"picks": [{"name": "Merino crewneck", "category": "layer", "store": "Zara",
                         "price": "49,90", "why": "warm", "pairs_with": []}]}  # fmt: skip
    assert shop.check_plan_answer(answer, req).picks[0].price == 4990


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
        ("trainers", "shoes"),
        ("boot", "shoes"),
        ("white sneaker", "shoes"),
        ("sandal", "shoes"),
        ("loafer", "shoes"),
        ("high tops", "shoes"),
        ("flip flops", "shoes"),
        ("jean", "bottom"),
        ("chino", "bottom"),
        ("sweatpants", "bottom"),
        ("raincoats", "outerwear"),
        ("trench", "outerwear"),
        ("puffer", "outerwear"),
        ("puffer vest", "layer"),
        ("suit", "outerwear"),
        ("dress watches", "accessory"),
        ("wool scarves", "accessory"),
        ("short sleeve polo", "top"),
        ("boots to wear with a dress", "shoes"),
        ("slip in shoes", "shoes"),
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


@pytest.mark.parametrize(
    ("text", "kinds"),
    [
        ("black and white sneakers", ["black and white sneakers"]),
        ("jeans, striped blue and off-white shirt", ["jeans", "striped blue and off-white shirt"]),
        ("red and dark green dress", ["red and dark green dress"]),
        ("black-and-white scarf", ["black-and-white scarf"]),
        ("sneakers in black and white", ["sneakers in black and white"]),
        ("boots and black and white sneakers", ["boots", "black and white sneakers"]),
        ("jeans in black and white sneakers", ["jeans in black", "white sneakers"]),
        ("black jeans and white sneakers", ["black jeans", "white sneakers"]),
        ("rain jacket and boots", ["rain jacket", "boots"]),
    ],
)
def test_parse_wants_keeps_color_pairs_together(text, kinds):
    assert [w.kind for w in shop.parse_wants(text)] == kinds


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


# ---- model plans -------------------------------------------------------------------------


PRODUCT = "https://www.uniqlo.com/us/en/products/E1"


def pick(**changes):
    return {
        "name": "Uniqlo selvedge jeans",
        "category": "jeans",
        "store": "uniqlo",
        "price": 49.9,
        "why": "goes with your white oxford",
        "pairs_with": ["top-001"],
        "url": PRODUCT,
    } | changes


def test_a_model_price_may_name_the_markets_currency(stocked):
    req = request(wants="jeans", items=stocked.items())
    plan = shop.check_plan_answer({"picks": [pick(price="49.90 USD")]}, req)
    assert [p.price for p in plan.picks] == [4990]


def test_model_plan_is_cleaned_against_the_closet_and_stores(stocked):
    req = request(wants="jeans", items=stocked.items())
    answer = {"picks": [pick(name="Selvedge\x1b[31m jeans")], "tips": ["Check the sale rack"]}
    plan = shop.check_plan_answer(answer, req)
    got = plan.picks[0]
    assert (got.store, got.category, got.price) == ("Uniqlo", "bottom", 4990)
    assert got.pairs_with == ["TOP-001"] and got.url == PRODUCT
    assert "\x1b" not in got.name and plan.tips == ["Check the sale rack"]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ("nope", "JSON object"),
        ({"picks": []}, "no picks"),
        ({"picks": ["x"]}, "not an object"),
        ({"picks": [pick(name="")]}, "name"),
        ({"picks": [pick(store="Gucci")]}, "Gucci"),
        ({"picks": [pick(category="spaceship")]}, "spaceship"),
        ({"picks": [pick(price=0)]}, "amount"),
        ({"picks": [pick(price=True)]}, "amount"),
        ({"picks": [pick(price=float("nan"))]}, "amount"),
        ({"picks": [pick(pairs_with=["TOP-999"])]}, "TOP-999"),
        ({"picks": [pick(category="shoes", name="boots")]}, "didn't ask"),
        ({"picks": [pick(price=100), pick(price=60)]}, "over the"),
    ],
)
def test_model_plan_problems_are_rejected(stocked, answer, message):
    req = request(wants="jeans", items=stocked.items())
    with pytest.raises(shop.SuggestionError, match=message):
        shop.check_plan_answer(answer, req)


@pytest.mark.parametrize(
    "wants", ["mystery thing", "dress whatsits", "suit", "jeans, espadrilloes"]
)
def test_a_guessed_category_never_rejects_a_model_plan(wants):
    answer = {"picks": [pick(category="shoes", store="Quince", pairs_with=[])]}
    plan = shop.check_plan_answer(answer, request(wants=wants))
    assert [p.category for p in plan.picks] == ["shoes"]


@pytest.mark.parametrize("wants", ["trench", "boots for work", "black and white sneakers"])
def test_a_known_garment_still_rejects_other_categories(wants):
    answer = {"picks": [pick(category="top", pairs_with=[])]}
    with pytest.raises(shop.SuggestionError, match="didn't ask"):
        shop.check_plan_answer(answer, request(wants=wants))


def test_a_link_off_the_store_is_dropped_before_any_fetch(stocked):
    req = request(wants="jeans", items=stocked.items())
    plan = shop.check_plan_answer({"picks": [pick(url="https://evil.example/p/1")]}, req)
    assert plan.picks[0].url == ""


def test_in_person_plan_has_no_links_and_stays_in_named_stores(stocked):
    req = request("in-person", stores=shop.parse_stores("Uniqlo, Bob's Thrift"))
    req.items = stocked.items()
    plan = shop.check_plan_answer({"picks": [pick(store="bob's thrift")]}, req)
    assert plan.picks[0].store == "Bob's Thrift" and plan.picks[0].url == ""
    with pytest.raises(shop.SuggestionError, match="Target"):
        shop.check_plan_answer({"picks": [pick(store="Target")]}, req)


def test_online_plan_searches_the_web_and_checks_each_link(stocked):
    req = request(wants="jeans, boots", items=stocked.items())
    req.profile = "likes dark colors"
    gone = "https://www.quince.com/p/gone"
    blocked = "https://www.quince.com/p/blocked"
    chain = FakeChain(
        {
            "picks": [
                pick(),
                pick(name="Leather boots", category="boots", store="Quince", price=60, url=gone),
                pick(name="Suede boots", category="boots", store="Quince", price=30, url=blocked),
            ]
        },
        name="gemini",
    )
    results = {PRODUCT: "ok", gone: "dead", blocked: "unchecked"}
    plan = shop.plan_shopping(req, chain, check=lambda url, domain, name: results[url])
    assert chain.web == [True] and plan.source == "gemini"
    prompt = chain.prompts[0]
    assert "$150" in prompt and "jeans" in prompt and "uniqlo.com" in prompt
    assert "TOP-001" in prompt and "likes dark colors" in prompt
    assert "never put" in prompt.lower()  # search queries stay free of personal details
    assert "never run commands" in prompt.lower()  # agy returns nothing after a denied command
    assert [p.link for p in plan.picks] == ["ok", "search", "unchecked"]
    assert plan.picks[1].url == "https://www.quince.com/search?q=Leather+boots"
    assert any("Leather boots" in w for w in plan.warnings)


def test_a_malformed_redirect_does_not_lose_the_plan(stocked, monkeypatch):
    req = request(wants="jeans", items=stocked.items())
    monkeypatch.setattr(
        links, "NO_REDIRECT_OPENER", FakeOpener(redirect(PRODUCT, "https://[bad/p"))
    )
    plan = shop.plan_shopping(req, FakeChain({"picks": [pick()]}, name="gemini"))
    assert plan.source == "gemini"
    assert [(p.url, p.link) for p in plan.picks] == [(PRODUCT, "unchecked")]


def test_in_person_plan_does_not_search_the_web_or_claim_stock(stocked):
    req = request("in-person", stores=shop.parse_stores("Uniqlo"))
    req.items = stocked.items()
    chain = FakeChain({"picks": [pick()]})

    def no_check(*args):
        raise AssertionError("in-person plans have no links to check")

    plan = shop.plan_shopping(req, chain, check=no_check)
    assert chain.web == [False] and plan.picks[0].url == ""
    assert "usually carry" in chain.prompts[0] and "live inventory" in chain.prompts[0]
    assert "or each other" in chain.prompts[0]  # three near-identical shirts is a bad plan


def test_a_bad_model_plan_is_sent_back_once_then_the_rules_take_over(stocked):
    req = request(wants="jeans", items=stocked.items())
    chain = FakeChain({"picks": [pick(store="Gucci")]}, {"picks": [pick(store="Gucci")]})
    plan = shop.plan_shopping(req, chain, check=lambda *a: "ok")
    assert "Gucci" in chain.prompts[1] and plan.source == "rules"
    assert len(plan.warnings) == 2


def test_no_llm_answer_falls_back_to_the_rules(stocked):
    req = request(wants="jeans", items=stocked.items())
    plan = shop.plan_shopping(req, FakeChain(llm.LLMError("all failed")))
    assert plan.source == "rules" and plan.picks and "all failed" in plan.warnings[0]


# ---- is this find worth it? --------------------------------------------------------------


def in_store(stocked, wants=""):
    req = request("in-person", 200_00, shop.parse_stores("Uniqlo"), wants, stocked.items())
    req.profile = "mostly casual"
    return req


def test_model_verdict_is_checked_against_the_closet(stocked):
    req = in_store(stocked)
    answer = {
        "verdict": "BUY",
        "reason": "Fills your formal gap\x1b[0m.",
        "pairs_with": ["btm-002"],
        "similar": ["top-001"],
    }
    chain = FakeChain(answer, name="claude")
    got = shop.judge_find("white dress shirt $40", 40_00, 150_00, req, chain)
    assert (got.verdict, got.pairs_with, got.similar) == ("buy", ["BTM-002"], ["TOP-001"])
    assert got.source == "claude" and "\x1b" not in got.reason
    prompt = chain.prompts[0]
    assert "white dress shirt" in prompt and "$40" in prompt and "$150" in prompt
    assert "TOP-001" in prompt and "mostly casual" in prompt and chain.web == [False]


def test_a_find_over_the_remaining_budget_is_always_a_skip(stocked):
    chain = FakeChain({"verdict": "buy", "reason": "Love it."})
    got = shop.judge_find("wool coat $180", 180_00, 50_00, in_store(stocked), chain)
    assert got.verdict == "skip" and "$50" in got.reason and "Love it." in got.reason


@pytest.mark.parametrize(
    "answer",
    [
        "nope",
        {"verdict": "definitely", "reason": "x"},
        {"verdict": "buy", "reason": ""},
        {"verdict": "buy", "reason": "x", "pairs_with": ["TOP-999"]},
    ],
)
def test_a_bad_verdict_is_sent_back_then_the_rules_answer(stocked, answer):
    chain = FakeChain(answer, answer)
    got = shop.judge_find("white dress shirt", 40_00, 150_00, in_store(stocked), chain)
    assert len(chain.prompts) == 2 and got.source == "rules" and len(got.warnings) == 2


@pytest.mark.parametrize("find", ["", "  ", shop.PHOTO_FIND])
@pytest.mark.parametrize("answers", [None, ["nope", "nope"], [llm.LLMError("no model")]])
def test_rules_ask_for_a_description_of_a_photo_only_find(stocked, tmp_path, find, answers):
    chain = FakeChain(*answers) if answers else None
    photo = tmp_path / "find.jpg"
    req = in_store(stocked, "tops")
    got = shop.judge_find(find, 20_00, 150_00, req, chain, images=[photo])
    assert (got.verdict, got.source, got.similar) == ("maybe", "rules", [])
    assert "Describe it" in got.reason

    over = shop.judge_find(find, 200_00, 150_00, req, None, images=[photo])
    assert over.verdict == "skip" and "over the $150" in over.reason


def test_rules_buy_what_fills_a_gap_at_a_fair_price(stocked):
    got = shop.judge_find("white dress shirt", 40_00, 150_00, in_store(stocked), None)
    assert got.verdict == "buy" and got.source == "rules"


def test_rules_count_a_piece_the_user_came_for(stocked):
    got = shop.judge_find("olive chinos", 45_00, 150_00, in_store(stocked, "chinos"), None)
    assert got.verdict == "buy"


def test_rules_skip_a_third_of_the_same_thing(stocked):
    stocked.add({"name": "Grey oxford", "category": "top", "colors": ["grey"]})
    got = shop.judge_find("grey t-shirt", 15_00, 150_00, in_store(stocked), None)
    assert got.verdict == "skip" and set(got.similar) == {"TOP-002", "TOP-005"}


def test_rules_skip_a_price_well_above_typical(stocked):
    got = shop.judge_find("plain red tee", 120_00, 150_00, in_store(stocked), None)
    assert got.verdict == "skip" and "$70" in got.reason


def test_rules_are_unsure_about_a_nice_extra(stocked):
    got = shop.judge_find("red polo", 25_00, 150_00, in_store(stocked), None)
    assert got.verdict == "maybe"  # a plain top doesn't fill the formal-shirt gap


# ---- `outfit shop` -----------------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTFIT_HOME", str(tmp_path))
    closet = Closet(tmp_path / "data" / "closet.db")
    for fields in CLOSET:
        closet.add(fields)
    closet.close()
    return tmp_path


def run(capsys, monkeypatch, argv, answers=()):
    replies = iter(answers)

    def fake_input(prompt=""):
        print(prompt, end="")
        try:
            reply = next(replies)
        except StopIteration:
            raise EOFError from None
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr("builtins.input", fake_input)
    code = cli.main(["shop", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err, list(replies)


def saved(home):
    files = sorted((home / "data" / "shopping").glob("*.md"))
    return [f.read_text(encoding="utf-8") for f in files]


def test_in_person_session_tracks_the_budget(home, capsys, monkeypatch):
    code, out, err, left = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", "100", "--stores", "Uniqlo, Target", "--want", "dress shirt",
         "--no-llm"],
        ["white dress shirt $40", "y", "red polo", "$20", "n", "gold jacket $900", ""],
    )  # fmt: skip
    assert code == 0, err
    assert left == []  # the over-budget jacket never asked "buying it?"
    assert "# Shopping in person: $100 budget" in out and "not live stock" in out
    assert "BUY" in out and "MAYBE" in out and "SKIP" in out
    assert "$60 left" in out and "over the $60 you have left" in out
    report = saved(home)[0]
    assert "Bought:" in report and "white dress shirt" in report and "$40" in report
    assert "red polo" not in report and "Spent $40 of $100, $60 left" in report


def test_in_person_session_keeps_purchases_after_ctrl_c(home, capsys, monkeypatch):
    code, out, err, _ = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", "100", "--stores", "Target", "--no-llm"],
        ["white dress shirt $40", "y", KeyboardInterrupt()],
    )
    assert code == 0, err
    assert "Spent $40 of $100" in saved(home)[0]


def test_a_bad_price_is_asked_again_and_blank_skips_the_find(home, capsys, monkeypatch):
    code, out, err, left = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", "100", "--stores", "Target", "--no-llm"],
        ["red polo", "cheap", "", "white dress shirt", "$30", "n", ""],
    )
    assert code == 0, err
    assert left == [] and "enter an amount" in out and out.count("BUY") == 1


def test_guided_online_without_suggestions_picks_stores(home, capsys, monkeypatch):
    code, out, err, left = run(
        capsys, monkeypatch, ["--no-llm"], ["o", "$150", "jeans, rain jacket", "n"]
    )
    assert code == 0, err
    assert left == [] and "# Shopping online: $150 budget" in out
    assert "https://www.uniqlo.com/us/en/search?q=jeans" in out and "store search" in out


def test_online_suggestions_show_checked_product_links(home, capsys, monkeypatch):
    chain = FakeChain({"picks": [pick(pairs_with=["TOP-001"])]}, name="claude")
    monkeypatch.setattr(cli, "make_chain", lambda cfg, no_llm: chain)
    monkeypatch.setattr(shop, "check_link", lambda url, domain, name: "ok")
    code, out, err, _ = run(
        capsys, monkeypatch, ["online", "--budget", "150", "--want", "jeans", "--suggest"]
    )
    assert code == 0, err
    assert chain.web == [True]
    assert PRODUCT in out and "page checked" in out and "$49.90" in out
    assert "goes with TOP-001" in out and "Planned by claude" in out


def test_online_no_suggest_never_calls_a_model(home, capsys, monkeypatch):
    def no_chain(cfg, no_llm):
        assert no_llm is True
        return None

    monkeypatch.setattr(cli, "make_chain", no_chain)
    code, out, err, _ = run(
        capsys, monkeypatch, ["online", "--budget", "150", "--want", "jeans", "--no-suggest"]
    )
    assert code == 0, err
    assert "store search" in out


def test_no_llm_suggestions_warn_that_direct_links_need_a_model(home, capsys, monkeypatch):
    code, _, err, _ = run(
        capsys, monkeypatch, ["online", "--budget", "150", "--want", "jeans", "--no-llm",
                              "--suggest"]
    )  # fmt: skip
    assert code == 0 and "direct product links need" in err


def test_reports_never_overwrite_each_other(home, capsys, monkeypatch):
    argv = ["online", "--budget", "150", "--want", "jeans", "--no-llm", "--no-suggest"]
    assert run(capsys, monkeypatch, argv)[0] == 0
    assert run(capsys, monkeypatch, argv)[0] == 0
    assert len(saved(home)) == 2


@pytest.mark.parametrize(
    ("argv", "answers", "message"),
    [
        (["online", "--budget", "free"], [], "enter an amount"),
        (["online"], [], "enter an amount"),  # no answer at the budget prompt
        ([], ["x"], "in-person or online"),
        (["in-person", "--budget", "50"], [""], "at least one store"),
        (["online", "--budget", "50", "--stores", "Target"], [], "only for in-person"),
        (["in-person", "--budget", "50", "--stores", "Target", "--suggest"], [], "only for online"),
    ],
)
def test_shop_errors(home, capsys, monkeypatch, argv, answers, message):
    code, _, err, _ = run(capsys, monkeypatch, [*argv, "--no-llm"], answers)
    assert code == 1 and message in err


# ---- with API backends and other countries ------------------------------------------------


def test_web_calls_reach_api_backends_with_the_store_domains():
    sent = []

    def post(url, data=None, **kwargs):
        sent.append(json.loads(data))
        reply = {"stop_reason": "end_turn", "content": [{"type": "text", "text": '{"picks": []}'}]}
        return json.dumps(reply).encode()

    chain = llm.Chain.parse("copilot,anthropic", {"ANTHROPIC_API_KEY": "test-key"}, post=post)
    assert chain.ask_json("find a coat", web=True, domains=("uniqlo.com",)) == {"picks": []}
    assert chain.last_backend == "anthropic" and "copilot" not in chain.calls
    assert sent[0]["tools"][0]["allowed_domains"] == ["uniqlo.com"]


def test_online_plan_limits_web_search_to_the_store_sites(stocked):
    req = request(wants="jeans", items=stocked.items())
    chain = FakeChain({"picks": [pick()]})
    shop.plan_shopping(req, chain, check=lambda *a: "ok")
    assert "uniqlo.com" in chain.domains[0] and "target.com" in chain.domains[0]
    assert all(chain.domains[0])  # stores without a site add nothing


def test_plain_calls_still_reach_an_api_backend():
    reply = b'{"stop_reason": "end_turn", "content": [{"type": "text", "text": "{\\"ok\\": 1}"}]}'
    chain = llm.Chain.parse(
        "anthropic", {"ANTHROPIC_API_KEY": "test-key"}, post=lambda *a, **k: reply
    )
    assert chain.ask_json("hello") == {"ok": 1}


ONLINE = ["online", "--budget", "150", "--want", "jeans", "--no-llm", "--no-suggest"]


@pytest.mark.parametrize(
    ("country", "store", "budget"),
    [("GB", "Marks & Spencer", "£150"), ("UK", "Next", "£150"), ("CA", "Roots", "$150"),
     ("AU", "Cotton On", "$150"), ("DE", "Zara", "€150"), ("IE", "Mango", "€150"),
     ("BG", "Primark", "€150"),
     ("CH", "Manor", "CHF 150"), ("SE", "Lindex", "kr 150"), ("NO", "Cubus", "kr 150"),
     ("DK", "Magasin", "kr 150"), ("JP", "GU", "¥150"), ("IN", "Myntra", "₹150"),
     ("MX", "Liverpool", "$150"), ("NZ", "Kmart", "$150")],
)  # fmt: skip
def test_online_shopping_outside_the_us_uses_local_stores_and_currency(
    home, capsys, monkeypatch, country, store, budget
):
    monkeypatch.setenv("OUTFIT_COUNTRY", country)
    code, out, err, _ = run(capsys, monkeypatch, ONLINE)
    assert code == 0 and err == ""
    assert f"# Shopping online: {budget} budget" in out
    assert "oldnavy" not in out and "target.com" not in out
    market = shop.market_for(country)
    assert store in [s.name for s in market.stores]


def test_a_country_without_a_store_list_says_so(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_COUNTRY", "BR")
    code, out, err, _ = run(capsys, monkeypatch, ONLINE)
    assert code == 0 and "no store list for BR" in err and "$150" in out
    assert "OUTFIT_STORES" in err and "OUTFIT_CURRENCY" in err


def test_online_shopping_in_the_us_has_no_country_warning(home, capsys, monkeypatch):
    code, _, err, _ = run(capsys, monkeypatch, ONLINE)
    assert code == 0 and err == ""


def test_in_person_stores_are_looked_up_in_the_local_market(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_COUNTRY", "GB")
    code, out, err, _ = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", "100", "--stores", "M&S, Primark", "--no-llm"],
        ["white dress shirt £30", "y", ""],
    )
    assert code == 0, err
    assert "Marks & Spencer" in out and "£70 left" in out
    assert "Spent £30 of £100" in saved(home)[0]


def test_in_person_shopping_in_the_euro_area_takes_decimal_commas(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_COUNTRY", "DE")
    code, out, err, _ = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", "149,50", "--stores", "Zara", "--no-llm"],
        ["merino crewneck €49,90", "y", "wool scarf", "zwanzig", "19,90", "n", ""],
    )
    assert code == 0, err
    assert "like 200 or 49,90, got 'zwanzig'" in out
    assert "€99.60 left of €149.50" in out
    assert "merino crewneck" in saved(home)[0]


def test_local_prices_scale_the_typical_prices():
    gb = shop.market_for("GB")
    uniqlo = shop.find_store("uniqlo", gb)
    assert uniqlo.domain == "uniqlo.com"
    assert shop.typical_price(uniqlo, "bottom", gb.rate) == 40_00  # $50 is about £40
    assert shop.typical_price(uniqlo, "bottom") == 50_00


def test_money_in_other_currencies():
    assert shop.money(4990, shop.market_for("GB").currency) == "£49.90"
    assert shop.money(120000, shop.market_for("FR").currency) == "€1,200"
    assert shop.parse_money("£49.90") == 4990 and shop.parse_money("€ 20") == 2000
    assert shop.parse_money("C$15") == 1500 and shop.parse_money("A$15") == 1500
    assert shop.price_in_text("wool scarf £24.50") == 2450
    assert shop.price_in_text("rain jacket 80 euros") == 8000
    assert shop.price_in_text("boots 90 quid") == 9000


def test_a_store_without_its_own_search_page_gets_a_site_search():
    store = shop.Store("Somewhere", "somewhere.example")
    assert store.search_url("rain jacket") == (
        "https://duckduckgo.com/?q=site%3Asomewhere.example+rain+jacket"
    )


def test_prompts_name_the_currency_and_country(stocked):
    req = request(wants="jeans", items=stocked.items())
    req.market = shop.market_for("GB")
    req.stores = list(req.market.stores)
    assert "£150" in shop.plan_prompt(req) and "pounds" in shop.plan_prompt(req)
    assert "United Kingdom" in shop.plan_prompt(req)
    assert "pounds" in shop.judge_prompt("tee", 10_00, 150_00, req)


# ---- more markets ------------------------------------------------------------------------


def currency(country):
    return shop.market_for(country).currency


@pytest.mark.parametrize(
    ("country", "text", "cents"),
    [("CH", "1'299.90", 129990), ("CH", "CHF 1’299.90", 129990), ("CH", "39,90 CHF", 3990),
     ("CH", "Fr. 49.–", 4900), ("CH", "1,200", 120000), ("CH", "12'345'678", 1234567800),
     ("SE", "1 299,90 kr", 129990), ("SE", "1\u00a0299:-", 129900), ("SE", "299 SEK", 29900),
     ("NO", "kr 1\u202f299,50", 129950), ("NO", "299,-", 29900), ("NO", "12 999", 1299900),
     ("DK", "1.299,95 kr.", 129995), ("DK", "299,00 DKK", 29900), ("DK", "299.95", 29995),
     ("JP", "¥4,990", 499000), ("JP", "4,990円", 499000), ("JP", "￥12800", 1280000),
     ("JP", "4990.00", 499000), ("IN", "₹1,29,990", 12999000), ("IN", "Rs. 1,299/-", 129900),
     ("IN", "₹12,34,567.50", 123456750), ("IN", "1,299.00", 129900),
     ("MX", "$ 1,299.50", 129950), ("MX", "MXN $899", 89900), ("MX", "899 pesos", 89900),
     ("NZ", "$85.90", 8590), ("NZ", "NZ$1,200", 120000)],
)  # fmt: skip
def test_each_new_market_reads_its_own_price_style(country, text, cents):
    assert shop.parse_money(text, currency(country)) == cents


@pytest.mark.parametrize(
    ("country", "text"),
    [("CH", "1'29.90"), ("SE", "1 29,90"), ("DK", "1.29,90"), ("JP", "49.90"), ("JP", "4990.50"),
     ("IN", "1,29,99"), ("IN", "49,90"), ("MX", "1.299,00"), ("NZ", "49,90"), ("SE", "0 kr")],
)  # fmt: skip
def test_each_new_market_rejects_a_broken_price(country, text):
    with pytest.raises(shop.ShopError):
        shop.parse_money(text, currency(country))


@pytest.mark.parametrize("text", ["1'299.90", "1 299", "1,29,990", "299,-", "299 kr"])
def test_the_new_price_styles_stay_out_of_the_other_markets(text):
    with pytest.raises(shop.ShopError):
        shop.parse_money(text)


@pytest.mark.parametrize(
    ("country", "text", "cents", "name"),
    [("CH", "wool coat CHF 1'299.90", 129990, "wool coat"),
     ("CH", "wool coat 39,90 CHF", 3990, "wool coat"),
     ("CH", "wool coat Fr. 49.–", 4900, "wool coat"),
     ("SE", "wool coat 1 299,90 kr", 129990, "wool coat"),
     ("SE", "wool coat 299:-", 29900, "wool coat"),
     ("NO", "wool coat kr 12 999", 1299900, "wool coat"),
     ("NO", "wool coat 299,- kr", 29900, "wool coat"),
     ("DK", "wool coat 1.299,95 kr. on sale", 129995, "wool coat on sale"),
     ("JP", "wool coat ¥4,990", 499000, "wool coat"),
     ("JP", "ジーンズ4,990円", 499000, "ジーンズ"),
     ("IN", "wool coat ₹1,29,990", 12999000, "wool coat"),
     ("IN", "trousers Rs.1,299/-", 129900, "trousers"),
     ("MX", "wool coat $1,299 MXN", 129900, "wool coat"),
     ("MX", "wool coat 899 pesos", 89900, "wool coat"),
     ("NZ", "wool coat $85.90", 8590, "wool coat"),
     ("SE", "Levi's 501 jeans", None, "Levi's 501 jeans")],
)  # fmt: skip
def test_each_new_market_finds_a_price_in_text(country, text, cents, name):
    assert shop.price_in_text(text, currency(country)) == cents
    assert shop.without_price(text, currency(country)) == name


@pytest.mark.parametrize(
    ("country", "text"),
    [("SE", "Levi's 501 299 kr"), ("SE", "jacket 12 999 kr"), ("NO", "jeans size 38 kr 299"),
     ("CH", "jeans size 32 CHF 89.90"), ("MX", "jeans size 32 MXN $899"), ("JP", "tee ¥49.90")],
)  # fmt: skip
def test_a_size_or_model_next_to_the_price_is_asked_about_not_guessed(country, text):
    assert shop.price_in_text(text, currency(country)) is None
    assert shop.without_price(text, currency(country)) == text


@pytest.mark.parametrize(
    ("country", "example"), [("CH", "49.90"), ("SE", "49,90"), ("JP", "4990"), ("IN", "49.90")]
)
def test_new_market_errors_show_an_amount_that_market_accepts(country, example):
    with pytest.raises(shop.ShopError, match=rf"or {re.escape(example)}, got"):
        shop.parse_money("abc", currency(country))
    assert shop.parse_money(example, currency(country)) > 0


@pytest.mark.parametrize("country", sorted(shop.MARKETS))
def test_every_market_reads_back_the_amounts_it_prints(country):
    cur = currency("DE" if country == "EU" else country)
    for cents in (4900, 129900, 12345600) + (() if cur.whole else (4990, 129990)):
        assert shop.parse_money(shop.money(cents, cur), cur) == cents


def test_a_yen_model_answer_is_whole_yen():
    japan = shop.market_for("JP")
    req = request(budget=10_000_00)
    req.market, req.stores = japan, list(japan.stores)
    pick = {"name": "Jeans", "category": "bottom", "store": "GU", "pairs_with": []}
    for price in (2990, 2990.0, "¥2,990"):
        plan = shop.check_plan_answer({"picks": [{**pick, "price": price}]}, req)
        assert plan.picks[0].price == 299000
    with pytest.raises(shop.ShopError):
        shop.check_plan_answer({"picks": [{**pick, "price": 29.9}]}, req)


@pytest.mark.parametrize("country", ["US", *sorted(shop.MARKETS)])
def test_every_market_has_a_usable_store_list(country):
    market = shop.US_MARKET if country == "US" else shop.MARKETS[country]
    names = [s.name for s in market.stores]
    assert len(names) >= 5 and len(set(names)) == len(names)
    assert {s.tier for s in market.stores} == {1, 2, 3}
    for store in market.stores:
        url = store.search_url("rain jacket")
        assert "rain+jacket" in url and "{" not in url
        if store.search:
            assert links.on_domain(url, store.domain)
        else:
            assert url.startswith("https://duckduckgo.com/?q=site%3A")
    for category in shop.TYPICAL:
        assert any(category in s.carries for s in market.stores)


@pytest.mark.parametrize(
    ("country", "store", "url"),
    [("CH", "Zalando", "https://www.zalando.ch/katalog/?q=rain+jacket"),
     ("SE", "H&M", "https://www2.hm.com/sv_se/search-results.html?q=rain+jacket"),
     ("DK", "Magasin", "https://www.magasin.dk/soeg/?q=rain+jacket"),
     ("JP", "Uniqlo", "https://www.uniqlo.com/jp/ja/search?q=rain+jacket"),
     ("IN", "Myntra", "https://www.myntra.com/rain+jacket?rawQuery=rain+jacket"),
     ("GB", "Uniqlo", "https://www.uniqlo.com/uk/en/search?q=rain+jacket"),
     ("NO", "Cubus", "https://duckduckgo.com/?q=site%3Acubus.com+rain+jacket")],
)  # fmt: skip
def test_store_searches_open_the_local_site_or_fall_back(country, store, url):
    market = shop.market_for(country)
    assert shop.find_store(store, market).search_url("rain jacket") == url


def test_in_person_shopping_in_sweden_takes_nordic_prices(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_COUNTRY", "SE")
    code, out, err, _ = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", "1 500", "--stores", "Lindex", "--no-llm"],
        ["merino crewneck 499:-", "y", "wool scarf", "99,90 kr", "n", ""],
    )
    assert code == 0, err
    assert "kr 1,001 left of kr 1,500" in out
    assert "merino crewneck" in saved(home)[0]


@pytest.mark.parametrize(
    ("country", "budget", "find", "price", "left"),
    [("DE", "149,50 €", "jeans size 38 €49,90", "49,90 €", "€99.60 left of €149.50"),
     ("GB", "150", "jeans size 32 £40", "£40", "£110 left of £150")],
)  # fmt: skip
def test_in_person_shopping_asks_for_the_price_beside_a_size(
    home, capsys, monkeypatch, country, budget, find, price, left
):
    monkeypatch.setenv("OUTFIT_COUNTRY", country)
    code, out, err, _ = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", budget, "--stores", "Uniqlo", "--no-llm"],
        [find, price, "y", ""],
    )
    assert code == 0, err
    assert left in out
    assert find in saved(home)[0]


# ---- OUTFIT_STORES and OUTFIT_CURRENCY ---------------------------------------------------


POLISH_STORES = "Reserved=www.reserved.com budget, Uniqlo"


def zloty():
    return shop.custom_market("PL", currency="PLN 3.8").currency


def test_env_stores_and_currency_cover_a_country_without_a_store_list(home, capsys, monkeypatch):
    (home / ".env").write_text(
        f"OUTFIT_COUNTRY=PL\nOUTFIT_STORES={POLISH_STORES}\nOUTFIT_CURRENCY=PLN 3.8\n",
        encoding="utf-8",
    )
    argv = ["online", "--budget", "149,50", "--want", "jeans", "--no-llm", "--no-suggest"]
    code, out, err, _ = run(capsys, monkeypatch, argv)
    assert code == 0 and err == ""
    assert "# Shopping online: PLN 149.50 budget" in out
    assert "PLN 95" in out  # $25 budget jeans at 3.8
    assert "https://duckduckgo.com/?q=site%3Areserved.com+jeans" in out


def test_env_stores_and_currency_work_in_person(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_COUNTRY", "PL")
    monkeypatch.setenv("OUTFIT_STORES", POLISH_STORES)
    monkeypatch.setenv("OUTFIT_CURRENCY", "PLN 3.8")
    code, out, err, _ = run(
        capsys,
        monkeypatch,
        ["in-person", "--budget", "1 500", "--stores", "reserved", "--no-llm"],
        ["merino crewneck 199,90 PLN", "y", "jeans size 38 PLN 149", "149", "n", ""],
    )
    assert code == 0, err
    assert "Reserved" in out and "PLN 1,300.10 left of PLN 1,500" in out
    assert "merino crewneck" in saved(home)[0]


@pytest.mark.parametrize(
    ("setting", "value", "message"),
    [("OUTFIT_STORES", "Uniqlo", "no currency known for PL yet; using US dollars"),
     ("OUTFIT_CURRENCY", "PLN 3.8", "no store list for PL yet; using US stores")],
)  # fmt: skip
def test_setting_one_of_the_two_warns_about_the_other(
    home, capsys, monkeypatch, setting, value, message
):
    monkeypatch.setenv("OUTFIT_COUNTRY", "PL")
    monkeypatch.setenv(setting, value)
    code, _, err, _ = run(capsys, monkeypatch, ONLINE)
    other = {"OUTFIT_STORES": "OUTFIT_CURRENCY", "OUTFIT_CURRENCY": "OUTFIT_STORES"}[setting]
    assert code == 0 and message in err and f"Set {other} in .env" in err


def test_a_wrong_setting_stops_the_shop_with_its_name(home, capsys, monkeypatch):
    monkeypatch.setenv("OUTFIT_CURRENCY", "zloty")
    code, out, err, _ = run(capsys, monkeypatch, ONLINE)
    assert code == 1 and "OUTFIT_CURRENCY" in err and "PLN 3.8" in err and "Shopping" not in out


def test_built_in_markets_are_untouched_without_the_settings():
    for country in ("US", "DE", *shop.MARKETS):
        assert shop.custom_market(country) is shop.market_for(country)
    assert shop.custom_market("PL", " ", "") is None


def test_one_setting_keeps_the_countrys_other_half():
    britain = shop.market_for("GB")
    stores = shop.custom_market("GB", stores="Seasalt=seasaltcornwall.com Premium; M&S")
    assert (stores.currency, stores.rate) == (britain.currency, britain.rate)
    assert [(s.name, s.tier) for s in stores.stores] == [("Seasalt", 3), ("Marks & Spencer", 2)]
    assert stores.stores[1] in britain.stores  # with its checked search page
    euros = shop.custom_market("GB", currency="eur")
    assert euros.stores == britain.stores
    assert euros.currency == EURO and euros.rate == shop.market_for("DE").rate
    assert shop.custom_market("GB", currency="EUR 1.1").rate == 1.1


def test_a_known_store_from_another_country_drops_that_countrys_search_page():
    (uniqlo,) = shop.custom_market("PL", "Uniqlo").stores
    assert uniqlo.search_url("jeans") == "https://duckduckgo.com/?q=site%3Auniqlo.com+jeans"
    assert uniqlo.quality == 4 and "shoes" not in uniqlo.carries
    with pytest.raises(shop.ShopError, match="website for Zalando"):  # zalando.ch is Swiss
        shop.custom_market("PL", "Zalando")


@pytest.mark.parametrize("site", ["https://www.reserved.com/", "WWW.Reserved.com", "reserved.com"])
def test_a_store_website_may_be_pasted_as_a_link(site):
    (store,) = shop.custom_market("PL", f"Reserved={site}").stores
    assert (store.name, store.domain, store.tier) == ("Reserved", "reserved.com", 2)


@pytest.mark.parametrize(
    ("stores", "currency", "message"),
    [("Reserved", "", "website for Reserved"), ("Reserved=not a site", "", "look like"),
     ("Reserved=reserved.com/pl", "", "look like"), ("=reserved.com", "", "look like"),
     ("Reserved=reserved.com cheap", "", "look like"), ("!!=reserved.com", "", "look like"),
     (",", "", "OUTFIT_STORES"), ("", "PLN", "like PLN 3.8"), ("", "PLN 0", "like PLN 3.8"),
     ("", "EUR 0", "like PLN 3.8"), ("", "KRW 1,400", "like PLN 3.8"),
     ("", "PLN 3.8 zl", "like PLN 3.8"), ("", "PLN " + "9" * 400, "like PLN 3.8")],
)  # fmt: skip
def test_env_market_settings_say_what_is_wrong(stores, currency, message):
    with pytest.raises(shop.ShopError, match=message):
        shop.custom_market("PL", stores, currency)


@pytest.mark.parametrize(
    ("text", "cents"),
    [("49,90", 4990), ("49.90", 4990), ("1 299,90 PLN", 129990), ("PLN 1.299,90", 129990),
     ("pln 1,299.90", 129990), ("1 500", 150000)],
)  # fmt: skip
def test_a_custom_currency_reads_either_decimal_mark(text, cents):
    assert shop.parse_money(text, zloty()) == cents


@pytest.mark.parametrize(
    ("text", "cents", "name"),
    [("wool coat 1 299,90 PLN", 129990, "wool coat"), ("wool coat PLN 299", 29900, "wool coat"),
     ("jeans PLN 80 PLN 49,90", None, None), ("jeans size 38 PLN 49,90", None, None),
     ("Levi's 501 299 PLN", None, None), ("Levi's 501 jeans", None, None)],
)  # fmt: skip
def test_a_custom_currency_finds_a_price_in_text_or_asks(text, cents, name):
    assert shop.price_in_text(text, zloty()) == cents
    assert shop.without_price(text, zloty()) == (name or text)


def test_a_custom_currency_reads_back_the_amounts_it_prints():
    for cents in (4900, 4990, 129990, 12345600):
        assert shop.parse_money(shop.money(cents, zloty()), zloty()) == cents


def test_a_currency_code_that_is_an_english_word_counts_only_in_capitals():
    lira = shop.custom_market("TR", currency="TRY 42").currency
    assert shop.price_in_text("coat 1.299,90 TRY", lira) == 129990
    assert shop.price_in_text("try 501 jeans", lira) is None


def test_a_dinar_price_with_three_decimals_is_asked_about():
    dinar = shop.custom_market("KW", currency="KWD 0.31").currency
    assert shop.price_in_text("scarf KWD 4.500", dinar) is None  # not 4,500 dinars
    with pytest.raises(shop.ShopError):
        shop.parse_money("4.500", dinar)
    assert shop.parse_money("KWD 4.50", dinar) == 450


def test_stores_named_in_another_alphabet_stay_apart():
    market = shop.custom_market("RS", "Мода=moda.example, Обућа=obuca.example premium", "EUR")
    req = request(budget=200_00)
    req.market, req.stores = market, list(market.stores)
    answer = {"picks": [{"name": "Jeans", "category": "bottom", "store": "Мода", "price": 40}]}
    assert shop.check_plan_answer(answer, req).picks[0].store == "Мода"
    assert "RS" in shop.plan_prompt(req)
    assert shop.find_store("ahlens", shop.market_for("SE")).name == "Åhléns"


# ---- --style -----------------------------------------------------------------------------


def test_style_reaches_the_plan_and_verdict_prompts(stocked):
    req = request(wants="jeans", items=stocked.items())
    req.style = "dark academia"
    plan_prompt = shop.plan_prompt(req)
    assert "Intended style: dark academia" in plan_prompt and "Aim for the intended style" in (
        plan_prompt
    )
    assert "Intended style: dark academia" in shop.judge_prompt("tweed blazer", 90_00, 150_00, req)
    assert "Intended style" not in shop.plan_prompt(request(wants="jeans"))


def test_offline_rules_mention_the_style(stocked):
    req = request("in-person", 200_00, shop.parse_stores("Uniqlo"), "jeans", stocked.items())
    req.style = "preppy"
    assert any("preppy" in t for t in shop.rules_plan(req).tips)
    got = shop.rules_verdict("navy oxford shirt", 40_00, req)
    assert "preppy" in got.reason


@pytest.mark.parametrize(
    ("color", "find", "matches"),
    [("light blue", "light blue shirt", True), ("light blue", "light-blue shirt", True),
     ("light-blue", "light blue shirt", True), ("light blue", "blue shirt", False),
     ("light blue", "light shirt", False), ("blue", "light blue shirt", True),
     ("blue", "navy shirt", False), ("青", "blue shirt", False)],
)  # fmt: skip
def test_offline_verdict_finds_similar_clothes_by_every_word_of_a_color(
    closet, color, find, matches
):
    for name in ("Shirt one", "Shirt two"):
        closet.add({"name": name, "category": "top", "colors": [color]})
    got = shop.rules_verdict(find, 30_00, request(items=closet.items()))
    assert got.similar == (["TOP-001", "TOP-002"] if matches else [])
    assert (got.verdict == "skip") == matches


def test_shop_style_option_reaches_the_model(home, capsys, monkeypatch):
    chain = FakeChain({"picks": [pick()]}, name="claude")
    monkeypatch.setattr(cli, "make_chain", lambda cfg, no_llm: chain)
    monkeypatch.setattr(shop, "check_link", lambda url, domain, name: "ok")
    code, _, err, _ = run(
        capsys,
        monkeypatch,
        ["online", "--budget", "150", "--want", "jeans", "--suggest", "--style", "all  black"],
    )
    assert code == 0, err
    assert "Intended style: all black" in chain.prompts[0]


def test_shop_style_is_limited_in_length(home, capsys, monkeypatch):
    code, _, err, _ = run(capsys, monkeypatch, [*ONLINE, "--style", "x" * 201])
    assert code == 1 and "--style" in err
