from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from deckhand import claims, features, settings
from deckhand.features import Feature, Phase
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.decisions import Pin

PLANNED, STARTED, COMPLETED, CANCELED = "planned", "started", "completed", "canceled"
# Linear deprecated the paused type, and a project paused under it had already started.
RANK = {"backlog": 0, PLANNED: 1, "paused": 2, STARTED: 2, COMPLETED: 3, CANCELED: 3}
UNSET = "the project status of {name} still reads {status}; set it to {wanted} in Linear"
PRIORITY = "priority"
LEVELS = {"Urgent": 1, "High": 2, "Medium": 3, "Low": 4}
OPTIONS = list(LEVELS)
NONE = "No priority"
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


# A status is what Linear shows a person, so a write it refuses is said and never holds the work it follows.
def best_effort(store: Store, project: dict, wanted: str, errors: tuple[type[Exception], ...]) -> str | None:
    try:
        advance(store, project["id"], wanted)
    except errors:
        return UNSET.format(name=project["name"], status=project.get("status") or "backlog", wanted=wanted)
    return None


# A cut that ends a feature with nothing done cancels it in cuts.retire, so no status is wanted for it here.
def wanted(feature: Feature) -> str | None:
    if features.phase(feature) is Phase.RELEASED:
        return COMPLETED if any(features.done(s) for s in feature.live) else None
    if any(_started(feature.records.get(s["id"], [])) for s in feature.live):
        return STARTED
    return PLANNED if feature.approved_once else None


# A teammate's hand starts on another machine, so the build claim it shares counts as a start too.
def _started(records: list) -> bool:
    from deckhand import cuts, queue

    claimed = claims.latest(cuts.since_reshape(records, frozenset({claims.KIND})))
    return queue.last_start(records, queue.STORY_HAND) is not None or claimed is not None


def priority_label(project: dict) -> str:
    level = project.get("priority") or 0
    return next((name for name, held in LEVELS.items() if held == level), NONE)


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
