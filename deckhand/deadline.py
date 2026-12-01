from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from deckhand import clock, crew, cuts, settings
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.decisions import Pin
    from deckhand.queue import Item

KIND = "cut"
CUT, RESHAPE, KEEP = "Cut", "Reshape", "Keep building"
OPTIONS_DUE = [CUT, RESHAPE]
OPTIONS_EARLY = [CUT, RESHAPE, KEEP]
DESCRIPTIONS = [
    "every open story is dropped and its hand stopped",
    "the open stories move to a new parked feature, planned again when picked",
    "nothing changes",
]
ASK = "Cut or reshape the open stories of"
RANK = 3


def answered(store: Store, team: str, project: str) -> Record | None:
    held = store.records(settings.issue_id(team))
    return next(
        (r for r in held if (r.kind, r.subject) == (KIND, project) and r.data.get("answer") in OPTIONS_DUE), None
    )


def _over(store: Store, team: str, feature: Feature, now: datetime) -> clock.Clock | None:
    found = clock.of(store, team, feature.project, now)
    return found if found is not None and found.over else None


def items(store: Store, team: str, feature: Feature, me: str, now: datetime) -> list[Item]:
    from deckhand.queue import Item

    held = cuts.open_stories(feature)
    if not held or not crew.crews(feature, me):
        return []
    due = _over(store, team, feature, now)
    if due is None or answered(store, team, feature.project["id"]) is not None:
        return []
    project, name = feature.project["id"], feature.project["name"]
    lines = [
        f"{name} passed its {due.budget_days}-day budget with {len(held)} stories open",
        "cut them or reshape the rest as a new feature",
    ]
    at = clock.stamp(due.deadline)
    return [Item(KIND, RANK, name, name, at, 0, lines, [f"decide context {KIND} {project}"])]


def pin(store: Store, team: str, feature: Feature, now: datetime) -> Pin:
    from deckhand.decisions import Pin

    project, name = feature.project["id"], feature.project["name"]
    options = [] if _over(store, team, feature, now) is not None else OPTIONS_EARLY
    return Pin(project, clock.stamp(now), [settings.issue_id(team)], "", name, [name], options)


def made(store: Store, team: str, feature: Feature, answer: str, by: str, nonce: str, now: datetime) -> dict:
    project = feature.project["id"]
    held = answered(store, team, project)
    if held is not None:
        raise Refusal(f"already answered by {held.data.get('name') or held.data.get('by')}")
    if not crew.crews(feature, by):
        raise Refusal(f"only the crew of {feature.project['name']} cuts or reshapes it")
    if answer == RESHAPE:
        into, moved = cuts.reshape(store, team, feature, by, nonce)
        return {"stories": [s["id"] for s in moved], "into": into}
    cause = "deadline" if _over(store, team, feature, now) is not None else "withdrawn"
    return {"stories": [s["id"] for s in cuts.cut(store, team, feature, cause, by, nonce)], "into": ""}
