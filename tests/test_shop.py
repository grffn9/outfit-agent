"""Going-shopping mode: budgets, store choice, model answers, product links and the CLI."""

import io
import urllib.error
from pathlib import Path

import pytest

from outfit_agent import links, llm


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
