"""Offline tests for per-user storage, encryption at rest, masking, log redaction,
`../model-backends` provider catalog, CSRF protection, and cross-user isolation."""

from __future__ import annotations

import json
import logging
import re
import shutil
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event
from urllib.response import addinfourl

import pytest
from starlette.testclient import TestClient

from outfit_agent import http, web
from outfit_agent.access import AccessVerifier, Identity, SigningKeys
from outfit_agent.config import load_config
from outfit_agent.secrets_box import (
    MASK_SOLID,
    SecretBox,
    SecretError,
    SecretRedactingFilter,
    mask_secret,
    redact_text,
)
from outfit_agent.web_ai import (
    ProviderCatalog,
    check_provider_key,
    default_http_get,
    key_format_warning,
    load_catalog,
    parse_provider_models,
)
from outfit_agent.web_store import KeyNotFoundError, KeyValidationError, UserStorage, WebStorage
from tests.test_web import FakeCerts, Key, as_user, claims, csrf_token, good_env

ALICE = "alice@example.com"
BOB = "bob@example.com"
ORIGIN = "http://testserver"
SECRET = "web-app-test-secret-key-at-least-32-chars!"


class FakeProviderHTTP:
    """In-memory fake provider HTTP responder recording every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], int]] = []
        self.responses: dict[str, tuple[int, bytes]] = {}
        self.raise_error: Exception | None = None

    def __call__(self, url: str, headers: dict[str, str], timeout: int) -> tuple[int, bytes]:
        self.calls.append((url, dict(headers), timeout))
        if self.raise_error is not None:
            raise self.raise_error
        for prefix, resp in self.responses.items():
            if url.startswith(prefix):
                return resp
        return 200, json.dumps(
            {
                "data": [{"id": "mock-chat-1"}, {"id": "text-embedding-3-small"}],
                "models": [
                    {
                        "name": "models/gemini-3.8-flash",
                        "supportedGenerationMethods": ["generateContent"],
                    },
                    {
                        "name": "models/text-embedding-004",
                        "supportedGenerationMethods": ["embedContent"],
                    },
                ],
            }
        ).encode("utf-8")


def _make_client(
    tmp_path: Path,
    rsa_key: Key,
    fake_http: FakeProviderHTTP | None = None,
    catalog=None,
) -> tuple[TestClient, FakeProviderHTTP, Path]:
    data_dir = tmp_path / "web-data"
    env = good_env(APP_SECRET_KEY=SECRET, OUTFIT_WEB_DATA=str(data_dir))
    settings = web.load_settings(env, root=tmp_path)
    certs = FakeCerts(rsa_key)
    keys = SigningKeys(settings.access.certs_url, fetch=certs)
    verifier = AccessVerifier(settings.access, keys)
    provider_http = fake_http or FakeProviderHTTP()
    app = web.create_app(settings, verifier, http_get=provider_http, catalog=catalog)
    return TestClient(app, base_url=ORIGIN), provider_http, data_dir


def _extract_key_ids(html_text: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"/keys/(key_[0-9a-f]+)", html_text)))


def _disk_contains(folder: Path, needle: str) -> bool:
    if not folder.exists():
        return False
    raw = needle.encode("utf-8")
    for path in folder.rglob("*"):
        if path.is_file() and raw in path.read_bytes():
            return True
    return False


# ---- encryption, masking, and log redaction ------------------------------------------------


def test_secret_box_roundtrip_and_context_binding():
    box = SecretBox(SECRET)
    secret = "sk-ant-api03-alice-secret-value-123456"
    ct1 = box.encrypt(secret, context="user:alice@example.com:provider_key")
    ct2 = box.encrypt(secret, context="user:alice@example.com:provider_key")
    assert ct1.startswith("v1:") and ct1 != ct2
    assert secret not in ct1
    assert "SecretBox" in repr(box) and SECRET not in repr(box)
    assert box.decrypt(ct1, context="user:alice@example.com:provider_key") == secret

    with pytest.raises(SecretError):
        box.decrypt(ct1, context="user:bob@example.com:provider_key")
    with pytest.raises(SecretError):
        SecretBox("different-secret-key-at-least-32-chars").decrypt(
            ct1, context="user:alice@example.com:provider_key"
        )
    with pytest.raises(SecretError):
        box.decrypt(ct1 + "x", context="user:alice@example.com:provider_key")
    with pytest.raises(SecretError):
        box.decrypt("not-valid", context="user:alice@example.com:provider_key")


def test_mask_secret_and_redaction():
    assert mask_secret("") == ""
    assert mask_secret("short") == MASK_SOLID
    assert mask_secret("1234567890123") == MASK_SOLID
    long_key = "sk-ant-api03-secret-key-alpha-99887766"
    masked = mask_secret(long_key)
    assert masked == "sk-a••••7766"
    assert long_key not in masked

    assert redact_text(f"failed with {long_key}", [long_key]) == "failed with [REDACTED]"

    flt = SecretRedactingFilter()
    rec = logging.LogRecord("test", logging.INFO, __file__, 1, "token=%s", (long_key,), None)
    assert flt.filter(rec)
    assert long_key not in rec.getMessage()
    # Opaque values are protected only in the operation handling them, even on rejection.
    opaque = "unprefixed-value"
    with pytest.raises(ValueError), flt.protect(opaque):
        rec = logging.makeLogRecord({"msg": "headers %s", "args": ({"key": opaque},)})
        assert flt.filter(rec) and opaque not in rec.getMessage()
        raise ValueError()
    rec = logging.makeLogRecord({"msg": opaque})
    assert flt.filter(rec) and rec.getMessage() == opaque


# ---- per-user storage and CLI isolation ----------------------------------------------------


def test_web_data_dir_and_cli_data_stay_separate(tmp_path: Path):
    cli_cfg = load_config(root=tmp_path, env={"OUTFIT_DATA": str(tmp_path / "cli-data")})
    web_cfg = web.load_settings(good_env(OUTFIT_WEB_DATA="custom-web"), root=tmp_path)
    assert cli_cfg.db_path == tmp_path / "cli-data" / "closet.db"
    assert web_cfg.data_dir == tmp_path / "custom-web"
    assert web.load_settings(good_env(), root=tmp_path).data_dir == tmp_path / "data" / "web"


def test_user_storage_scopes_dirs_and_blocks_cross_user_and_service(tmp_path: Path):
    storage = WebStorage(tmp_path / "web-data", SecretBox(SECRET))
    alice_id = Identity(kind="user", email=ALICE)
    bob_id = Identity(kind="user", email=BOB)
    svc_id = Identity(kind="service", service="ci-probe")

    with pytest.raises(PermissionError):
        storage.for_user(svc_id)

    alice_store = storage.for_user(alice_id)
    bob_store = storage.for_user(bob_id)
    assert alice_store.root != bob_store.root
    assert alice_store.db_path != bob_store.db_path

    alice_secret = "sk-ant-api03-alice-only-secret-000111"
    saved = alice_store.add_key("anthropic", alice_secret, model="claude-sonnet-5-5")
    assert alice_secret not in repr(saved)
    assert saved.masked_key == mask_secret(alice_secret)
    assert not _disk_contains(tmp_path / "web-data", alice_secret)

    assert bob_store.list_keys() == []
    with pytest.raises(KeyNotFoundError):
        bob_store.get_key(saved.id)
    with pytest.raises(KeyNotFoundError):
        bob_store.decrypt_key(saved.id)
    with pytest.raises(KeyNotFoundError):
        bob_store.update_key(saved.id, model="hijack")
    with pytest.raises(KeyNotFoundError):
        bob_store.move_key(saved.id, direction="up")
    with pytest.raises(KeyNotFoundError):
        bob_store.delete_key(saved.id)


# ---- model-backends catalog & key testing --------------------------------------------------


def test_catalog_exposes_model_backends_key_providers_and_choices():
    catalog = load_catalog(Path("/nonexistent-model-backends"))
    assert catalog.source == "builtin"
    ids = [p.id for p in catalog.providers]
    assert ids == ["anthropic", "openrouter", "copilot", "openai", "gemini"]
    assert "claude" not in ids
    assert catalog.normalize("google") == "gemini"
    with pytest.raises(ValueError):
        catalog.normalize("claude")
    assert "claude-sonnet-5-5" in catalog.all_suggested_models()
    assert "gpt-6.2-sol" in catalog.all_suggested_models()

    assert "Anthropic" in (key_format_warning("openai", "sk-ant-api03-12345678901234567890") or "")
    assert "sk-ant-oat" in (key_format_warning("anthropic", "sk-ant-oat01-123456789012345") or "")
    assert key_format_warning("openai", "sk-proj-12345678901234567890123") is None


def test_catalog_loads_from_sibling_model_backends_when_present(tmp_path: Path):
    if not shutil.which("node"):
        pytest.skip("node not available")
    mb_dir = tmp_path / "model-backends"
    (mb_dir / "src").mkdir(parents=True)
    (mb_dir / "src" / "catalog.ts").write_text(
        """
        export const PROVIDER_CATALOG = [
          {
            id: "claude",
            label: "Claude Pro or Max",
            env: "",
            pattern: /(?!)/,
            keyUrl: "https://claude.ai/upgrade",
            checkUrl: "",
            auth: "bearer",
            refused: [],
            placeholder: "",
            methods: ["terminal"],
            note: "CLI only",
          },
          {
            id: "openai",
            label: "OpenAI",
            env: "OPENAI_API_KEY",
            pattern: /^sk-[A-Za-z0-9_-]{10,100}$/,
            keyUrl: "https://platform.openai.com/api-keys",
            checkUrl: "https://api.openai.com/v1/models",
            modelsUrl: "https://api.openai.com/v1/custom-models",
            auth: "bearer",
            refused: [401, 403],
            placeholder: "sk-…",
            methods: ["key"],
            note: "GPT models",
          },
        ];
        """,
        encoding="utf-8",
    )
    examples = mb_dir / "examples"
    examples.mkdir()
    (examples / "connections.yaml").write_text(
        """backends:
  - &api
    adapter: openai
    apiKeyEnv: OPENAI_API_KEY
    model: example-chat-default
  - <<: *api
    model: example-chat-alternate
  - <<: *api
    apiKeyEnv: DEEPSEEK_API_KEY
    model: other-provider-only
""",
        encoding="utf-8",
    )
    catalog = load_catalog(mb_dir)
    assert catalog.source == str(mb_dir)
    assert [p.id for p in catalog.providers] == ["openai"]
    assert catalog.get("openai").check_url == "https://api.openai.com/v1/models"
    assert catalog.get("openai").models_url == "https://api.openai.com/v1/custom-models"
    assert catalog.get("openai").default_model == "example-chat-default"
    assert catalog.all_suggested_models() == ["example-chat-default", "example-chat-alternate"]
    rsa_key = Key("k1")
    client, _, _ = _make_client(tmp_path, rsa_key, catalog=catalog)
    page = client.get("/keys", headers=as_user(rsa_key, ALICE))
    for model in catalog.all_suggested_models():
        assert f'<option value="{model}">' in page.text
    assert "other-provider-only" not in page.text


def test_check_provider_key_uses_only_user_key_and_never_host_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-host-env-secret-must-never-be-used")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-openai-secret-must-never-be-used")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaHostGeminiSecretMustNeverBeUsed12345")

    fake = FakeProviderHTTP()
    user_ant = "sk-ant-api03-user-only-key-1234567890"
    res = check_provider_key("anthropic", user_ant, http_get=fake)
    assert res.status == "accepted"
    assert "mock-chat-1" in res.models
    url, hdrs, _ = fake.calls[0]
    assert url == "https://api.anthropic.com/v1/models?limit=1"
    assert hdrs["x-api-key"] == user_ant
    assert hdrs["anthropic-version"] == "2023-06-01"
    assert fake.calls[1] == ("https://api.anthropic.com/v1/models?limit=1000", hdrs, 10)

    fake.responses["https://generativelanguage.googleapis.com"] = (400, b"API_KEY_INVALID")
    user_gem = "AIzaUserOnlyGeminiKey12345678901234567890"
    gem_res = check_provider_key("google", user_gem, http_get=fake)
    assert gem_res.status == "refused"
    assert user_gem not in gem_res.message
    assert fake.calls[-1][1]["x-goog-api-key"] == user_gem

    fake.raise_error = http.FetchError("could not reach provider")
    net_res = check_provider_key("openai", "sk-user-net-err-123456789012345", http_get=fake)
    assert net_res.status == "unchecked"
    assert "sk-user-net-err" not in net_res.message


def test_openrouter_discovers_models_separately_from_key_metadata():
    fake = FakeProviderHTTP()
    fake.responses["https://openrouter.ai/api/v1/key"] = (200, b'{"data":{"limit":10}}')
    key = "personal-router-key"
    res = check_provider_key("openrouter", key, http_get=fake)
    assert res.status == "accepted" and res.models == ("mock-chat-1",)
    assert [call[0] for call in fake.calls] == [
        "https://openrouter.ai/api/v1/key",
        "https://openrouter.ai/api/v1/models",
    ]
    assert all(headers["Authorization"] == f"Bearer {key}" for _, headers, _ in fake.calls)
    fake.responses["https://openrouter.ai/api/v1/models"] = (503, b"")
    res = check_provider_key("openrouter", key, http_get=fake)
    assert res.status == "accepted" and res.models == ()


@pytest.mark.parametrize("header", ["x-api-key", "x-goog-api-key", "Authorization"])
def test_provider_transport_stops_at_redirect(monkeypatch, header):
    calls = []
    url = "https://provider.example/check"

    def redirect(handler, request):
        calls.append(request.full_url)
        assert request.full_url == url
        assert request.get_header(header.capitalize()) == "personal-token"
        headers = Message()
        headers["Location"] = "https://different.example/check"
        response = addinfourl(BytesIO(), headers, url, 302)
        response.msg = "Found"
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", redirect)
    assert default_http_get(url, {header: "personal-token"}) == (302, b"")
    assert calls == [url]


def test_parse_provider_models_filters_non_chat():
    openai_body = json.dumps(
        {
            "data": [
                {"id": "gpt-6.2-sol"},
                {"id": "text-embedding-3-large"},
                {"id": "gpt-image-1"},
            ]
        }
    ).encode("utf-8")
    assert parse_provider_models("openai", openai_body) == ["gpt-6.2-sol"]

    gemini_body = json.dumps(
        {
            "models": [
                {
                    "name": "models/gemini-3.8-flash",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
            ]
        }
    ).encode("utf-8")
    assert parse_provider_models("gemini", gemini_body) == ["gemini-3.8-flash"]


# ---- full web lifecycle, CSRF, masking, logs, and cross-user isolation ---------------------


def test_app_redacts_child_logger_messages_in_request_workers(tmp_path, monkeypatch, caplog):
    key = "opaque-personal-credential"
    rsa = Key("k1")

    def provider(url, headers, timeout):
        try:
            raise ValueError(headers["Authorization"])
        except ValueError:
            logging.getLogger("outfit_agent.web_ai").exception("checking headers %s", headers)
        return 200, b"{}"

    add_key = UserStorage.add_key

    def logging_add(store, provider, api_key, model):
        logging.getLogger("outfit_agent.web").warning("saving %s with %s", api_key, SECRET)
        return add_key(store, provider, api_key, model)

    monkeypatch.setattr(UserStorage, "add_key", logging_add)
    client, _, _ = _make_client(tmp_path, rsa, provider)
    headers = {**as_user(rsa, ALICE), "Origin": ORIGIN}
    form = {"csrf_token": csrf_token(client, headers), "provider": "openai", "api_key": key}
    assert (
        client.post("/keys", headers=headers, data={**form, "model": "x" * 201}).status_code == 422
    )
    saved = client.post("/keys", headers=headers, data=form)
    (key_id,) = _extract_key_ids(saved.text)
    checked = client.post(
        f"/keys/{key_id}/test", headers=headers, data={"csrf_token": form["csrf_token"]}
    )
    assert checked.status_code == 200
    assert "saving [REDACTED] with [REDACTED]" in caplog.text
    assert "checking headers" in caplog.text and "ValueError: Bearer [REDACTED]" in caplog.text
    assert key not in caplog.text and SECRET not in caplog.text


def test_keys_routes_require_verified_user_and_csrf(tmp_path: Path):
    rsa_key = Key("k1")
    client, _, _ = _make_client(tmp_path, rsa_key)
    alice_hdrs = as_user(rsa_key, ALICE)
    bob_hdrs = as_user(rsa_key, BOB)
    svc_hdrs = {"Cf-Access-Jwt-Assertion": rsa_key.sign(claims(None, common_name="ci-probe"))}

    # Unauthenticated and service tokens are refused.
    for method, path in (
        ("GET", "/keys"),
        ("POST", "/keys"),
        ("GET", "/keys/key_1234"),
        ("POST", "/keys/key_1234"),
        ("POST", "/keys/key_1234/test"),
        ("POST", "/keys/key_1234/move"),
        ("POST", "/keys/key_1234/delete"),
        ("DELETE", "/keys/key_1234"),
    ):
        assert client.request(method, path).status_code == 403
        assert client.request(method, path, headers=svc_hdrs).status_code == 403

    alice_tok = csrf_token(client, alice_hdrs)
    bob_tok = csrf_token(client, bob_hdrs)

    # Missing CSRF token, wrong user's CSRF token, or wrong origin are refused.
    for extra, form in (
        ({"Origin": ORIGIN}, {}),
        ({"Origin": ORIGIN}, {"csrf_token": bob_tok}),
        ({"Origin": "https://evil.example"}, {"csrf_token": alice_tok}),
        ({}, {"csrf_token": alice_tok}),
    ):
        res = client.post(
            "/keys",
            data={"provider": "openai", "api_key": "sk-test-123", **form},
            headers={**alice_hdrs, **extra},
        )
        assert res.status_code == 403


def test_full_key_lifecycle_masking_log_redaction_and_cross_user_isolation(
    tmp_path: Path, monkeypatch, caplog
):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-host-secret-must-not-be-used")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-secret-must-not-be-used")
    rsa_key = Key("k1")
    client, fake_http, data_dir = _make_client(tmp_path, rsa_key)
    alice_hdrs = as_user(rsa_key, ALICE)
    bob_hdrs = as_user(rsa_key, BOB)

    ant_secret = "sk-ant-api03-alice-alpha-secret-99887766"
    oai_secret = "sk-proj-alice-beta-secret-55443322"
    gem_secret = "AIzaSyAliceGammaSecretKey112233445566"

    with caplog.at_level(logging.DEBUG, logger="outfit_agent"):
        # Home links to /keys
        home = client.get("/", headers=alice_hdrs)
        assert home.status_code == 200 and 'href="/keys"' in home.text

        tok = csrf_token(client, alice_hdrs)
        # Empty API key returns 422
        bad_add = client.post(
            "/keys",
            data={"csrf_token": tok, "provider": "anthropic", "api_key": "   "},
            headers={**alice_hdrs, "Origin": ORIGIN},
        )
        assert bad_add.status_code == 422

        # Add 3 keys (including "google" alias -> "gemini")
        for prov, key_val, model in (
            ("anthropic", ant_secret, "claude-alice-custom"),
            ("openai", oai_secret, "gpt-5-mini"),
            ("google", gem_secret, "gemini-2.5-flash"),
        ):
            r = client.post(
                "/keys",
                data={"csrf_token": tok, "provider": prov, "api_key": key_val, "model": model},
                headers={**alice_hdrs, "Origin": ORIGIN},
            )
            assert r.status_code == 200
            for raw in (ant_secret, oai_secret, gem_secret, SECRET):
                assert raw not in r.text

        keys_page = client.get("/keys", headers=alice_hdrs)
        assert keys_page.status_code == 200
        key_ids = _extract_key_ids(keys_page.text)
        assert len(key_ids) == 3
        ant_id, oai_id, gem_id = key_ids

        # Masked values appear, raw secrets never appear on page or disk
        assert mask_secret(ant_secret) in keys_page.text
        assert mask_secret(oai_secret) in keys_page.text
        assert mask_secret(gem_secret) in keys_page.text
        for raw in (ant_secret, oai_secret, gem_secret):
            assert raw not in keys_page.text
            assert not _disk_contains(data_dir, raw)

        # Test Anthropic key (accepted)
        test_ok = client.post(
            f"/keys/{ant_id}/test",
            data={"csrf_token": tok},
            headers={**alice_hdrs, "Origin": ORIGIN},
        )
        assert test_ok.status_code == 200
        assert "accepted this key" in test_ok.text
        assert fake_http.calls[-1][1]["x-api-key"] == ant_secret
        assert "mock-chat-1" in test_ok.text  # discovered chat model in datalist
        assert ant_secret not in test_ok.text

        # Test OpenAI key with 401 refusal
        fake_http.responses["https://api.openai.com"] = (401, b'{"error": "invalid"}')
        test_bad = client.post(
            f"/keys/{oai_id}/test",
            data={"csrf_token": tok},
            headers={**alice_hdrs, "Origin": ORIGIN},
        )
        assert test_bad.status_code == 200
        assert "refused that key" in test_bad.text
        assert fake_http.calls[-1][1]["Authorization"] == f"Bearer {oai_secret}"
        assert oai_secret not in test_bad.text
        fake_http.responses.clear()

        # Reorder: move Gemini up from #3 to #2, then move OpenAI up or Gemini to #1
        move_res = client.post(
            f"/keys/{gem_id}/move",
            data={"csrf_token": tok, "direction": "up"},
            headers={**alice_hdrs, "Origin": ORIGIN},
        )
        assert move_res.status_code == 200
        reordered_ids = _extract_key_ids(move_res.text)
        assert reordered_ids == [ant_id, gem_id, oai_id]

        # Edit OpenAI key: update model without replacing secret, then replace secret
        edit_page = client.get(f"/keys/{oai_id}", headers=alice_hdrs)
        assert edit_page.status_code == 200
        assert oai_secret not in edit_page.text
        assert mask_secret(oai_secret) in edit_page.text

        upd1 = client.post(
            f"/keys/{oai_id}",
            data={
                "csrf_token": tok,
                "provider": "openai",
                "model": "gpt-alice-edited",
                "position": "1",
                "api_key": "",
            },
            headers={**alice_hdrs, "Origin": ORIGIN},
        )
        assert upd1.status_code == 200
        assert "gpt-alice-edited" in upd1.text
        assert _extract_key_ids(upd1.text) == [oai_id, ant_id, gem_id]

        new_oai_secret = "sk-proj-alice-replaced-secret-00112233"
        upd2 = client.post(
            f"/keys/{oai_id}",
            data={
                "csrf_token": tok,
                "provider": "openai",
                "model": "gpt-alice-edited",
                "api_key": new_oai_secret,
            },
            headers={**alice_hdrs, "Origin": ORIGIN},
        )
        assert upd2.status_code == 200
        assert mask_secret(new_oai_secret) in upd2.text
        assert new_oai_secret not in upd2.text
        assert not _disk_contains(data_dir, new_oai_secret)

        # Cross-user isolation: Bob sees empty keys and gets 404 on every Alice key ID
        bob_keys = client.get("/keys", headers=bob_hdrs)
        assert bob_keys.status_code == 200
        assert "No personal provider keys saved yet." in bob_keys.text
        for marker in ("gpt-alice-edited", "claude-alice-custom", ant_id, oai_id, gem_id):
            assert marker not in bob_keys.text

        bob_tok = csrf_token(client, bob_hdrs)
        assert client.get(f"/keys/{ant_id}", headers=bob_hdrs).status_code == 404
        assert client.get(f"/keys?notice=tested&key={ant_id}", headers=bob_hdrs).status_code == 404
        for method, path, data in (
            ("POST", f"/keys/{ant_id}", {"provider": "openai", "model": "x"}),
            ("POST", f"/keys/{ant_id}/test", {}),
            ("POST", f"/keys/{ant_id}/move", {"direction": "up"}),
            ("POST", f"/keys/{ant_id}/delete", {}),
            ("DELETE", f"/keys/{ant_id}", None),
        ):
            res = client.request(
                method,
                path,
                data={**(data or {}), "csrf_token": bob_tok} if data is not None else None,
                headers={
                    **bob_hdrs,
                    "Origin": ORIGIN,
                    **({"X-CSRF-Token": bob_tok} if data is None else {}),
                },
            )
            assert res.status_code == 404

        # Alice's keys are still intact, and Alice can remove them
        del_res = client.post(
            f"/keys/{gem_id}/delete",
            data={"csrf_token": tok},
            headers={**alice_hdrs, "Origin": ORIGIN},
        )
        assert del_res.status_code == 200
        assert _extract_key_ids(del_res.text) == [oai_id, ant_id]

        del_api = client.delete(
            f"/keys/{oai_id}",
            headers={**alice_hdrs, "Origin": ORIGIN, "X-CSRF-Token": tok},
        )
        assert del_api.status_code == 200
        assert del_api.json() == {"deleted": oai_id}

    # No secret values leaked to logs
    for raw in (ant_secret, oai_secret, new_oai_secret, gem_secret, SECRET):
        assert raw not in caplog.text


@pytest.mark.parametrize("position", ["\u00b2", "9" * 5000])
def test_odd_key_positions_get_a_friendly_error(tmp_path: Path, position):
    rsa_key = Key("k1")
    client, _, data_dir = _make_client(tmp_path, rsa_key)
    store = _user_store(data_dir)
    ids = [store.add_key("openai", f"sk-test-{n}").id for n in range(2)]
    headers = {**as_user(rsa_key, ALICE), "Origin": ORIGIN}
    form = {"csrf_token": csrf_token(client, headers), "position": position}

    edit = client.post(f"/keys/{ids[1]}", data=form, headers=headers)
    assert edit.status_code == 422 and "Position must be a positive number." in edit.text
    move = client.post(f"/keys/{ids[1]}/move", data=form, headers=headers)
    assert move.status_code == 422 and "Specify direction" in move.text
    assert [k.id for k in store.list_keys()] == ids


def test_user_storage_key_validation_errors(tmp_path: Path):
    storage = WebStorage(tmp_path / "web-data", SecretBox(SECRET))
    alice = storage.for_user(Identity(kind="user", email=ALICE))
    with pytest.raises(KeyValidationError):
        alice.add_key("claude", "sk-ant-123")
    with pytest.raises(KeyValidationError):
        alice.add_key("openai", "line1\nline2")
    with pytest.raises(KeyValidationError):
        alice.add_key("openai", "sk-valid-key-123", model="x" * 201)


@pytest.mark.parametrize(
    "bad_key",
    [
        "sk-made-up\u2026wxyz",  # shortened by a provider's dashboard
        "sk-made-up-key\u200b",  # a trailing zero-width space, which strip() keeps
        "sk-made-up key",
        "sk-made-up\nkey",
        "sk-made-up\x7fkey",
    ],
)
def test_key_that_cannot_go_in_a_header_is_refused(tmp_path: Path, bad_key):
    rsa_key = Key("k1")
    client, fake_http, data_dir = _make_client(tmp_path, rsa_key)
    store = _user_store(data_dir)
    saved = store.add_key("openai", GOOD_KEY)
    headers = {**as_user(rsa_key, ALICE), "Origin": ORIGIN}
    form = {"csrf_token": csrf_token(client, headers), "api_key": bad_key}

    added = client.post("/keys", data={**form, "provider": "openai"}, headers=headers)
    edited = client.post(f"/keys/{saved.id}", data=form, headers=headers)
    for page in (added, edited):
        assert page.status_code == 422
        assert "Copy the whole key again" in page.text
        assert "sk-made-up" not in page.text
    assert [c.api_key for c in store.credentials()] == [GOOD_KEY]
    assert fake_http.calls == []


OTHER_SECRET = "an-older-app-secret-key-of-32-chars-or-more"
GOOD_KEY = "sk-proj-readable-key-1234567890"


def _user_store(data_dir: Path, secret: str = SECRET) -> UserStorage:
    return WebStorage(data_dir, SecretBox(secret)).for_user(Identity(kind="user", email=ALICE))


def test_readable_keys_are_used_when_another_cannot_be_decrypted(tmp_path):
    old = _user_store(tmp_path, OTHER_SECRET)
    store = _user_store(tmp_path)
    bad = old.add_key("anthropic", "sk-ant-old-first-1234567890")
    with pytest.raises(SecretError):  # nothing usable: the caller hears why
        store.credentials()
    good = store.add_key("openai", GOOD_KEY, "gpt-custom")
    old.add_key("gemini", "AIza-old-last-1234567890")

    (cred,) = store.credentials()
    assert (cred.provider, cred.model, cred.api_key) == ("openai", "gpt-custom", GOOD_KEY)
    assert [k.readable for k in store.list_keys()] == [False, True, False]
    assert not store.get_key(bad.id).readable and store.get_key(bad.id).masked_key == ""
    assert store.move_key(good.id, direction="top")[0].id == good.id


def test_unreadable_key_can_be_seen_replaced_and_removed(tmp_path):
    rsa = Key("k1")
    client, fake_http, data_dir = _make_client(tmp_path, rsa)
    headers = {**as_user(rsa, ALICE), "Origin": ORIGIN}
    old = _user_store(data_dir, OTHER_SECRET)
    replaced = old.add_key("anthropic", "sk-ant-old-one-1234567890")
    removed = old.add_key("gemini", "AIza-old-two-1234567890")
    _user_store(data_dir).add_key("openai", GOOD_KEY)

    page = client.get("/keys", headers=headers)
    assert page.status_code == 200
    assert page.text.count(">Unreadable</span>") == 2
    assert mask_secret(GOOD_KEY) in page.text
    assert f'href="/keys/{replaced.id}">Replace</a>' in page.text
    assert f'action="/keys/{removed.id}/delete"' in page.text
    assert f'action="/keys/{replaced.id}/test"' not in page.text

    form = {"csrf_token": csrf_token(client, headers)}
    tested = client.post(f"/keys/{replaced.id}/test", headers=headers, data=form)
    assert tested.status_code == 200 and "so it was not tested" in tested.text
    assert fake_http.calls == []

    edit = client.get(f"/keys/{replaced.id}", headers=headers)
    assert edit.status_code == 200 and "can&#x27;t be read" in edit.text
    assert f'action="/keys/{replaced.id}/test"' not in edit.text
    new_key = "sk-ant-api03-new-key-0987654321"
    saved = client.post(f"/keys/{replaced.id}", headers=headers, data={**form, "api_key": new_key})
    assert saved.status_code == 200 and mask_secret(new_key) in saved.text
    assert saved.text.count(">Unreadable</span>") == 1

    gone = client.post(f"/keys/{removed.id}/delete", headers=headers, data=form)
    assert gone.status_code == 200 and removed.id not in gone.text
    assert "Unreadable" not in gone.text
    assert [c.api_key for c in _user_store(data_dir).credentials()] == [new_key, GOOD_KEY]


def test_concurrent_adds_assign_distinct_priorities(tmp_path):
    store = WebStorage(tmp_path, SecretBox(SECRET)).for_user(Identity(kind="user", email=ALICE))
    workers = 8
    ready = Barrier(workers)

    def add(index):
        ready.wait(timeout=10)
        return store.add_key("openai", f"credential-{index}").position

    with ThreadPoolExecutor(max_workers=workers) as pool:
        positions = list(pool.map(add, range(workers)))
    assert sorted(positions) == [key.position for key in store.list_keys()] == list(range(1, 9))


@pytest.mark.parametrize("change", ["replace", "provider", "delete"])
def test_in_flight_check_discards_result_after_key_change(tmp_path, change):
    started, finish = Event(), Event()

    def slow_provider(url, headers, timeout):
        assert headers["Authorization"] == "Bearer original"
        started.set()
        assert finish.wait(timeout=10)
        return 200, b'{"data":[{"id":"stale-model"}]}'

    rsa = Key("k1")
    client, _, _ = _make_client(tmp_path, rsa, slow_provider)
    headers = {**as_user(rsa, ALICE), "Origin": ORIGIN}
    form = {"csrf_token": csrf_token(client, headers)}
    saved = client.post(
        "/keys", headers=headers, data={**form, "provider": "openai", "api_key": "original"}
    )
    (key_id,) = _extract_key_ids(saved.text)
    path = f"/keys/{key_id}"

    with ThreadPoolExecutor(max_workers=1) as pool:
        checking = pool.submit(client.post, f"{path}/test", headers=headers, data=form)
        try:
            assert started.wait(timeout=10)
            if change == "delete":
                changed = client.post(f"{path}/delete", headers=headers, data=form)
            else:
                fields = (
                    {"provider": "openrouter"}
                    if change == "provider"
                    else {"api_key": "replacement"}
                )
                changed = client.post(path, headers=headers, data={**form, **fields})
            assert changed.status_code == 200
        finally:
            finish.set()
        assert checking.result().status_code == (404 if change == "delete" else 409)

    page = client.get("/keys", headers=headers)
    assert page.status_code == 200
    assert "Verified" not in page.text and "stale-model" not in page.text
    assert (key_id in page.text) == (change != "delete")


@pytest.mark.parametrize(
    "content",
    [
        "",
        "# comment only\n",
        "- not-a-mapping\n",
        "backends: not-a-list\n",
        "backends:\n  - just-a-string\n",
    ],
)
def test_load_catalog_falls_back_on_invalid_connections_yaml(tmp_path, content):
    mb_dir = tmp_path / "model-backends"
    (mb_dir / "lib").mkdir(parents=True)
    (mb_dir / "lib" / "providers.js").write_text(
        """export const PROVIDERS = [
          {
            id: "openai",
            label: "OpenAI",
            env: "OPENAI_API_KEY",
            pattern: "^sk-",
            keyUrl: "https://platform.openai.com/api-keys",
            checkUrl: "https://api.openai.com/v1/models",
            auth: "bearer",
            refused: [401, 403],
            placeholder: "sk-…",
            methods: ["key"],
            note: "GPT models",
          },
        ];
        """,
        encoding="utf-8",
    )
    examples = mb_dir / "examples"
    examples.mkdir()
    (examples / "connections.yaml").write_text(content, encoding="utf-8")

    catalog = load_catalog(mb_dir)
    assert catalog.source == "builtin"
    assert catalog.get("openai").id == "openai"


def test_dev_without_secret_refuses_persistent_keys_instead_of_crashing(tmp_path):
    data_dir = tmp_path / "web-data"
    stable = web.load_settings(
        {
            "APP_ENV": "development",
            "DEV_AUTH_EMAIL": ALICE,
            "APP_SECRET_KEY": SECRET,
            "OUTFIT_WEB_DATA": str(data_dir),
        },
        root=tmp_path,
    )
    stable_client = TestClient(web.create_app(stable), base_url=ORIGIN)
    form_page = stable_client.get("/keys")
    assert form_page.status_code == 200
    token = csrf_token(stable_client, {})
    saved = stable_client.post(
        "/keys",
        headers={"Origin": ORIGIN},
        data={"csrf_token": token, "provider": "openai", "api_key": "sk-stable-secret"},
    )
    assert saved.status_code == 200
    (key_id,) = _extract_key_ids(saved.text)

    ephemeral = web.load_settings(
        {
            "APP_ENV": "development",
            "DEV_AUTH_EMAIL": ALICE,
            "OUTFIT_WEB_DATA": str(data_dir),
        },
        root=tmp_path,
    )
    assert ephemeral.ephemeral_secret is True
    ephemeral_client = TestClient(web.create_app(ephemeral), base_url=ORIGIN)
    dev_token = csrf_token(ephemeral_client, {})

    res_index = ephemeral_client.get("/keys")
    assert res_index.status_code == 503
    assert "APP_SECRET_KEY" in res_index.text

    res_add = ephemeral_client.post(
        "/keys",
        headers={"Origin": ORIGIN},
        data={"csrf_token": dev_token, "provider": "openai", "api_key": "sk-ephemeral"},
    )
    assert res_add.status_code == 503
    assert "APP_SECRET_KEY" in res_add.text

    res_detail = ephemeral_client.get(f"/keys/{key_id}")
    assert res_detail.status_code == 503

    res_delete = ephemeral_client.delete(
        f"/keys/{key_id}", headers={"Origin": ORIGIN, "X-CSRF-Token": dev_token}
    )
    assert res_delete.status_code == 503


def test_stylesheet_uses_accessible_light_warning_color_and_keeps_dark_override(tmp_path):
    rsa_key = Key("k1")
    client, _, _ = _make_client(tmp_path, rsa_key)
    css = client.get("/static/app.css", headers=as_user(rsa_key, ALICE))
    assert css.status_code == 200
    assert "--warn: #855000;" in css.text
    assert "--warn: #e5ae55;" in css.text


def test_a_key_whose_provider_left_the_catalog_can_be_seen_and_removed(tmp_path):
    full = load_catalog(Path("/nonexistent-model-backends"))
    fewer = ProviderCatalog([p for p in full.providers if p.id != "gemini"])
    rsa = Key("k1")
    client, fake_http, data_dir = _make_client(tmp_path, rsa, catalog=fewer)
    headers = {**as_user(rsa, ALICE), "Origin": ORIGIN}
    old = _user_store(data_dir).add_key("gemini", "AIza-old-two-1234567890")

    page = client.get("/keys", headers=headers)
    assert page.status_code == 200 and "gemini" in page.text
    assert f'action="/keys/{old.id}/test"' not in page.text
    assert f'action="/keys/{old.id}/delete"' in page.text

    edit = client.get(f"/keys/{old.id}", headers=headers)
    assert edit.status_code == 200 and f'action="/keys/{old.id}/test"' not in edit.text
    # Without this the browser would pick the first provider, and the old key would go to it.
    assert '<option value="" selected disabled>Choose a provider</option>' in edit.text
    assert re.search(r'name="api_key"[^>]*required', edit.text)

    form = {"csrf_token": csrf_token(client, headers)}
    tested = client.post(f"/keys/{old.id}/test", headers=headers, data=form)
    assert tested.status_code == 200 and "no longer supported" in tested.text
    assert fake_http.calls == []
    moved = client.post(f"/keys/{old.id}", headers=headers, data={**form, "provider": "openai"})
    assert moved.status_code == 422 and "new API key" in moved.text
    gone = client.post(f"/keys/{old.id}/delete", headers=headers, data=form)
    assert gone.status_code == 200 and old.id not in gone.text
