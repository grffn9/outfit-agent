"""CSRF protection for `outfit web`: every POST/PUT/PATCH/DELETE needs both checks to pass.

1. Same origin: the `Origin` header (or, when a browser leaves it out, `Referer`) must be this
   site. A request with neither is refused.
2. A token: a hidden `csrf_token` form field or an `X-CSRF-Token` header holding a value this
   server signed with `APP_SECRET_KEY` for the same verified identity, less than 12 hours ago.

Runs inside the Access gate, so the identity it binds tokens to is already verified.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from starlette.requests import ClientDisconnect, Request

from .access import ASGIApp, Identity, Receive, Scope, Send, header_value, send_forbidden

log = logging.getLogger("outfit_agent.csrf")

FIELD = "csrf_token"
HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
TOKEN_SECONDS = 12 * 3600
MAX_ISSUED_DIGITS = 12  # seconds since 1970, with room to spare
MAX_BODY = 32 * 1024 * 1024
DEFAULT_PORTS = {"http": "80", "https": "443"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class CSRFTokens:
    """Stateless tokens: `<issued>.<nonce>.<mac>`, the mac covering the identity too, so a
    token taken from one user's page is useless for another."""

    def __init__(
        self,
        secret: str | bytes,
        max_age: int = TOKEN_SECONDS,
        clock: Callable[[], float] = time.time,
    ):
        raw = secret.encode("utf-8") if isinstance(secret, str) else secret
        if not raw:
            raise ValueError("CSRF tokens need a secret key")
        # A key of its own, so tokens can't be confused with anything else APP_SECRET_KEY signs.
        self._key = hmac.new(raw, b"outfit-agent csrf v1", hashlib.sha256).digest()
        self._max_age = max_age
        self._clock = clock

    def _mac(self, identity: Identity, issued: str, nonce: str) -> str:
        msg = f"{identity.key}|{issued}|{nonce}".encode()
        return _b64(hmac.new(self._key, msg, hashlib.sha256).digest())

    def issue(self, identity: Identity) -> str:
        issued = str(int(self._clock()))
        nonce = _b64(secrets.token_bytes(16))
        return f"{issued}.{nonce}.{self._mac(identity, issued, nonce)}"

    def valid(self, token: str | None, identity: Identity) -> bool:
        token = (token or "").strip()
        parts = token.split(".")
        if not token.isascii() or len(parts) != 3:
            return False
        issued, nonce, mac = parts
        if not issued.isdigit() or len(issued) > MAX_ISSUED_DIGITS:
            return False
        age = self._clock() - int(issued)
        if age < -60 or age > self._max_age:
            return False
        return hmac.compare_digest(mac, self._mac(identity, issued, nonce))


def _origin(url: str) -> str | None:
    """`scheme://host[:port]`, lower-case, default port dropped; None if it isn't a web URL."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in DEFAULT_PORTS or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    if port is not None and str(port) != DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def site_origin(scope: Scope) -> str | None:
    """This site's origin as the browser sees it: the Host header plus the scheme, taken from
    `X-Forwarded-Proto` when a proxy (cloudflared) ends TLS in front of the app."""
    host = header_value(scope, b"host")
    if not host:
        return None
    proto = (header_value(scope, b"x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = proto if proto in DEFAULT_PORTS else str(scope.get("scheme") or "http")
    return _origin(f"{scheme}://{host.strip()}")


def same_origin(scope: Scope) -> bool:
    expected = site_origin(scope)
    if expected is None:
        return False
    origin = header_value(scope, b"origin")
    if origin is not None and origin.strip():
        return _origin(origin) == expected  # "null" (sandboxed frames) never matches
    referer = header_value(scope, b"referer")
    if referer:
        return _origin(referer) == expected
    return False


class CSRFGuard:
    """ASGI middleware refusing state-changing requests that fail the origin or token check.

    The body is always read here, up to `max_body` (413 beyond it), to find a form token when
    there is no header token, then handed on unchanged. A body cut off by a dropped connection is
    never handed on: half a form would otherwise be saved as if it were the whole one."""

    def __init__(self, app: ASGIApp, tokens: CSRFTokens, max_body: int = MAX_BODY):
        self.app = app
        self.tokens = tokens
        self.max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("method", "GET").upper() in SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        identity = (scope.get("state") or {}).get("identity")
        if not isinstance(identity, Identity):
            await self._refuse(scope, send, "no_identity")
            return
        if not same_origin(scope):
            await self._refuse(scope, send, "cross_origin")
            return

        # The body is capped however the token arrives, so a valid header token can't be used
        # to stream an unbounded body past this guard.
        try:
            body = await self._read_body(receive)
        except ClientDisconnect:  # nobody is left to answer
            log.info("Dropped %s %s: client disconnected", scope.get("method"), scope["path"])
            return
        if body is None:
            await self._refuse(scope, send, "body_too_large", status=413)
            return
        replay = _replayer(body, receive)
        token = header_value(scope, HEADER.encode())
        if not token:
            token = await _form_token(scope, body)
        if not self.tokens.valid(token, identity):
            await self._refuse(scope, send, "bad_token" if token else "missing_token")
            return
        await self.app(scope, replay, send)

    async def _read_body(self, receive: Receive) -> bytes | None:
        """The whole body, or None if it is over `max_body`. Raises ClientDisconnect if the
        connection drops before the last chunk."""
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise ClientDisconnect
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_body:
                return None
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        return b"".join(chunks)

    async def _refuse(self, scope: Scope, send: Send, category: str, status: int = 403) -> None:
        log.warning("CSRF check failed (%s): %s %s", category, scope.get("method"), scope["path"])
        if status == 403:
            await send_forbidden(send)
            return
        body = b"Request too large"
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _replayer(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def replay() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


async def _form_token(scope: Scope, body: bytes) -> str | None:
    ctype = (header_value(scope, b"content-type") or "").lower()
    if not ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        return None
    request = Request(scope, _replayer(body, _no_more))
    try:
        form = await request.form()
    except Exception:  # malformed form: no token
        return None
    try:
        value = form.get(FIELD)
        return value if isinstance(value, str) else None
    finally:
        await form.close()


async def _no_more() -> dict[str, Any]:
    return {"type": "http.disconnect"}
