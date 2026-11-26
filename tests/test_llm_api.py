"""API-key backends, driven through a fake HTTP post: no network and no paid calls."""

from __future__ import annotations

import base64
import io
import json
import os
import ssl
import urllib.error

import pytest
import truststore

from outfit_agent import cli, config, http, llm, weather
from outfit_agent.db import Closet
from outfit_agent.http import FetchError
from outfit_agent.intake import propose
from outfit_agent.llm import ApiBackend, Backend, Chain, LLMError
from tests.conftest import hourly

KEYS = {
    "ANTHROPIC_API_KEY": "sk-ant-secret",
    "OPENAI_API_KEY": "sk-openai-secret",
    "GEMINI_API_KEY": "gm-secret",
}
ANSWER = '{"ok": 1}'
ANTHROPIC_OK = {
    "stop_reason": "end_turn",
    "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": ANSWER}],
}
OPENAI_OK = {
    "status": "completed",
    "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [{"type": "output_text", "text": ANSWER}]},
    ],
}
GOOGLE_OK = {
    "candidates": [
        {
            "finishReason": "STOP",
            "content": {"parts": [{"text": "planning", "thought": True}, {"text": ANSWER}]},
        }
    ]
}
OK = {"anthropic": ANTHROPIC_OK, "openai": OPENAI_OK, "google": GOOGLE_OK}


class FakePost:
    """Stands in for http.request: scripted replies, and a record of each call."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[dict] = []

    def __call__(self, url, data=None, headers=None, method=None, retries=3, timeout=20):
        self.calls.append(
            {
                "url": url,
                "body": json.loads(data),
                "headers": headers,
                "method": method,
                "retries": retries,
                "timeout": timeout,
            }
        )
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, bytes) else json.dumps(answer).encode()


def backend(name: str, post, model: str | None = None) -> ApiBackend:
    return Chain.parse(f"{name}:{model}" if model else name, KEYS, post).backends[0]


def sent_image(name: str, body: dict) -> tuple[str, str]:
    if name == "anthropic":
        source = body["messages"][0]["content"][0]["source"]
        assert source["type"] == "base64"
        return source["media_type"], source["data"]
    if name == "openai":
        url = body["input"][0]["content"][1]["image_url"]
        prefix, data = url.split(",", 1)
        return prefix.removeprefix("data:").removesuffix(";base64"), data
    blob = body["contents"][0]["parts"][0]["inlineData"]
    return blob["mimeType"], blob["data"]


def sent_text(name: str, body: dict) -> str:
    if name == "anthropic":
        return body["messages"][0]["content"][-1]["text"]
    if name == "openai":
        return body["input"][0]["content"][0]["text"]
    return body["contents"][0]["parts"][-1]["text"]


# ---- parsing the chain ---------------------------------------------------------------------


def test_chain_mixes_api_and_cli_backends_in_any_order():
    chain = Chain.parse("openai:gpt-x,copilot,anthropic,gemini:g-1,google:gemini-y,claude", KEYS)
    assert [(b.name, b.model) for b in chain.backends] == [
        ("openai", "gpt-x"),
        ("copilot", None),
        ("anthropic", None),
        ("gemini", "g-1"),
        ("google", "gemini-y"),
        ("claude", None),
    ]
    kinds = [type(b) for b in chain.backends]
    assert kinds == [ApiBackend, Backend, ApiBackend, Backend, ApiBackend, Backend]


def test_default_chain_is_still_the_three_clis():
    assert llm.DEFAULT_CHAIN == "copilot,gemini,claude"
    assert config.load_config(env={}).llm == "copilot,gemini,claude"


def test_unknown_backend_names_the_api_choices():
    with pytest.raises(LLMError, match="anthropic, openai, google"):
        Chain.parse("mistral")


def test_model_ids_with_colons_survive_parsing():
    assert Chain.parse("openai:ft:gpt-x:acme", KEYS).backends[0].model == "ft:gpt-x:acme"


# ---- requests ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "url", "auth"),
    [
        ("anthropic", "https://api.anthropic.com/v1/messages", ("x-api-key", "sk-ant-secret")),
        (
            "openai",
            "https://api.openai.com/v1/responses",
            ("Authorization", "Bearer sk-openai-secret"),
        ),
        (
            "google",
            "https://generativelanguage.googleapis.com/v1beta/models/m-1:generateContent",
            ("x-goog-api-key", "gm-secret"),
        ),
    ],
)
def test_each_provider_gets_text_and_a_base64_image(name, url, auth, tmp_path):
    photo = tmp_path / "Tag Photo.JPG"
    photo.write_bytes(b"\xff\xd8jpeg-bytes")
    post = FakePost(OK[name])
    assert json.loads(backend(name, post, "m-1").run("read this tag", [photo])) == {"ok": 1}
    call = post.calls[0]
    assert call["url"] == url and call["method"] == "POST"
    assert call["headers"][auth[0]] == auth[1]
    assert call["headers"]["Content-Type"] == "application/json"
    assert sent_text(name, call["body"]) == "read this tag"
    mime, data = sent_image(name, call["body"])
    assert mime == "image/jpeg" and base64.b64decode(data) == b"\xff\xd8jpeg-bytes"
    assert auth[1] not in json.dumps(call["body"])  # the key travels in a header only


@pytest.mark.parametrize(
    ("name", "model"),
    [
        ("anthropic", "claude-opus-5-5"),
        ("openai", "gpt-6.2-sol"),
        ("google", "gemini-3.8-flash"),
    ],
)
def test_default_model_for_each_provider(name, model):
    post = FakePost(OK[name])
    backend(name, post).run("hi")
    call = post.calls[0]
    assert model in call["url"] if name == "google" else call["body"]["model"] == model


@pytest.mark.parametrize("name", ["anthropic", "openai", "google"])
def test_a_paid_call_is_tried_once_with_a_long_timeout(name):
    post = FakePost(OK[name])
    backend(name, post).run("hi")
    assert post.calls[0]["retries"] == 1 and post.calls[0]["timeout"] == 300


def test_google_model_cannot_change_the_url_path():
    post = FakePost(GOOGLE_OK)
    backend("google", post, "../evil?x=1").run("hi")
    assert "/models/..%2Fevil%3Fx%3D1:generateContent" in post.calls[0]["url"]


def test_anthropic_refusal_fallback_only_on_models_that_support_it():
    post = FakePost(ANTHROPIC_OK, ANTHROPIC_OK)
    backend("anthropic", post, "claude-opus-5-5").run("hi")
    backend("anthropic", post, "claude-haiku-5-5").run("hi")
    with_fallback, without = post.calls
    assert with_fallback["body"]["fallbacks"] == "default"
    assert with_fallback["headers"]["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert "fallbacks" not in without["body"] and "anthropic-beta" not in without["headers"]


def test_google_declines_gif_before_any_call(tmp_path):
    gif = tmp_path / "a.gif"
    gif.write_bytes(b"GIF89a")
    post = FakePost()
    with pytest.raises(LLMError, match="GIF"):
        backend("google", post).run("hi", [gif])
    assert post.calls == []


@pytest.mark.parametrize(
    ("name", "limit_name"),
    [("anthropic", "MAX_ANTHROPIC_IMAGE"), ("google", "MAX_GOOGLE_REQUEST")],
)
def test_oversized_photos_are_declined_before_any_call(name, limit_name, tmp_path, monkeypatch):
    monkeypatch.setattr(llm, limit_name, 8)
    photo = tmp_path / "big.jpg"
    photo.write_bytes(b"x" * 64)
    post = FakePost()
    with pytest.raises(LLMError, match="too large"):
        backend(name, post).run("hi", [photo])
    assert post.calls == []


# ---- falling through -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "reply"),
    [
        ("anthropic", {"stop_reason": "refusal", "content": []}),
        ("anthropic", {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "{"}]}),
        ("anthropic", {"stop_reason": "end_turn", "content": []}),
        ("openai", {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}),
        ("openai", {"status": "failed", "output": []}),
        (
            "openai",
            {
                "status": "completed",
                "output": [
                    {"type": "message", "content": [{"type": "refusal", "refusal": "no"}]},
                ],
            },
        ),
        ("google", {"promptFeedback": {"blockReason": "SAFETY"}}),
        ("google", {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": []}}]}),
        ("google", {"candidates": []}),
        ("anthropic", ["not", "an", "object"]),
        ("openai", {"output": "nonsense", "status": "completed"}),
        ("google", {"candidates": [{"finishReason": "STOP", "content": {"parts": 3}}]}),
        ("anthropic", b"<html>bad gateway</html>"),
    ],
)
def test_unusable_replies_fall_through_to_the_next_backend(name, reply):
    post = FakePost(reply, OK["openai"])
    chain = Chain.parse(f"{name},openai:next", KEYS, post)
    assert chain.ask_json("hi") == {"ok": 1}
    assert chain.last_backend == "openai" and len(post.calls) == 2


def test_missing_key_falls_through_without_a_call():
    post = FakePost(OPENAI_OK)
    chain = Chain.parse("anthropic,openai", {"OPENAI_API_KEY": "sk-openai-secret"}, post)
    assert chain.ask_json("hi") == {"ok": 1}
    assert len(post.calls) == 1 and "openai.com" in post.calls[0]["url"]


def test_failed_call_falls_through_and_all_failing_names_the_missing_key():
    post = FakePost(FetchError("HTTP 500 from api.openai.com"))
    chain = Chain.parse("openai,anthropic", {"OPENAI_API_KEY": "sk-openai-secret"}, post)
    with pytest.raises(LLMError) as e:
        chain.ask_json("hi")
    assert "HTTP 500" in str(e.value) and "ANTHROPIC_API_KEY is not set" in str(e.value)


def test_network_level_oserror_falls_through():
    post = FakePost(OSError("connection reset"), OPENAI_OK)
    chain = Chain.parse("anthropic,openai", KEYS, post)
    assert chain.ask_json("hi") == {"ok": 1}


def test_unreadable_photo_is_an_llm_error_before_any_call(tmp_path):
    post = FakePost()
    with pytest.raises(LLMError, match="gone.jpg"):
        Chain.parse("anthropic", KEYS, post).ask_json("hi", [tmp_path / "gone.jpg"])
    assert post.calls == []


# ---- secrets -------------------------------------------------------------------------------


def test_key_echoed_by_a_provider_never_reaches_the_error(monkeypatch):
    """A 401 body can quote the key; the real HTTP helper must not pass it on."""

    def refuse(req, timeout, context):
        body = io.BytesIO(b'{"error": "Incorrect API key provided: sk-ant-secret"}')
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, body)

    monkeypatch.setattr(http.urllib.request, "urlopen", refuse)
    chain = Chain.parse("anthropic", KEYS)
    with pytest.raises(LLMError) as e:
        chain.ask_json("hi")
    text = str(e.value)
    assert "HTTP 401" in text and "sk-ant-secret" not in text
    assert e.value.__cause__ is None or "sk-ant-secret" not in str(e.value.__cause__)


def test_key_is_not_in_a_backend_repr():
    assert "sk-ant-secret" not in repr(Chain.parse("anthropic", KEYS))


def test_http_request_honours_a_custom_timeout(monkeypatch):
    seen = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout, context):
        seen.append(timeout)
        return Reply(b"ok")

    monkeypatch.setattr(http.urllib.request, "urlopen", fake_urlopen)
    assert http.request("https://x.example/", timeout=123) == b"ok"
    assert http.request("https://x.example/") == b"ok"
    assert seen == [123, http.TIMEOUT]


def test_https_uses_the_os_trust_store_without_patching_ssl(monkeypatch):
    """A global truststore patch would break `outfit serve`'s HTTPS: its context is client-only."""
    contexts = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout, context):
        contexts.append(context)
        return Reply(b"ok")

    monkeypatch.setattr(http.urllib.request, "urlopen", fake_urlopen)
    http.request("https://x.example/")
    assert isinstance(contexts[0], truststore.SSLContext)
    assert ssl.SSLContext.__module__ == "ssl"


# ---- config --------------------------------------------------------------------------------


def test_keys_in_dotenv_stay_out_of_the_cli_environment(tmp_path):
    """`claude` would bill ANTHROPIC_API_KEY instead of the user's login if it inherited it."""
    (tmp_path / ".env").write_text(
        "ANTHROPIC_API_KEY=sk-ant-secret\nOPENAI_API_KEY='sk-openai-secret'\nGEMINI_API_KEY=\n"
        "OUTFIT_ZIP=10001\n",
        encoding="utf-8",
    )
    cfg = config.load_config(tmp_path)
    assert cfg.api_keys == {
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "OPENAI_API_KEY": "sk-openai-secret",
    }
    assert os.environ["OUTFIT_ZIP"] == "10001"
    assert not {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"} & set(os.environ)
    assert "sk-ant-secret" not in repr(cfg)


def test_a_key_already_in_the_environment_wins_over_dotenv(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("OPENAI_API_KEY=from-file\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "from-shell")
    assert config.load_config(tmp_path).api_keys == {"OPENAI_API_KEY": "from-shell"}
    assert os.environ["OPENAI_API_KEY"] == "from-shell"


# ---- through the CLI -----------------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "OUTFIT_ZIP=05401\nOUTFIT_LLM=anthropic,openai:gpt-x,google,copilot\n"
        "ANTHROPIC_API_KEY=sk-ant-secret\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        weather, "geocode", lambda q, c="US": weather.Place("Burlington, VT", 44, -73)
    )
    monkeypatch.setattr(weather, "fetch_day", lambda place, day: hourly(day, 70))
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    Closet(tmp_path / "data" / "closet.db").close()
    return tmp_path


def test_check_reports_keys_without_calling_anything(home, monkeypatch, capsys):
    def no_calls(*a, **k):
        raise AssertionError("outfit check must not make a paid call")

    monkeypatch.setattr(llm, "request", no_calls)
    assert cli.main(["--home", str(home), "check"]) == 0
    out = capsys.readouterr().out
    assert "LLM anthropic: key set" in out
    assert "LLM openai: key missing" in out
    assert "LLM google: key missing" in out
    assert "LLM copilot: NOT FOUND" in out
    assert "sk-ant-secret" not in out


def test_phone_page_chain_gets_the_api_keys(home, monkeypatch):
    built = {}

    class FakeApp:
        def __init__(self, token, open_closet, make_chain, photos, secure=False):
            built["chain"] = make_chain()

        def close(self):
            pass

    monkeypatch.setattr(cli.serve, "App", FakeApp)
    monkeypatch.setattr(cli.serve, "run", lambda *a: None)
    assert cli.main(["--home", str(home), "serve", "--host", "127.0.0.1"]) == 0
    assert built["chain"].backends[0].key == "sk-ant-secret"


def test_add_from_a_photo_through_an_api_backend(home, monkeypatch, capsys):
    answer = json.dumps({"name": "Red scarf", "category": "accessory"})
    reply = {"stop_reason": "end_turn", "content": [{"type": "text", "text": answer}]}
    post = FakePost(reply)
    monkeypatch.setattr(llm, "request", post)
    photo = home / "scarf.png"
    photo.write_bytes(b"\x89PNG-bytes")
    assert cli.main(["--home", str(home), "add", str(photo), "--yes"]) == 0
    out = capsys.readouterr().out
    assert "from anthropic" in out and "Added" in out and "Red scarf" in out
    mime, data = sent_image("anthropic", post.calls[0]["body"])
    assert mime == "image/png" and base64.b64decode(data) == b"\x89PNG-bytes"


@pytest.mark.parametrize("name", ["anthropic", "openai", "google"])
def test_intake_reads_a_photo_through_each_provider(name, tmp_path):
    answer = json.dumps({"name": "Red scarf", "category": "accessory"})
    replies = {
        "anthropic": {"stop_reason": "end_turn", "content": [{"type": "text", "text": answer}]},
        "openai": {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": answer}]}],
        },
        "google": {
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": answer}]}}]
        },
    }
    photo = tmp_path / "scarf.webp"
    photo.write_bytes(b"RIFFwebp")
    post = FakePost(replies[name])
    proposal = propose([photo], "", [], Chain.parse(name, KEYS, post))
    assert proposal.fields["name"] == "Red scarf" and proposal.source == name
    assert sent_image(name, post.calls[0]["body"])[0] == "image/webp"


# ---- web search ----------------------------------------------------------------------------

STORES = ("uniqlo.com", "www.gap.com")


def test_anthropic_web_calls_get_only_search_and_fetch_on_the_store_sites():
    post = FakePost(ANTHROPIC_OK)
    assert backend("anthropic", post).run("find jeans", web=True, domains=STORES) == ANSWER
    tools = post.calls[0]["body"]["tools"]
    assert [t["type"] for t in tools] == ["web_search_20260209", "web_fetch_20260209"]
    assert all(t["allowed_domains"] == list(STORES) and t["max_uses"] > 0 for t in tools)


def test_anthropic_models_without_dynamic_filtering_get_the_basic_web_tools():
    post = FakePost(ANTHROPIC_OK)
    backend("anthropic", post, "claude-haiku-5-5").run("find jeans", web=True, domains=STORES)
    tools = post.calls[0]["body"]["tools"]
    assert [t["type"] for t in tools] == ["web_search_20250305", "web_fetch_20250910"]


def test_anthropic_resumes_a_paused_web_turn():
    paused = {
        "stop_reason": "pause_turn",
        "content": [
            {"type": "text", "text": "Searching. "},
            {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {}},
        ],
    }
    post = FakePost(paused, ANTHROPIC_OK)
    assert backend("anthropic", post).run("find jeans", web=True, domains=STORES).endswith(ANSWER)
    resumed = post.calls[1]["body"]["messages"]
    assert [m["role"] for m in resumed] == ["user", "assistant"]
    assert resumed[1]["content"] == paused["content"]


def test_anthropic_gives_up_on_a_turn_that_keeps_pausing():
    paused = {"stop_reason": "pause_turn", "content": []}
    post = FakePost(*[paused] * (llm.MAX_CONTINUATIONS + 1))
    with pytest.raises(LLMError, match="pause_turn"):
        backend("anthropic", post).run("find jeans", web=True, domains=STORES)


def test_openai_web_calls_search_only_the_store_sites():
    post = FakePost(OPENAI_OK)
    assert backend("openai", post).run("find jeans", web=True, domains=STORES) == ANSWER
    assert post.calls[0]["body"]["tools"] == [
        {"type": "web_search", "filters": {"allowed_domains": list(STORES)}}
    ]


def test_google_web_calls_ground_with_google_search():
    post = FakePost(GOOGLE_OK)
    assert backend("google", post).run("find jeans", web=True, domains=STORES) == ANSWER
    assert post.calls[0]["body"]["tools"] == [{"google_search": {}}]


@pytest.mark.parametrize("name", ["anthropic", "openai", "google"])
def test_plain_api_calls_get_no_tools(name):
    post = FakePost(OK[name])
    backend(name, post).run("hello")
    assert "tools" not in post.calls[0]["body"]
