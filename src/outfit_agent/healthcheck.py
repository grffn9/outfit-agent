"""Container health check for `outfit web`: healthy when the server answers HTTP at all.

Every route sits behind Cloudflare Access, so a probe from inside the container gets a 403;
any HTTP status (403, 404, 500) still proves the server is up. Only a refused connection,
a timeout or a non-HTTP reply counts as unhealthy.

Run as `python -m outfit_agent.healthcheck`; it reads `APP_PORT` (default 8000) and exits 0
when healthy, 1 otherwise. It sends no credentials and prints nothing on success.
"""

from __future__ import annotations

import http.client
import os
import sys
from collections.abc import Callable, Mapping

DEFAULT_PORT = 8000
TIMEOUT = 5.0
PATH = "/health"


def probe(host: str, port: int, *, timeout: float = TIMEOUT) -> int:
    """Return the HTTP status `host:port` answers `GET /health` with; raise if there is none."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("GET", PATH, headers={"User-Agent": "outfit-healthcheck"})
        return conn.getresponse().status
    finally:
        conn.close()


def port_from(env: Mapping[str, str]) -> int:
    text = (env.get("APP_PORT") or "").strip() or str(DEFAULT_PORT)
    if not text.isdigit() or not 0 < int(text) < 65536:
        raise ValueError(f"APP_PORT should be a port number, got '{text}'")
    return int(text)


def main(
    env: Mapping[str, str] | None = None,
    probe_fn: Callable[[str, int], int] = probe,
) -> int:
    env = os.environ if env is None else env
    try:
        port = port_from(env)
        probe_fn("127.0.0.1", port)
    except (OSError, ValueError, http.client.HTTPException) as e:
        print(f"unhealthy: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
