"""Call a logged-in LLM CLI (GitHub Copilot, Gemini via Antigravity `agy`, or Claude Code).

Backends are tried in order (Claude last by default). Each call can attach images, which the
intake step uses to read photos of clothes and their tags.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

BACKENDS = ("copilot", "gemini", "claude")
DEFAULT_CHAIN = "copilot,gemini,claude"
DEFAULT_MODELS = {"copilot": "gpt-6.1-sol", "gemini": "gemini-3.8-flash-medium"}
WEB_BACKENDS = ("gemini", "claude")  # run with read-only web search; Copilot's isn't set up yet
CLAUDE_WEB_TOOLS = "WebSearch,WebFetch"
IMAGE_TYPES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
ARGV_PROMPT_LIMIT = 30_000  # Windows caps a command line at 32,767 characters


class LLMError(RuntimeError):
    pass


def _find_agy() -> str | None:
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
    for cand in (Path(base) / "agy" / "bin" / "agy.exe", Path(base) / "agy" / "bin" / "agy"):
        if cand.exists():
            return str(cand)
    return None


def _wrap_script(cmd: list[str]) -> list[str]:
    """A .ps1 shim needs PowerShell. npm's .cmd shims run directly (Windows starts batch files
    itself), which keeps empty arguments and paths with spaces intact; `cmd /c` would not."""
    if os.name == "nt" and cmd[0].lower().endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *cmd]
    return cmd


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop a timed-out CLI and everything it started (a .cmd shim's node, say)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.kill()
    except OSError:
        pass


def run_command(cmd: list[str], stdin: str | None, timeout: int, cwd: str) -> tuple[int, str, str]:
    """(returncode, stdout, stderr). On timeout, kills the whole process tree and raises
    subprocess.TimeoutExpired."""
    proc = subprocess.Popen(
        _wrap_script(cmd),
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        start_new_session=os.name != "nt",
    )
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        raise
    return proc.returncode, out, err


@dataclass
class Backend:
    name: str  # copilot | gemini | claude
    model: str | None = None
    timeout: int = 300

    def command(
        self, prompt: str, images: list[Path], cwd: Path | None = None, web: bool = False
    ) -> tuple[list[str], str | None]:
        """(argv, stdin). Image paths are relative to cwd, the folder the call runs in. With
        web=True the model may search the web but gets no shell or file-writing tools."""
        model = self.model or DEFAULT_MODELS.get(self.name)
        if web and self.name not in WEB_BACKENDS:
            raise LLMError(f"{self.name} has no web search set up")
        if self.name == "copilot":
            exe = shutil.which("copilot")
            if not exe:
                raise LLMError("'copilot' CLI not found on PATH")
            cmd = [exe, "-s", "--no-ask-user", "--no-custom-instructions", "--available-tools="]
            for img in images:
                cmd += ["--attachment", str(img)]
            return cmd + (["--model", model] if model else []), prompt
        if self.name == "gemini":
            exe = _find_agy()
            if not exe:
                raise LLMError("'agy' (Antigravity CLI for Gemini) not found")
            if images:  # agy attaches files named with @ in the prompt
                prompt = " ".join(f"@{img}" for img in images) + "\n\n" + prompt
            if len(prompt) > ARGV_PROMPT_LIMIT:
                raise LLMError(f"prompt too long for agy ({len(prompt)} chars)")
            cmd = [exe, "--print-timeout", f"{self.timeout}s", "-p", prompt]
            if web:  # plan mode can search but can't edit files or run commands
                cmd[1:1] = ["--mode", "plan"]
            return ([exe, "--model", model] + cmd[1:] if model else cmd), None
        if self.name == "claude":
            exe = shutil.which("claude")
            if not exe:
                raise LLMError("'claude' CLI not found on PATH")
            cmd = [exe, "-p", "--output-format", "text", "--no-session-persistence"]
            if images:
                base = cwd or Path.cwd()
                cmd += ["--tools", "Read", "--allowedTools", "Read", "--add-dir", str(base)]
                listed = "\n".join(f"- {base / img}" for img in images)
                prompt = f"First read these image files with the Read tool:\n{listed}\n\n{prompt}"
            elif web:
                cmd += ["--tools", CLAUDE_WEB_TOOLS, "--allowedTools", CLAUDE_WEB_TOOLS]
            else:
                cmd += ["--tools", ""]
            return cmd + (["--model", model] if model else []), prompt
        raise LLMError(f"unknown LLM backend '{self.name}'")

    def run(self, prompt: str, images: list[Path] | None = None, web: bool = False) -> str:
        images = list(images or [])
        with tempfile.TemporaryDirectory(prefix="outfit-") as tmp:
            # Copy images to simple names so no CLI trips over spaces or odd characters.
            local = []
            for n, img in enumerate(images, 1):
                dest = Path(tmp) / f"image{n}{img.suffix.lower()}"
                shutil.copyfile(img, dest)
                local.append(Path(dest.name))
            cmd, stdin = self.command(prompt, local, Path(tmp), web=web)
            try:
                code, stdout, stderr = run_command(cmd, stdin, self.timeout, tmp)
            except subprocess.TimeoutExpired as e:
                raise LLMError(f"{self.name} timed out after {self.timeout}s") from e
            except OSError as e:
                raise LLMError(f"{self.name} could not start: {e}") from e
        if code != 0:
            err = (stderr.strip() or stdout.strip())[:300]
            raise LLMError(f"{self.name} exited {code}: {err}")
        out = stdout.strip()
        if not out:
            raise LLMError(f"{self.name} returned nothing")
        if re.search(r"exceeded your (monthly )?quota", out, re.I):
            raise LLMError(f"{self.name}: {out[:200]}")
        return out


@dataclass
class Chain:
    """Try backends in order until one returns parseable JSON."""

    backends: list[Backend]
    calls: dict[str, int] = field(default_factory=dict)
    last_backend: str = ""

    @classmethod
    def parse(cls, spec: str) -> Chain:
        """'copilot,gemini:gemini-3.8-flash-high,claude' -> Chain."""
        backends = []
        for part in (p.strip() for p in spec.split(",") if p.strip()):
            name, _, model = part.partition(":")
            if name not in BACKENDS:
                raise LLMError(f"unknown LLM '{name}' (choose from {', '.join(BACKENDS)})")
            backends.append(Backend(name, model or None))
        if not backends:
            raise LLMError("no LLM backends configured (set OUTFIT_LLM)")
        return cls(backends)

    def ask_json(self, prompt: str, images: list[Path] | None = None, web: bool = False):
        backends = [b for b in self.backends if not web or b.name in WEB_BACKENDS]
        if not backends:
            raise LLMError(f"web search needs one of: {', '.join(WEB_BACKENDS)} (see OUTFIT_LLM)")
        errors = []
        for b in backends:
            self.calls[b.name] = self.calls.get(b.name, 0) + 1
            try:
                result = extract_json(b.run(prompt, images, web=web))
            except LLMError as e:
                errors.append(f"{b.name}: {e}")
                continue
            self.last_backend = b.name
            return result
        raise LLMError("all LLM backends failed: " + " | ".join(errors))


def extract_json(text: str):
    """The JSON in model output, tolerating prose, brackets in prose and code fences: the
    first object that parses (fenced blocks first), else the first array."""
    decoder = json.JSONDecoder()
    candidates = [m.group(1) for m in re.finditer(r"```[\w-]*\s*(.+?)```", text, re.S)] + [text]
    first_list = None
    for cand in candidates:
        for m in re.finditer(r"[\[{]", cand):
            try:
                obj, _ = decoder.raw_decode(cand[m.start() :])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
            if first_list is None and isinstance(obj, list):
                first_list = obj
    if first_list is not None:
        return first_list
    raise LLMError(f"no JSON in model output: {text[:200]!r}")


def check_images(paths: list[Path]) -> list[Path]:
    """Existing image files the CLIs can read, or a clear error."""
    checked = []
    for p in paths:
        if not p.is_file():
            raise LLMError(f"no such file: {p}")
        suffix = p.suffix.lower()
        if suffix in (".heic", ".heif"):
            raise LLMError(
                f"{p.name} is HEIC; export it as JPEG first (iPhone: Settings > Camera > "
                "Formats > Most Compatible, or share the photo as JPEG)"
            )
        if suffix not in IMAGE_TYPES:
            raise LLMError(f"{p.name}: use a .jpg, .png, .webp or .gif image")
        checked.append(p)
    return checked
