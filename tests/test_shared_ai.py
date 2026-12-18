"""The owner's shared AI: who gets it, what is sent, and that it comes after a user's own keys."""

import json

import pytest

from outfit_agent.http import FetchError
from outfit_agent.llm import LLMError
from outfit_agent.web_ai import UserCredential, shared_backend, user_chain

URL = "http://ai-gateway:8090/v1"
ALICE = "alice@example.com"


class Gateway:
    def __init__(self, granted: bool = True, fail: bool = False) -> None:
        self.granted, self.fail, self.calls = granted, fail, []

    def __call__(self, url, data=None, headers=None, **_):
        self.calls.append((url, data, headers))
        if not self.granted:
            raise FetchError("HTTP 403 from ai-gateway:8090")
        if url.endswith("/models"):
            return b'{"data": []}'
        if self.fail:
            raise FetchError("HTTP 503 from ai-gateway:8090")
        return json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()


@pytest.fixture
def shared(monkeypatch):
    monkeypatch.setenv("SHARED_AI_URL", URL + "/")
    monkeypatch.setenv("SHARED_AI_TOKEN", "app-token")


def test_no_shared_ai_and_no_request_when_the_server_has_none():
    gateway = Gateway()
    assert user_chain([], post=gateway, email=ALICE) == (None, [])
    assert gateway.calls == []


def test_no_request_without_a_verified_email(shared):
    gateway = Gateway()
    assert user_chain([], post=gateway) == (None, [])
    assert gateway.calls == []


def test_someone_without_access_gets_no_chain(shared):
    assert user_chain([], post=Gateway(granted=False), email=ALICE) == (None, [])


def test_someone_with_access_is_named_to_the_gateway(shared):
    gateway = Gateway()
    backend = shared_backend(ALICE, gateway)
    assert backend.run("hi", []) == "hello"
    assert [c[0] for c in gateway.calls] == [f"{URL}/models", f"{URL}/chat/completions"]
    for _, _, headers in gateway.calls:
        assert headers["Authorization"] == "Bearer app-token"
        assert headers["X-Shared-AI-User"] == ALICE
    assert json.loads(gateway.calls[1][1])["model"] == "auto"


def test_the_token_stays_out_of_errors_and_reprs(shared):
    backend = shared_backend(ALICE, Gateway(fail=True))
    with pytest.raises(LLMError) as error:
        backend.run("hi", [])
    assert "app-token" not in str(error.value) + repr(backend)
    assert ALICE not in repr(backend)


def test_the_users_own_keys_come_first(shared):
    own = UserCredential(provider="openrouter", model="m/x", api_key="own-key")
    chain, _ = user_chain([own], post=Gateway(), email=ALICE)
    assert [b.name for b in chain.backends] == ["openrouter", "shared"]
