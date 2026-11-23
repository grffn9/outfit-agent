"""Going-shopping mode: budgets, store choice, model answers, product links and the CLI."""

from pathlib import Path

import pytest

from outfit_agent import llm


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
