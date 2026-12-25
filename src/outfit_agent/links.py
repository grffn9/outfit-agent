"""Check product links from a model before showing them.

A link is only fetched if it is an https product path on the store's own domain, and so is
every redirect it follows, so a bad answer can't point this tool at another host.
"""

from __future__ import annotations

import html
import http.client
import re
import urllib.error
import urllib.parse
import urllib.request

from .http import NO_REDIRECT_OPENER, USER_AGENT

LINK_TIMEOUT = 10
MAX_REDIRECTS = 5
MAX_BYTES = 512_000  # the page title is near the top
REDIRECTS = (301, 302, 303, 307, 308)
GONE = re.compile(
    r"not found|no longer available|page (is )?unavailable|\b404\b|discontinued|sold out", re.I
)
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.I | re.S)
_GENERIC = {"the", "and", "for", "with", "men", "mens", "women", "womens", "unisex", "new"}


def on_domain(url: str, domain: str) -> bool:
    """True for an https URL with a path, on `domain` or one of its subdomains."""
    if not domain or re.search(r"[\s\x00-\x1f\\]", url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password or port not in (None, 443):
        return False
    host = (parts.hostname or "").lower()
    return (host == domain or host.endswith(f".{domain}")) and bool(parts.path.strip("/"))


def _redirect_url(url: str, location: str) -> str:
    """Where a redirect leads, with raw spaces percent-encoded; ValueError if it's malformed.

    A space in the host is left alone, so `on_domain` still turns it down.
    """
    parts = urllib.parse.urlsplit(urllib.parse.urljoin(url, location.strip()))
    _ = parts.port  # reading it raises ValueError for a bad port
    path, query, fragment = (part.replace(" ", "%20") for part in parts[2:])
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, fragment))


def fetch_page(url: str, domain: str, opener=None) -> tuple[int, str, str]:
    """(status, final URL, start of the page). Leaving the store counts as 404; a network
    failure, malformed redirect or redirect loop is status 0."""
    opener = opener or NO_REDIRECT_OPENER
    for _ in range(MAX_REDIRECTS + 1):
        if not on_domain(url, domain):
            return 404, url, ""
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
        try:
            with opener.open(req, timeout=LINK_TIMEOUT) as resp:
                body = resp.read(MAX_BYTES).decode("utf-8", errors="replace")
                return resp.status, url, body
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location") if e.headers else None
            code = e.code
            e.close()
            if code not in REDIRECTS or not location:
                return code, url, ""
            try:
                url = _redirect_url(url, location)
            except ValueError:
                return 0, url, ""
        except (OSError, ValueError, http.client.HTTPException):  # URLError is an OSError
            return 0, url, ""
    return 0, url, ""


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _GENERIC}


def check_link(url: str, domain: str, name: str, fetch=fetch_page) -> str:
    """'ok' (the page is there and its title matches `name`), 'dead' (gone or off the store),
    or 'unchecked' (the store blocked the check, or the page doesn't say what it is)."""
    if not on_domain(url, domain):
        return "dead"
    status, _, body = fetch(url, domain)
    if status in (404, 410):
        return "dead"
    if status != 200:
        return "unchecked"
    match = _TITLE.search(body)
    title = html.unescape(match.group(1)).strip() if match else ""
    if GONE.search(title):
        return "dead"
    wanted = _words(name)
    return "ok" if wanted and len(wanted & _words(title)) >= min(2, len(wanted)) else "unchecked"
