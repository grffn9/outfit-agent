"""Tiny HTTP helpers on the standard library, with retries.

Calendar feed URLs and ntfy topics are secrets, so errors name only the host.
"""

from __future__ import annotations

import http.client
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import truststore

# Verify TLS with the OS trust store (Windows/macOS/Linux) instead of Python's bundled copy.
# Passed to each request rather than injected into the ssl module: truststore's context is
# client-only, and `outfit serve` needs a standard one to serve HTTPS.
TLS = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

USER_AGENT = "outfit-agent/0.1 (personal CLI)"
TIMEOUT = 20


class FetchError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return the redirect response to the caller without issuing a second request."""

    def redirect_request(self, *args, **kwargs):
        return None


NO_REDIRECT_OPENER = urllib.request.build_opener(
    NoRedirect, urllib.request.HTTPSHandler(context=TLS)
)


def request(
    url: str,
    data: bytes | None = None,
    headers: dict | None = None,
    method: str | None = None,
    retries: int = 3,
    timeout: int = TIMEOUT,
) -> bytes:
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    last = ""
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout, context=TLS) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise FetchError(f"HTTP {e.code} from {_host(url)}") from None
        except http.client.InvalidURL:  # an HTTPException, but retrying can't fix it
            raise FetchError(f"not a valid URL (host: {_host(url)})") from None
        except urllib.error.URLError as e:
            last = str(e.reason)
        except (OSError, http.client.HTTPException) as e:
            last = type(e).__name__  # e.g. IncompleteRead: a dropped download
        except ValueError:  # after OSError: a certificate error is both
            raise FetchError(f"not a valid URL (host: {_host(url)})") from None
        if attempt < retries - 1:
            time.sleep(2 * (attempt + 1))
    raise FetchError(f"could not reach {_host(url)}: {last}")


def get_json(url: str, params: dict | None = None):
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params)}"
    try:
        return json.loads(request(url, headers={"Accept": "application/json"}))
    except ValueError:  # not JSON, or not even text
        raise FetchError(f"{_host(url)} sent something that isn't JSON") from None


def get_text(url: str) -> str:
    return request(url).decode("utf-8", errors="replace")


def _host(url: str) -> str:
    """Only the host name: never the path, query, or user:password part of the URL."""
    try:
        return urllib.parse.urlsplit(url).hostname or "unknown host"
    except ValueError:
        return "unknown host"
