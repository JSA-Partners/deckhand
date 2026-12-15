from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from deckhand import features, settings
from deckhand.features import Feature, Phase
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.decisions import Pin

PLANNED, STARTED, COMPLETED, CANCELED = "planned", "started", "completed", "canceled"
# Linear deprecated the paused type, and a project paused under it had already started.
RANK = {"backlog": 0, PLANNED: 1, "paused": 2, STARTED: 2, COMPLETED: 3, CANCELED: 3}
PRIORITY = "priority"
LEVELS = {"Urgent": 1, "High": 2, "Medium": 3, "Low": 4}
OPTIONS = list(LEVELS)
DESCRIPTIONS = [
    "its stories start before every other feature's",
    "its stories start before Medium, Low and unset features'",
    "its stories start before Low and unset features'",
    "its stories start before unset features' only",
]


# A status the person set at or past the one wanted is theirs, so deckhand only ever moves a project forward.
def forward(current: str | None, wanted: str) -> bool:
    return RANK.get(current or "", 0) < RANK[wanted]


def advance(store: Store, project: str, wanted: str) -> None:
    found = store.project(project)
    if found is not None and forward(found.get("status"), wanted):
        store.set_project_status(project, wanted)


# A cut that ends a feature with nothing done cancels it in cuts.retire, so no status is wanted for it here.
def wanted(feature: Feature) -> str | None:
    from deckhand import queue

    if features.phase(feature) is Phase.RELEASED:
        return COMPLETED if any(features.done(s) for s in feature.live) else None
    started = (queue.last_start(feature.records.get(s["id"], []), queue.STORY_HAND) for s in feature.live)
    if any(start is not None for start in started):
        return STARTED
    return PLANNED if feature.approved_once else None


def ordered(found: list[Feature]) -> list[Feature]:
    return sorted(found, key=lambda f: features.by_priority(f.project))


def priority_pin(team: str, feature: Feature, now: datetime) -> Pin:
    from deckhand.clock import stamp
    from deckhand.decisions import Pin

    name = feature.project["name"]
    return Pin(feature.project["id"], stamp(now), [settings.issue_id(team)], "", name, [name], key=name)


def made(store: Store, team: str, project: str, answer: str) -> dict:
    feature = features.of_project(store, team, project)
    level = LEVELS[answer]
    if feature.project.get("priority") != level:
        store.set_project_priority(project, level)
    return {"priority": level}
