from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from outfit_agent.db import Closet

FIXTURES = Path(__file__).parent / "fixtures"


def _is_setting(key: str) -> bool:
    return key.startswith("OUTFIT_") or key in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "SHARED_AI_URL",
        "SHARED_AI_TOKEN",
    )


@pytest.fixture(autouse=True, scope="session")
def fast_sqlite():
    """Skip SQLite's crash-safety disk work in tests: keep the rollback journal in memory and
    never fsync. By default every commit creates, flushes and deletes a `-journal` file, which
    took about 27 ms per commit on the Windows CI runner (0.06 ms without) and made the suite
    take over three minutes there (#27). Locking, transactions and rollback behave the same;
    only surviving a crash or power cut is lost, which no test checks."""
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        try:
            conn.execute("PRAGMA journal_mode = MEMORY")
            conn.execute("PRAGMA synchronous = OFF")
        except sqlite3.Error:
            pass  # e.g. not a database: let the code under test meet the error as it would
        return conn

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sqlite3, "connect", connect)
        yield


@pytest.fixture(autouse=True)
def clean_env():
    """Commands load .env into os.environ (and --home sets OUTFIT_HOME); start every test
    without OUTFIT_* settings or real API keys and put the originals back afterwards."""
    saved = {k: v for k, v in os.environ.items() if _is_setting(k)}
    for key in saved:
        del os.environ[key]
    yield
    for key in [k for k in os.environ if _is_setting(k)]:
        del os.environ[key]
    os.environ.update(saved)


CLOSET = [
    {"name": "White oxford shirt", "category": "top", "kind": "button-down", "colors": ["white"],
     "warmth": 2, "formality": 3},
    {"name": "Grey crew tee", "category": "top", "kind": "t-shirt", "colors": ["grey"],
     "warmth": 1, "formality": 2},
    {"name": "Navy henley", "category": "top", "kind": "henley", "colors": ["navy"],
     "warmth": 2, "formality": 2},
    {"name": "Black running tee", "category": "top", "kind": "athletic tee", "warmth": 1,
     "formality": 1},
    {"name": "Green merino sweater", "category": "layer", "kind": "sweater", "warmth": 3,
     "formality": 3, "notes": "runs a bit large"},
    {"name": "Grey hoodie", "category": "layer", "kind": "hoodie", "warmth": 3, "formality": 1},
    {"name": "Navy rain shell", "category": "outerwear", "kind": "rain jacket", "warmth": 2,
     "formality": 2, "waterproof": True},
    {"name": "Black puffer", "category": "outerwear", "kind": "puffer jacket", "warmth": 5,
     "formality": 2},
    {"name": "Dark jeans", "category": "bottom", "kind": "jeans", "warmth": 2, "formality": 2},
    {"name": "Khaki chinos", "category": "bottom", "kind": "chinos", "warmth": 2, "formality": 3},
    {"name": "Running shorts", "category": "bottom", "kind": "athletic shorts", "warmth": 1,
     "formality": 1},
    {"name": "White sneakers", "category": "shoes", "kind": "sneakers", "warmth": 2,
     "formality": 2},
    {"name": "Leather boots", "category": "shoes", "kind": "boots", "warmth": 3, "formality": 3,
     "waterproof": True},
    {"name": "Wool beanie", "category": "accessory", "kind": "hat", "warmth": 4, "formality": 2},
]  # fmt: skip


@pytest.fixture
def closet(tmp_path) -> Closet:
    c = Closet(tmp_path / "closet.db")
    yield c
    c.close()


@pytest.fixture
def stocked(closet) -> Closet:
    for fields in CLOSET:
        closet.add(fields)
    return closet


@pytest.fixture
def run_together(monkeypatch):
    """Run writers at once, one thread each, and return their results or errors. Each is held
    just after it first reads an item or picks an ID until the others have done so too, or until
    it's clear they are waiting for their turn."""

    def run(*writers: Callable[[], object]) -> list[object]:
        all_read = threading.Barrier(len(writers))

        def hold_after(read):
            def held(self, key):
                value = read(self, key)
                try:
                    all_read.wait(timeout=1)
                except threading.BrokenBarrierError:
                    pass
                return value

            return held

        with monkeypatch.context() as patch:
            patch.setattr(Closet, "get", hold_after(Closet.get))
            patch.setattr(Closet, "next_id", hold_after(Closet.next_id))
            with ThreadPoolExecutor(len(writers)) as pool:
                futures = [pool.submit(writer) for writer in writers]
        return [f.exception() or f.result() for f in futures]

    return run


def hourly(
    day: date,
    temp: float,
    feels: float | None = None,
    chance: int = 0,
    precip: float = 0.0,
    code: int = 3,
    snow: float = 0.0,
    uv: float = 1.0,
) -> dict:
    """A one-day Open-Meteo hourly response with the same values every hour."""
    feels = temp if feels is None else feels
    times = [f"{day.isoformat()}T{h:02d}:00" for h in range(24)]
    return {
        "timezone": "America/New_York",
        "hourly": {
            "time": times,
            "temperature_2m": [temp] * 24,
            "apparent_temperature": [feels] * 24,
            "precipitation_probability": [chance] * 24,
            "precipitation": [precip] * 24,
            "snowfall": [snow] * 24,
            "weather_code": [code] * 24,
            "wind_speed_10m": [8.0] * 24,
            "uv_index": [uv] * 24,
        },
    }


class FakeChain:
    """Stands in for llm.Chain: returns scripted answers in order and records prompts."""

    def __init__(self, *answers, name: str = "fake"):
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.images: list = []
        self.web: list[bool] = []
        self.domains: list[tuple[str, ...]] = []
        self.last_backend = name

    def ask_json(self, prompt: str, images=None, web: bool = False, domains=()):
        self.prompts.append(prompt)
        self.images.append(images)
        self.web.append(web)
        self.domains.append(tuple(domains))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def make_certificate(folder, name="localhost"):
    """A self-signed certificate and key for `name`, written as PEM files."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / "cert.pem", folder / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path
