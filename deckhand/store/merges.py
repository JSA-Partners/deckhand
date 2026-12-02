from __future__ import annotations

from collections.abc import Callable

from deckhand.linear import queries
from deckhand.linear.client import LinearClient

# Each alias costs about 60 of Linear's 10000 complexity points, so a chunk stays far below the limit.
CHUNK = 25


def last_merges(client: LinearClient, projects: tuple[str, ...], issues: Callable[[str], list[dict]]) -> dict[str, str]:
    merges: dict[str, str] = {}
    for start in range(0, len(projects), CHUNK):
        chunk = projects[start : start + CHUNK]
        found = client.query(queries.last_merges(len(chunk)), {f"p{n}": id for n, id in enumerate(chunk)})
        for n, id in enumerate(chunk):
            held = found[f"p{n}"]["issues"]
            if held["pageInfo"]["hasNextPage"]:
                merges[id] = max((s["completed_at"] or "" for s in issues(id)), default="")
            else:
                merges[id] = max((i["completedAt"] for i in held["nodes"]), default="")
    return merges
