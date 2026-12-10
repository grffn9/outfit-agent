"""Shared fixtures and helpers for Outfit Agent Charter end-to-end acceptance tests."""

from __future__ import annotations

import base64
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from .browser import BrowserSession
from .jwt_helpers import RSAKeyPair, service_claims, sign_rs256, user_claims
from .mock_internet import MockInternetServer, write_sitecustomize

REPO_ROOT = Path(__file__).resolve().parents[1]
TEAM_DOMAIN = "https://testteam.cloudflareaccess.com"
ACCESS_AUD = "test-access-aud-12345"
ALICE_EMAIL = "alice@example.com"
BOB_EMAIL = "bob@example.com"
SERVICE_TOKEN_NAME = "ci-health-probe"
FERNET_SECRET_KEY = base64.urlsafe_b64encode(b"acceptance-secret-key-32-bytes!!").decode("ascii")


def _png_1x1() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    raw_scanline = zlib.compress(b"\x00\x1e\x3a\x5f")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", raw_scanline)
        + chunk(b"IEND", b"")
    )


# Minimal valid 1x1 baseline JPEG, 1x1 PNG, 1x1 lossless VP8L WebP, and ISO-BMFF HEIC header.
JPEG_BYTES = bytes.fromhex(
    "ffd8ffe000104a46494600010101004800480000ffdb004300"
    "0302020302020303030304030304050805050404050a070706"
    "080c0a0c0c0b0a0b0b0d0e12100d0e110e0b0b101610111314"
    "1515150c0f171816141812141514ffc0000b08000100010101"
    "1100ffc40014000100000000000000000000000000000009ff"
    "c40014100100000000000000000000000000000000ffda0008"
    "010100003f00d2cf20ffd9"
)
PNG_BYTES = _png_1x1()
WEBP_BYTES = (
    b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00/\x00\x00\x00"
    b"\x10\x07\x10\x11\x11\x88\x88\xfe\x07\x00"
)
HEIC_BYTES = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def stable_timezone() -> str:
    """Pick an IANA timezone whose current local hour is safely mid-day (03:00..20:00)."""
    now_utc = datetime.now(UTC)
    for tz_name in ("America/New_York", "Europe/London", "Asia/Tokyo", "Pacific/Honolulu"):
        hour = now_utc.astimezone(ZoneInfo(tz_name)).hour
        if 3 <= hour <= 20:
            return tz_name
    return "UTC"


def env_example_placeholders() -> set[str]:
    path = REPO_ROOT / ".env.example"
    if not path.is_file():
        return set()
    names: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip().lstrip("#").strip()
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            if re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", key):
                names.add(key)
    return names


def disk_contains_plaintext(folder: Path, secret: str) -> bool:
    """True if `secret` appears in raw bytes of any file under `folder`."""
    if not folder.exists():
        return False
    needle_utf8 = secret.encode("utf-8")
    for path in folder.rglob("*"):
        if path.is_file():
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if needle_utf8 in data:
                return True
    return False


@dataclass
class RunningWebApp:
    port: int
    base_url: str
    data_dir: Path
    process: subprocess.Popen[str]
    _log_lines: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def logs(self) -> str:
        with self._lock:
            return "".join(self._log_lines)

    def clear_logs(self) -> None:
        with self._lock:
            self._log_lines.clear()

    def session(self, token: str | None = None) -> BrowserSession:
        return BrowserSession(self.base_url, access_jwt=token)

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)


def _base_subprocess_env(
    *,
    shim_dir: Path,
    mock_port: int,
    data_dir: Path,
    port: int,
    extra_env: dict[str, str | None] | None = None,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("OUTFIT_", "CF_ACCESS_", "APP_", "GOOGLE_", "MICROSOFT_"))
        and k
        not in (
            "ALLOWED_EMAILS",
            "ALLOWED_SERVICE_TOKENS",
            "DEV_AUTH_EMAIL",
            "TUNNEL_TOKEN",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "GEMINI_API_KEY",
        )
    }
    py_paths = [str(shim_dir), str(REPO_ROOT)]
    if env.get("PYTHONPATH"):
        py_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(py_paths)
    env["PYTHONUNBUFFERED"] = "1"
    env["OUTFIT_ACCEPTANCE_MOCK_PORT"] = str(mock_port)

    # Operator settings in an isolated temp folder so user `data/` and `.env` are untouched.
    home_dir = data_dir.parent / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    env["OUTFIT_HOME"] = str(home_dir)
    env["OUTFIT_DATA"] = str(data_dir / "cli")
    env["OUTFIT_WEB_DATA"] = str(data_dir)
    env["DATA_DIR"] = str(data_dir)
    env["APP_ENV"] = "production"
    env["APP_HOST"] = "127.0.0.1"
    env["APP_PORT"] = str(port)
    env["PORT"] = str(port)
    env["APP_SECRET_KEY"] = FERNET_SECRET_KEY
    env["ENCRYPTION_KEY"] = FERNET_SECRET_KEY
    env["SECRET_KEY"] = FERNET_SECRET_KEY
    env["CF_ACCESS_TEAM_DOMAIN"] = TEAM_DOMAIN
    env["CF_ACCESS_AUD"] = ACCESS_AUD
    env["ALLOWED_EMAILS"] = f"  {ALICE_EMAIL.upper()} , {BOB_EMAIL}  "
    env["ALLOWED_SERVICE_TOKENS"] = f" {SERVICE_TOKEN_NAME} "
    env["GOOGLE_CLIENT_ID"] = "mock-google-client-id"
    env["GOOGLE_CLIENT_SECRET"] = "mock-google-client-secret"
    env["MICROSOFT_CLIENT_ID"] = "mock-microsoft-client-id"
    env["MICROSOFT_CLIENT_SECRET"] = "mock-microsoft-client-secret"

    for placeholder in env_example_placeholders():
        if placeholder not in env and ("SECRET" in placeholder or "ENCRYPT" in placeholder):
            env[placeholder] = FERNET_SECRET_KEY

    for key, val in (extra_env or {}).items():
        if val is None:
            env.pop(key, None)
        else:
            env[key] = val
    return env


def _web_command(port: int) -> list[str]:
    return [
        sys.executable,
        "-m",
        "outfit_agent.cli",
        "web",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]


def launch_web_app(
    *,
    shim_dir: Path,
    mock_port: int,
    data_dir: Path,
    extra_env: dict[str, str | None] | None = None,
    startup_timeout: float = 12.0,
) -> RunningWebApp:
    port = free_port()
    data_dir.mkdir(parents=True, exist_ok=True)
    env = _base_subprocess_env(
        shim_dir=shim_dir,
        mock_port=mock_port,
        data_dir=data_dir,
        port=port,
        extra_env=extra_env,
    )

    # Check if `outfit web` accepts `--host`/`--port` or reads `APP_HOST`/`APP_PORT` only.
    probe = subprocess.run(
        [sys.executable, "-m", "outfit_agent.cli", "web", "--help"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if probe.returncode != 0:
        raise AssertionError(
            f"`outfit web` command is not available yet (exit {probe.returncode}): "
            f"{(probe.stderr or probe.stdout).strip()}"
        )
    help_text = probe.stdout + probe.stderr
    cmd = [sys.executable, "-m", "outfit_agent.cli", "web"]
    if "--host" in help_text:
        cmd += ["--host", "127.0.0.1"]
    if "--port" in help_text:
        cmd += ["--port", str(port)]

    proc = subprocess.Popen(
        cmd,
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    app = RunningWebApp(
        port=port,
        base_url=f"http://127.0.0.1:{port}",
        data_dir=data_dir,
        process=proc,
    )

    def _drain() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            with app._lock:
                app._log_lines.append(line)

    threading.Thread(target=_drain, daemon=True).start()

    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            time.sleep(0.05)
            raise AssertionError(
                f"Web server exited during startup with code {proc.returncode}:\n{app.logs}"
            )
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return app
        time.sleep(0.1)

    app.stop()
    raise AssertionError(f"Timed out waiting for web server on port {port}:\n{app.logs}")


def run_web_expecting_exit(
    *,
    shim_dir: Path,
    mock_port: int,
    data_dir: Path,
    extra_env: dict[str, str | None],
    timeout: float = 8.0,
) -> tuple[int, str]:
    port = free_port()
    data_dir.mkdir(parents=True, exist_ok=True)
    env = _base_subprocess_env(
        shim_dir=shim_dir,
        mock_port=mock_port,
        data_dir=data_dir,
        port=port,
        extra_env=extra_env,
    )
    probe = subprocess.run(
        [sys.executable, "-m", "outfit_agent.cli", "web", "--help"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if probe.returncode != 0:
        raise AssertionError(
            f"`outfit web` command is not available yet (exit {probe.returncode}): "
            f"{(probe.stderr or probe.stdout).strip()}"
        )
    proc = subprocess.Popen(
        [sys.executable, "-m", "outfit_agent.cli", "web"],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate(timeout=5)
        raise AssertionError(
            f"Expected `outfit web` to fail startup, but it stayed running:\n{out}"
        ) from None


@pytest.fixture
def rsa_key() -> RSAKeyPair:
    return RSAKeyPair.generate(kid="key-1")


@pytest.fixture
def mock_internet(rsa_key: RSAKeyPair) -> Iterator[MockInternetServer]:
    server = MockInternetServer(rsa_key)
    yield server
    server.close()


@pytest.fixture
def shim_dir(tmp_path: Path) -> Path:
    return write_sitecustomize(tmp_path / "_shim")


@pytest.fixture
def web_server(
    tmp_path: Path,
    shim_dir: Path,
    mock_internet: MockInternetServer,
) -> Iterator[RunningWebApp]:
    app = launch_web_app(
        shim_dir=shim_dir,
        mock_port=mock_internet.port,
        data_dir=tmp_path / "web-data",
    )
    try:
        yield app
    finally:
        app.stop()


@pytest.fixture
def alice_token(rsa_key: RSAKeyPair) -> str:
    return sign_rs256(
        rsa_key,
        user_claims(ALICE_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
    )


@pytest.fixture
def bob_token(rsa_key: RSAKeyPair) -> str:
    return sign_rs256(
        rsa_key,
        user_claims(BOB_EMAIL, issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
    )


@pytest.fixture
def service_token(rsa_key: RSAKeyPair) -> str:
    return sign_rs256(
        rsa_key,
        service_claims(SERVICE_TOKEN_NAME, issuer=TEAM_DOMAIN, aud=ACCESS_AUD),
    )


@pytest.fixture
def alice(web_server: RunningWebApp, alice_token: str) -> BrowserSession:
    return web_server.session(alice_token)


@pytest.fixture
def bob(web_server: RunningWebApp, bob_token: str) -> BrowserSession:
    return web_server.session(bob_token)
