"""AI keys from a person's own AI profile, for `outfit web`.

A self-hoster can run a small service where each person saves their AI keys once for several
apps. With `AI_PROFILE_URL` and `AI_PROFILE_TOKEN` set, this client asks it for the keys of the
signed-in person, and `UserStorage.credentials` adds them after the keys saved in this app.

Answers are kept in memory only: used as they are for a minute, then kept only to get through an
outage, for at most 10 minutes. Logs never name a key, the token or a person.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import Future
from http.client import HTTPException

from . import http
from .access import normalize
from .web_ai import PLANS, PLANS_ENV, PLANS_KEY, UserCredential

log = logging.getLogger("outfit_agent.web_profile")

TIMEOUT = 3
FRESH = 60.0  # seconds an answer is used without asking again
STALE = 600.0  # seconds an answer may stand in while the service can't be reached
MAX_REPLY = 256 * 1024
_KEY = re.compile(r"[\x21-\x7e]{1,4096}")  # anything else can't go in a request header

ProfilePost = Callable[[str, bytes, dict[str, str], int], tuple[int, bytes]]


class ProfileUnreachableError(RuntimeError):
    """The profile service gave no usable answer, which is not the same as having no keys."""


def default_post(url: str, data: bytes, headers: dict[str, str], timeout: int) -> tuple[int, bytes]:
    """One POST that never follows a redirect and gives up after `timeout` seconds in all."""
    answer: Future[tuple[int, bytes]] = Future()

    def run() -> None:
        try:
            answer.set_result(_send(url, data, headers, timeout))
        except Exception as e:
            answer.set_exception(e)

    # urllib's timeout covers each socket read, not the name lookup or a reply that trickles in,
    # and a page may be waiting.
    threading.Thread(target=run, name="ai-profile", daemon=True).start()
    try:
        return answer.result(timeout)
    except TimeoutError:
        raise http.FetchError("TimeoutError") from None


def _send(url: str, data: bytes, headers: dict[str, str], timeout: int) -> tuple[int, bytes]:
    """Plain http is fine on a private network."""
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with http.NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read(MAX_REPLY)
    except urllib.error.HTTPError as e:
        e.close()
        return int(e.code), b""
    except urllib.error.URLError as e:
        raise http.FetchError(type(e.reason).__name__) from None
    except (ValueError, OSError, HTTPException) as e:
        raise http.FetchError(type(e).__name__) from None


def _parse(body: bytes) -> tuple[UserCredential, ...]:
    """The reply's usable connections in its order (preferred first), one per provider."""
    doc = json.loads(body)
    if not isinstance(doc, dict) or not isinstance(doc.get("connections"), list):
        raise ValueError("unexpected reply")
    found: dict[str, UserCredential] = {}
    for entry in doc["connections"]:
        if not isinstance(entry, dict):
            continue
        provider, key = entry.get("provider"), entry.get("key")
        if not (isinstance(provider, str) and isinstance(key, str) and _KEY.fullmatch(key)):
            continue
        # The server owner's plans token: nothing else passes for one.
        if provider == PLANS and not (entry.get("env") == PLANS_ENV and PLANS_KEY.fullmatch(key)):
            continue
        found.setdefault(provider, UserCredential(provider, "", key))
    return tuple(found.values())


class ProfileClient:
    """Asks the profile service for one person's keys at a time. Shared by every request."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        post: ProfilePost | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._url = f"{url.rstrip('/')}/v1/ai"
        self._token = token
        self._post = post or default_post
        self._clock = clock
        self._lock = threading.Lock()
        self._copies: dict[str, tuple[float, tuple[UserCredential, ...]]] = {}

    def keys(self, email: str) -> list[UserCredential]:
        """The person's profile keys, preferred first; empty when they have none. Raises only
        ProfileUnreachableError, when there is neither an answer nor a recent copy."""
        who = normalize(email)
        now = self._clock()
        with self._lock:
            # Nobody's keys stay in memory longer than they could be used.
            self._copies = {k: c for k, c in self._copies.items() if now - c[0] <= STALE}
            copy = self._copies.get(who)
        if copy is not None and now - copy[0] <= FRESH:
            return list(copy[1])
        try:
            found = self._fetch(who)
        except Exception as e:  # whatever the service sends must never stop a page or a pick
            reason = str(e) if isinstance(e, http.FetchError) else type(e).__name__
            log.warning("AI profile service gave no usable answer (%s)", reason)
            if copy is None:
                raise ProfileUnreachableError("AI profile unreachable") from None
            return list(copy[1])
        with self._lock:
            self._copies[who] = (now, found)
        return list(found)

    def _fetch(self, email: str) -> tuple[UserCredential, ...]:
        status, body = self._post(
            self._url,
            json.dumps({"email": email}).encode("utf-8"),
            {"Content-Type": "application/json", "Authorization": f"Bearer {self._token}"},
            TIMEOUT,
        )
        if status != 200:
            raise http.FetchError(f"HTTP {status}")
        return _parse(body)
