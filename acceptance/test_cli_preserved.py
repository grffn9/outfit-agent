"""Acceptance tests ensuring all 16 existing single-user CLI commands keep working."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

from .conftest import JPEG_BYTES, REPO_ROOT, free_port
from .mock_internet import MockInternetServer


def _cli_env(shim_dir: Path, mock_port: int) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OUTFIT_")}
    py_paths = [str(shim_dir), str(REPO_ROOT)]
    if env.get("PYTHONPATH"):
        py_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["OUTFIT_ACCEPTANCE_MOCK_PORT"] = str(mock_port)
    return env


def _run_cli(home: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "outfit_agent.cli", "--home", str(home), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_all_existing_cli_commands_keep_working(
    tmp_path: Path,
    shim_dir: Path,
    mock_internet: MockInternetServer,
) -> None:
    home = tmp_path / "cli-home"
    home.mkdir()
    (home / ".env").write_text(
        "OUTFIT_ZIP=10001\n"
        "OUTFIT_LLM=openai\n"
        "OPENAI_API_KEY=sk-mock-cli-key\n"
        "OUTFIT_SERVE_TOKEN=local-phone-intake-token-1234\n",
        encoding="utf-8",
    )
    env = _cli_env(shim_dir, mock_internet.port)

    photo_path = tmp_path / "shirt.jpg"
    photo_path.write_bytes(JPEG_BYTES)

    # 1. `add` (manual / offline with photo)
    for item_args in (
        [
            "add",
            str(photo_path),
            "--no-llm",
            "--yes",
            "--set",
            "name=Navy Oxford Shirt",
            "--set",
            "category=top",
            "--set",
            "warmth=2",
            "--set",
            "formality=3",
        ],
        [
            "add",
            "--no-llm",
            "--yes",
            "--set",
            "name=Olive Chinos",
            "--set",
            "category=bottom",
            "--set",
            "warmth=2",
            "--set",
            "formality=3",
        ],
        [
            "add",
            "--no-llm",
            "--yes",
            "--set",
            "name=White Leather Sneakers",
            "--set",
            "category=shoes",
            "--set",
            "warmth=2",
            "--set",
            "formality=2",
        ],
    ):
        res = _run_cli(home, env, *item_args)
        assert res.returncode == 0, res.stderr + res.stdout

    # 2. `items`
    items_res = _run_cli(home, env, "items")
    assert items_res.returncode == 0
    assert "TOP-001" in items_res.stdout
    assert "Navy Oxford Shirt" in items_res.stdout

    # 3. `show`
    show_res = _run_cli(home, env, "show", "TOP-001")
    assert show_res.returncode == 0
    assert "Navy Oxford Shirt" in show_res.stdout

    # 4. `edit`
    edit_res = _run_cli(home, env, "edit", "TOP-001", "size=M", "brand=Uniqlo")
    assert edit_res.returncode == 0

    # 5. `note`
    note_res = _run_cli(home, env, "note", "TOP-001", "fits", "great")
    assert note_res.returncode == 0

    # 6. `status`
    laundry_res = _run_cli(home, env, "status", "laundry", "TOP-001")
    assert laundry_res.returncode == 0
    avail_res = _run_cli(home, env, "status", "available", "--from", "laundry")
    assert avail_res.returncode == 0

    # 7. `today`
    today_res = _run_cli(home, env, "today", "--no-llm")
    assert today_res.returncode == 0
    assert "Navy Oxford Shirt" in today_res.stdout

    # 8. `with`
    with_res = _run_cli(home, env, "with", "TOP-001", "BTM-001", "SHO-001", "--no-llm")
    assert with_res.returncode == 0
    assert "TOP-001" in with_res.stdout

    # 9. `wore` & 10. `history` & 11. `skip`
    wore_res = _run_cli(home, env, "wore")
    assert wore_res.returncode == 0
    hist_res = _run_cli(home, env, "history")
    assert hist_res.returncode == 0
    assert date.today().isoformat() in hist_res.stdout
    skip_res = _run_cli(home, env, "skip")
    assert skip_res.returncode == 0

    # 12. `pack`
    t0 = (date.today() + timedelta(days=2)).isoformat()
    t1 = (date.today() + timedelta(days=4)).isoformat()
    pack_res = _run_cli(home, env, "pack", "Boston, MA", "--from", t0, "--to", t1, "--no-llm")
    assert pack_res.returncode == 0
    assert "Boston" in pack_res.stdout

    # 13. `shop`
    shop_res = _run_cli(home, env, "shop", "online", "--budget", "120", "--no-suggest", "--no-llm")
    assert shop_res.returncode == 0

    # 14. `check`
    check_res = _run_cli(home, env, "check")
    assert check_res.returncode == 0
    assert "New York" in check_res.stdout

    # 15. `schedule`
    sched_res = _run_cli(home, env, "schedule", "--time", "07:00")
    assert sched_res.returncode == 0
    assert "today" in sched_res.stdout

    # 16. `serve` (local phone intake server)
    port = free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "outfit_agent.cli",
            "--home",
            str(home),
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 8.0
        body = ""
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1) as resp:
                    body = resp.read().decode("utf-8", errors="replace")
                    if resp.status == 200:
                        break
            except urllib.error.HTTPError as err:
                body = err.read().decode("utf-8", errors="replace")
                err.close()
                if body:
                    break
            except OSError:
                time.sleep(0.1)
        assert "<form" in body.lower()
    finally:
        proc.terminate()
        proc.wait(timeout=5)
