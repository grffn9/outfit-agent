"""Encryption at rest, key masking, and log redaction for `outfit web`.

Secrets are encrypted with AES-256-GCM using a 256-bit key derived via HKDF-SHA256 from
`APP_SECRET_KEY` (with a domain-separated salt/info so it is independent of CSRF signing).
Associated data (`context`) binds each ciphertext to its owner and purpose so a ciphertext
cannot be moved to another user or context.
"""

from __future__ import annotations

import base64
import logging
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TOKEN_PREFIX = "v1:"
NONCE_BYTES = 12
MASK_MIN_REVEAL = 14
MASK_SOLID = "••••••••"
_PROVIDER_TOKEN = re.compile(r"(?:sk-|gho_|ghu_|github_pat_|AIza)[A-Za-z0-9_-]+")


class SecretError(RuntimeError):
    """Raised when an encrypted secret cannot be decoded or fails authentication."""


class SecretBox:
    """Authenticated encryption for per-user secrets stored at rest."""

    def __init__(self, master_secret: str | bytes):
        raw = master_secret.encode("utf-8") if isinstance(master_secret, str) else master_secret
        if not raw:
            raise ValueError("SecretBox needs a non-empty secret key")
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"outfit-agent:secrets:v1",
            info=b"aes-256-gcm",
        ).derive(raw)
        self._aead = AESGCM(derived)

    def __repr__(self) -> str:
        return "SecretBox(<redacted>)"

    def encrypt(self, plaintext: str, *, context: str = "") -> str:
        if not isinstance(plaintext, str):
            raise TypeError("plaintext must be a str")
        nonce = os.urandom(NONCE_BYTES)
        ct = self._aead.encrypt(nonce, plaintext.encode("utf-8"), context.encode("utf-8"))
        encoded = base64.urlsafe_b64encode(nonce + ct).rstrip(b"=").decode("ascii")
        return f"{TOKEN_PREFIX}{encoded}"

    def decrypt(self, token: str, *, context: str = "") -> str:
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
            raise SecretError("invalid encrypted secret format")
        payload = token[len(TOKEN_PREFIX) :]
        pad = "=" * (-len(payload) % 4)
        try:
            raw = base64.urlsafe_b64decode((payload + pad).encode("ascii"))
        except (ValueError, UnicodeEncodeError) as e:
            raise SecretError("invalid encrypted secret encoding") from e
        if len(raw) <= NONCE_BYTES:
            raise SecretError("encrypted secret is truncated")
        nonce, ct = raw[:NONCE_BYTES], raw[NONCE_BYTES:]
        try:
            plain = self._aead.decrypt(nonce, ct, context.encode("utf-8"))
        except InvalidTag:
            raise SecretError("could not authenticate encrypted secret") from None
        try:
            return plain.decode("utf-8")
        except UnicodeDecodeError:
            raise SecretError("encrypted secret is not valid UTF-8") from None


def mask_secret(value: str) -> str:
    """Return a masked display string that never exposes the full secret.

    Short secrets (< 14 chars) are completely hidden so no characters leak.
    Longer secrets keep only the first 4 and last 4 characters with bullets in between.
    """
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) < MASK_MIN_REVEAL:
        return MASK_SOLID
    return f"{text[:4]}••••{text[-4:]}"


def redact_text(text: str, secrets_to_hide: Iterable[str]) -> str:
    """Replace any non-empty secret values in `text` with `[REDACTED]`."""
    out = text
    for secret in secrets_to_hide:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    return out


class SecretRedactingFilter(logging.Filter):
    """Redact provider tokens and any credential in use by the current request."""

    def __init__(self, app_secret: str = "") -> None:
        super().__init__()
        defaults = (app_secret,) if app_secret else ()
        self._active: ContextVar[tuple[str, ...]] = ContextVar(
            "active_log_secrets", default=defaults
        )

    @contextmanager
    def protect(self, *secrets: str) -> Iterator[None]:
        token = self._active.set(self._active.get() + tuple(s for s in secrets if s))
        try:
            yield
        finally:
            self._active.reset(token)

    def filter(self, record: logging.LogRecord) -> bool:
        def scrub(text: str) -> str:
            return _PROVIDER_TOKEN.sub("[REDACTED]", redact_text(text, self._active.get()))

        record.msg = scrub(record.getMessage())
        record.args = ()
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = scrub(record.stack_info)
        return True
