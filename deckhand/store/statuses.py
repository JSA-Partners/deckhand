from __future__ import annotations

from deckhand.linear import queries
from deckhand.linear.client import LinearClient
from deckhand.step import Refusal


# Workspaces rename project statuses, so one is found by its type, the first of that type in Linear's order.
class ProjectStatuses:
    def __init__(self, client: LinearClient) -> None:
        self._client = client
        self._held: dict[str, str] | None = None

    def of(self, kind: str) -> str:
        if self._held is None:
            connection = self._client.query(queries.PROJECT_STATUSES, {})["projectStatuses"]
            if connection["pageInfo"]["hasNextPage"]:
                raise Refusal(f"the workspace has more than {queries.PAGE_SIZE} project statuses")
            held: dict[str, str] = {}
            for node in sorted(connection["nodes"], key=lambda n: n["position"]):
                held.setdefault(node["type"], node["id"])
            self._held = held
        if kind not in self._held:
            raise Refusal(f"the workspace has no {kind} project status")
        return self._held[kind]
