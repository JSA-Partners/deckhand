from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from deckhand import claims, fleet, queue
from deckhand.actions import Stop
from deckhand.records import Record

if TYPE_CHECKING:
    from deckhand.features import Feature

IN_PROGRESS = "In Progress"


def elsewhere_owned(story: dict, me: str) -> bool:
    return story["assignee"] not in (None, me)


# The same operator's other machine holds it; a latest claim by someone else means it was handed over.
def held_elsewhere(story: dict, records: list[Record], me: str) -> bool:
    if story["state"] != IN_PROGRESS or story["assignee"] != me or queue.last_start(records) is not None:
        return False
    latest = claims.latest(records)
    return latest is None or latest.data.get("by") == me


# The assignee alone decides, so the loser of a claim race stops even when its claim record wins.
def stops(feature: Feature, me: str, hands: Mapping[str, fleet.Session]) -> list[Stop]:
    found = []
    for story in feature.live:
        ref = story["identifier"]
        session = hands.get(ref)
        if session is None or not fleet.alive(session) or not elsewhere_owned(story, me):
            continue
        found.append(
            Stop(
                fleet.hand_name(ref), session.id, f"{ref} now belongs to {story['assignee_name']}; its hand is stopped"
            )
        )
    return found


def branch(story: dict, records: list[Record]) -> str | None:
    latest = claims.latest(records)
    if latest is None or latest.data.get("by") == story["assignee"]:
        return None
    found = latest.data.get("branch")
    return found if isinstance(found, str) and found else None
