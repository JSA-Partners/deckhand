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
    stories = "1 story" if len(held) == 1 else f"{len(held)} stories"
    lines = [
        f"{name} passed its {due.budget_days}-day budget with {stories} open",
        "cut them or reshape the rest as a new feature",
    ]
    at = clock.stamp(due.deadline)
    return [Item(KIND, RANK, name, name, at, 0, lines, [f"decide context {KIND} {project}"])]


def pin(store: Store, team: str, feature: Feature, now: datetime) -> Pin:
    from deckhand.decisions import Pin

    project, name = feature.project["id"], feature.project["name"]
    options = [] if _over(store, team, feature, now) is not None else OPTIONS_EARLY
    return Pin(project, clock.stamp(now), [settings.issue_id(team)], "", name, [name], options, key=name)


# A rerun of the same answer finds its own story-cut records and finishes what an earlier failure left.
def made(
    store: Store, team: str, feature: Feature, answer: str, by: str, nonce: str, now: datetime, notes: list[str]
) -> dict:
    project, name = feature.project["id"], feature.project["name"]
    held = answered(store, team, project)
    if held is not None:
        raise Refusal(f"already answered by {held.data.get('name') or held.data.get('by')}")
    if not crew.crews(feature, by):
        raise Refusal(f"only the crew of {name} cuts or reshapes it")
    prior = [r for r in cuts.of(store.records(settings.issue_id(team)), project) if r.version == nonce]
    if not prior and not cuts.open_stories(feature):
        raise Refusal(f"no open story is left in {name}; it was already cut or reshaped")
    if answer == RESHAPE:
        into, moved = cuts.reshape(store, team, feature, by, nonce, notes)
    else:
        cause = "deadline" if _over(store, team, feature, now) is not None else "withdrawn"
        into, moved = "", cuts.cut(store, team, feature, cause, by, nonce, notes)
    if not moved:
        cuts.retire(store, team, feature, notes)
    stories = sorted({r.subject.partition(":")[2] for r in prior} | {s["id"] for s in moved})
    return {"stories": stories, "into": into or next((str(r.data.get("into", "")) for r in prior), "")}
