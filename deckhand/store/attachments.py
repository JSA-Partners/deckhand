from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from deckhand.linear import queries

Keep = Callable[[dict[str, Any]], None] | None
Rest = Callable[[dict[str, Any], str, dict[str, Any], tuple[str, str]], list[dict[str, Any]]]


def parse(node: dict[str, Any]) -> dict[str, Any]:
    creator = node["creator"]
    return {
        "id": node["id"],
        "url": node["url"],
        "creator": creator["id"] if creator else None,
        "created_at": node["createdAt"],
        "metadata": node["metadata"],
    }


class Kept:
    def __init__(self, rest: Rest) -> None:
        self._rest = rest
        self._held: dict[str, list[dict[str, Any]]] = {}

    def keep(self, node: dict[str, Any]) -> None:
        found = self._rest(node["attachments"], queries.ISSUE_ATTACHMENTS, {"id": node["id"]}, ("issue", "attachments"))
        self._held[node["id"]] = [parse(n) for n in found]

    def keep_settings(self, team: dict[str, Any]) -> None:
        for node in team["settings"]["nodes"]:
            self.keep(node)

    def of(self, issue: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self._held.get(issue, []))
