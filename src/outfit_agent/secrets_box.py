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
from collections.abc import Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TOKEN_PREFIX = "v1:"
NONCE_BYTES = 12
MASK_MIN_REVEAL = 14
MASK_SOLID = "••••••••"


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
    """Logging filter that scrubs registered secrets from log messages and args."""

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()

    def add(self, secret: str) -> None:
        if secret and len(secret) >= 4:
            self._secrets.add(secret)

    def remove(self, secret: str) -> None:
        self._secrets.discard(secret)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg, self._secrets)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_text(a, self._secrets) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: redact_text(v, self._secrets) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True
