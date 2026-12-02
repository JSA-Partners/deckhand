from __future__ import annotations

from deckhand.linear import queries
from deckhand.linear.client import LinearClient
from deckhand.step import Refusal


class CanceledStates:
    def __init__(self, client: LinearClient) -> None:
        self._client = client
        self._held: dict[str, str] = {}

    def of(self, team_id: str) -> str:
        if team_id not in self._held:
            nodes = self._client.query(queries.TEAM_STATES, {"id": team_id})["team"]["states"]["nodes"]
            found = next((n["id"] for n in nodes if n["type"] == "canceled"), None)
            if found is None:
                raise Refusal("the team has no canceled workflow state")
            self._held[team_id] = found
        return self._held[team_id]
