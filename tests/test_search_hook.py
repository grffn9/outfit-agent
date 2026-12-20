"""The claude CLI's WebSearch hook: only searches limited to the store sites go ahead."""

import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from outfit_agent import llm, search_hook

STORES = ("hm.com", "uniqlo.com")


def search(**tool_input) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "WebSearch",
        "tool_input": {"query": "black jeans", **tool_input},
        "tool_use_id": "toolu_01",
    }


def fake_claude(monkeypatch):
    monkeypatch.setattr(llm.shutil, "which", lambda cmd: "/bin/claude" if cmd == "claude" else None)


# ---- the command line ----------------------------------------------------------------------


def test_claude_web_command_passes_the_search_hook_settings(monkeypatch, tmp_path):
    fake_claude(monkeypatch)
    work = tmp_path / "work"
    cmd, _ = llm.Backend("claude").command("find a coat", [], work, web=True, domains=STORES)
    assert cmd[cmd.index("--tools") :] == [
        "--tools",
        "WebSearch,WebFetch",
        "--allowedTools",
        "WebSearch",
        "WebFetch(domain:hm.com)",
        "WebFetch(domain:*.hm.com)",
        "WebFetch(domain:uniqlo.com)",
        "WebFetch(domain:*.uniqlo.com)",
        "--permission-mode",
        "dontAsk",
        "--settings",
        str(tmp_path / llm.CLAUDE_WEB_SETTINGS),  # beside the work folder, not in it
        "--setting-sources",
        "",
        "--strict-mcp-config",
    ]


def test_claude_web_command_without_store_sites_has_no_web_tools(monkeypatch, tmp_path):
    fake_claude(monkeypatch)
    cmd, _ = llm.Backend("claude").command("find a coat", [], tmp_path, web=True, domains=())
    assert cmd[cmd.index("--tools") :] == ["--tools", ""]
    assert "--settings" not in cmd and not any("Web" in arg for arg in cmd)


def test_search_hook_settings_run_this_python_without_a_shell():
    settings = llm.claude_web_settings(["hm.com", "uniqlo.com"])
    assert settings == {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "WebSearch",
                    "hooks": [
                        {
                            "type": "command",
                            "command": sys.executable,
                            "args": ["-I", str(llm.SEARCH_HOOK), "hm.com", "uniqlo.com"],
                            "timeout": llm.SEARCH_HOOK_TIMEOUT,
                            "onFailure": "block",
                        }
                    ],
                }
            ]
        }
    }
    assert llm.SEARCH_HOOK.is_file() and llm.SEARCH_HOOK == Path(search_hook.__file__)


def test_search_hook_settings_keep_a_windows_path_with_spaces_as_one_argument(monkeypatch):
    python = r"C:\Program Files\Python 3.13\python.exe"
    monkeypatch.setattr(llm.sys, "executable", python)
    hook = json.loads(json.dumps(llm.claude_web_settings(["hm.com"])))["hooks"]["PreToolUse"][0]
    assert hook["hooks"][0]["command"] == python  # exec form: no shell re-splits or unquotes it


def run_claude_web(monkeypatch, domains):
    """Backend.run with run_command faked: (argv, the settings file's JSON or None)."""
    fake_claude(monkeypatch)
    seen = {}

    def fake_run_command(cmd, stdin, timeout, cwd):
        seen["cmd"] = cmd
        path = Path(cwd).parent / llm.CLAUDE_WEB_SETTINGS
        seen["settings"] = json.loads(path.read_text("utf-8")) if path.exists() else None
        return 0, '{"picks": []}', ""

    monkeypatch.setattr(llm, "run_command", fake_run_command)
    assert llm.Backend("claude").run("find a coat", web=True, domains=domains) == '{"picks": []}'
    return seen["cmd"], seen["settings"]


def test_claude_web_run_writes_the_hook_settings_it_passes(monkeypatch):
    cmd, settings = run_claude_web(monkeypatch, ("HM.com", "hm.com", "evil.example) Bash(*"))
    assert settings == llm.claude_web_settings(["hm.com"])
    assert Path(cmd[cmd.index("--settings") + 1]).name == llm.CLAUDE_WEB_SETTINGS


def test_claude_web_run_without_store_sites_writes_no_settings(monkeypatch):
    cmd, settings = run_claude_web(monkeypatch, ())
    assert settings is None and "--settings" not in cmd


def test_claude_web_run_stops_when_the_hook_is_missing(monkeypatch, tmp_path):
    fake_claude(monkeypatch)
    monkeypatch.setattr(llm, "SEARCH_HOOK", tmp_path / "gone.py")
    monkeypatch.setattr(llm, "run_command", lambda *a: pytest.fail("claude ran without the hook"))
    with pytest.raises(llm.LLMError, match="web search hook"):
        llm.Backend("claude").run("find a coat", web=True, domains=STORES)


# ---- the hook's decision -------------------------------------------------------------------


@pytest.mark.parametrize(
    "allowed",
    [["hm.com"], ["www2.hm.com"], ["HM.com."], [" uniqlo.com "], ["hm.com", "www.uniqlo.com"]],
)
def test_searches_on_store_sites_go_ahead(allowed):
    assert search_hook.decide(search(allowed_domains=allowed), STORES) is None
    narrower = search(allowed_domains=allowed, blocked_domains=["evil.example"])
    assert search_hook.decide(narrower, STORES) is None


@pytest.mark.parametrize(
    "tool_input",
    [
        {},  # an unrestricted search
        {"allowed_domains": []},
        {"allowed_domains": None},
        {"blocked_domains": ["evil.example"]},  # blocking some sites still searches the rest
        {"allowed_domains": "hm.com"},
        {"allowed_domains": ["evil.example"]},
        {"allowed_domains": ["hm.com", "evil.example"]},
        {"allowed_domains": ["evilhm.com"]},
        {"allowed_domains": ["hm.com.evil.example"]},
        {"allowed_domains": ["*.hm.com"]},
        {"allowed_domains": ["https://hm.com"]},
        {"allowed_domains": ["hm.com/jeans"]},
        {"allowed_domains": ["com"]},
        {"allowed_domains": [7]},
        {"allowed_domains": [None]},
    ],
)
def test_searches_not_limited_to_the_store_sites_are_denied(tool_input):
    reason = search_hook.decide(search(**tool_input), STORES)
    assert reason and reason.startswith("Web search denied")
    assert "hm.com, uniqlo.com" in reason  # tells the model how to search instead


@pytest.mark.parametrize(
    "event",
    [
        None,
        [],
        "WebSearch",
        {},
        {"tool_name": "WebSearch"},
        {"tool_name": "WebSearch", "tool_input": "hm.com"},
        {"tool_name": "WebFetch", "tool_input": {"allowed_domains": ["hm.com"]}},
        {"tool_input": {"allowed_domains": ["hm.com"]}},
    ],
)
def test_calls_the_hook_cant_read_are_denied(event):
    assert search_hook.decide(event, STORES) == search_hook.UNREADABLE


def test_every_search_is_denied_without_store_sites():
    assert "no store sites" in search_hook.decide(search(allowed_domains=["hm.com"]), ())


def test_a_long_bad_domain_list_is_cut_short_in_the_reason():
    reason = search_hook.decide(search(allowed_domains=["x" * 500 + ".com"]), STORES)
    assert len(reason) < 300


# ---- the hook's exit codes -----------------------------------------------------------------


def hook_main(capsys, argv, payload) -> tuple[int, str, str]:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    code = search_hook.main(argv, io.BytesIO(raw))
    out, err = capsys.readouterr()
    return code, out, err


def test_hook_exits_0_silently_for_a_store_search(capsys):
    assert hook_main(capsys, list(STORES), search(allowed_domains=["hm.com"])) == (0, "", "")


def test_hook_exits_2_with_the_reason_for_an_unrestricted_search(capsys):
    code, out, err = hook_main(capsys, list(STORES), search())
    assert code == 2 and out == ""
    assert "Web search denied" in err and "hm.com, uniqlo.com" in err


@pytest.mark.parametrize("raw", [b"", b"not json", b"\xff\xfe\x00", b"[1, 2"])
def test_hook_denies_input_it_cant_parse(capsys, raw):
    code, _, err = hook_main(capsys, list(STORES), raw)
    assert code == 2 and search_hook.UNREADABLE in err


def test_hook_ignores_store_arguments_that_are_not_plain_hostnames(capsys):
    stores = ["*", "evil.example)", "hm.com"]
    code, _, err = hook_main(capsys, stores, search(allowed_domains=["*"]))
    assert code == 2 and "one or more of hm.com." in err


def test_hook_fails_closed_when_deciding_crashes(capsys, monkeypatch):
    def boom(event, stores):
        raise RuntimeError("bug")

    monkeypatch.setattr(search_hook, "decide", boom)
    code, _, err = hook_main(capsys, list(STORES), search(allowed_domains=["hm.com"]))
    assert code == 2 and search_hook.UNREADABLE in err


def test_hook_runs_as_claude_code_starts_it_from_a_folder_with_spaces(tmp_path):
    """The command and args from the settings, run directly with no shell, as Claude Code's exec
    form does: the script needs only the standard library, even under -I."""
    folder = tmp_path / "Program Files" / "outfit agent"
    folder.mkdir(parents=True)
    script = folder / "search_hook.py"
    shutil.copyfile(llm.SEARCH_HOOK, script)
    hook = llm.claude_web_settings(list(STORES))["hooks"]["PreToolUse"][0]["hooks"][0]
    args = [str(script) if arg == str(llm.SEARCH_HOOK) else arg for arg in hook["args"]]

    def run(event) -> subprocess.CompletedProcess:
        return subprocess.run(
            [hook["command"], *args],
            input=json.dumps(event).encode(),
            capture_output=True,
            cwd=tmp_path,
            timeout=hook["timeout"],
        )

    allowed = run(search(allowed_domains=["www2.hm.com"]))
    assert (allowed.returncode, allowed.stdout, allowed.stderr) == (0, b"", b"")
    denied = run(search())
    assert denied.returncode == 2 and b"Web search denied" in denied.stderr
