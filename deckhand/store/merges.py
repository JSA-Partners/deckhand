from __future__ import annotations

from collections.abc import Callable

from deckhand.linear import queries
from deckhand.linear.client import LinearClient


def last_merges(client: LinearClient, projects: tuple[str, ...], issues: Callable[[str], list[dict]]) -> dict[str, str]:
    if not projects:
        return {}
    found = client.query(queries.last_merges(len(projects)), {f"p{n}": id for n, id in enumerate(projects)})
    merges = {}
    for n, id in enumerate(projects):
        held = found[f"p{n}"]["issues"]
        if held["pageInfo"]["hasNextPage"]:
            merges[id] = max((s["completed_at"] or "" for s in issues(id)), default="")
        else:
            merges[id] = max((i["completedAt"] for i in held["nodes"]), default="")
    return merges
