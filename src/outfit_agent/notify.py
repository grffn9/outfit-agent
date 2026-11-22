"""Push the morning outfit to a phone with ntfy (https://ntfy.sh, free, no account)."""

from __future__ import annotations

from . import http


def send(server: str, topic: str, title: str, body: str) -> None:
    """Anyone who knows the topic name can read it on the public server: use a long random
    topic, or self-host ntfy."""
    if not topic:
        raise http.FetchError("no ntfy topic set (OUTFIT_NTFY_TOPIC)")
    http.request(
        f"{server.rstrip('/')}/{topic}",
        data=body.encode("utf-8"),
        headers={"Title": title.encode("ascii", "replace").decode(), "Tags": "shirt"},
        method="POST",
    )
