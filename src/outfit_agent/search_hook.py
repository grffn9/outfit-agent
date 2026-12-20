"""PreToolUse hook that keeps the `claude` CLI's WebSearch on the store sites.

Claude Code runs it before each WebSearch call as `python -I search_hook.py hm.com uniqlo.com`,
with the call as JSON on stdin. A search goes ahead only when its `allowed_domains` names store
sites (or their subdomains) and nothing else. It exits 0 with no output to leave the call to the
permission rules, or 2 with the reason on stderr to deny it. Anything it can't read is denied.

It uses the standard library only and imports nothing from this package, because `-I` keeps the
package's folder off `sys.path`.
"""

from __future__ import annotations

import json
import re
import sys

# The same plain-hostname pattern as llm._HOSTNAME.
HOSTNAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}")
TOOL = "WebSearch"
MAX_SHOWN = 80  # characters of a model's bad domain list repeated back in the reason
UNREADABLE = "Web search denied: the store-site check couldn't read this call."


def hostname(value: object) -> str | None:
    """`value` as a lower-case hostname, or None if it isn't a plain one."""
    if not isinstance(value, str):
        return None
    host = value.strip().lower().removesuffix(".")
    return host if HOSTNAME.fullmatch(host) else None


def on_store(host: str, stores: tuple[str, ...]) -> bool:
    return any(host == store or host.endswith("." + store) for store in stores)


def decide(event: object, stores: tuple[str, ...]) -> str | None:
    """None lets the search through; otherwise the reason it's denied."""
    if not stores:
        return "Web search is off: no store sites were given."
    usage = "Search only the store sites: set allowed_domains to one or more of " + ", ".join(
        stores
    )
    if not isinstance(event, dict) or event.get("tool_name") != TOOL:
        return UNREADABLE
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return UNREADABLE
    domains = tool_input.get("allowed_domains")
    if not isinstance(domains, list) or not domains:
        return f"Web search denied: it wasn't limited to the store sites. {usage}."
    bad = [d for d in domains if not ((h := hostname(d)) and on_store(h, stores))]
    if bad:
        shown = json.dumps(bad)[:MAX_SHOWN]
        return f"Web search denied: {shown} isn't a store site. {usage}."
    return None


def main(argv: list[str] | None = None, stdin=None) -> int:
    """0 lets the search through, 2 denies it (reason on stderr)."""
    try:
        args = sys.argv[1:] if argv is None else argv
        stores = tuple(dict.fromkeys(h for h in map(hostname, args) if h))
        raw = (sys.stdin.buffer if stdin is None else stdin).read()
        reason = decide(json.loads(raw), stores)
    except Exception:  # fail closed: a crash would exit 1, which Claude Code lets through
        reason = UNREADABLE
    if reason is None:
        return 0
    try:
        sys.stderr.write(reason + "\n")
        sys.stderr.flush()
    except Exception:
        pass
    return 2


if __name__ == "__main__":
    sys.exit(main())
