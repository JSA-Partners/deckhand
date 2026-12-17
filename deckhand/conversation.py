from __future__ import annotations

import os

from deckhand import features
from deckhand.features import Feature
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

PLAN, STORY = "plan:", "story:"
WAITS = "the plan waits for your words"
SHOWN = (
    "with the person: the plan of {}, at: {}; go on once they write about it or answer its dialog, through"
    " /deckhand:feature, and after a restart say where it stands and ask them; a draft, spike or review that lands"
    " is still yours to carry through"
)


# An approval ends the conversation, so planning after it starts a new one.
def _stage(feature: Feature) -> str:
    return feature.approval.at if feature.approval is not None else ""


# From the captain's first planning command on, the plan moves in its talk with the person and never as queue work.
def begin(feature: Feature) -> None:
    if os.environ.get("DECKHAND_ROLE") != "captain" or not features.replanning(feature):
        return
    key, stage = f"{PLAN}{feature.project['id']}", _stage(feature)
    with LocalState(default_path()) as rows:
        if (rows.get(key) or {}).get("stage") != stage:
            rows.put(key, {"stage": stage, "waits": False})


# What an added story still needs is shown to the person with the story, so it is never rung until they write.
def added(stories: list[dict]) -> None:
    if os.environ.get("DECKHAND_ROLE") == "captain" and stories:
        with LocalState(default_path()) as rows:
            for story in stories:
                rows.put(f"{STORY}{story['id']}", {})


def talked_stories() -> frozenset[str]:
    with LocalState(default_path()) as rows:
        return frozenset(key.removeprefix(STORY) for key in rows.keyed(STORY))


# Whether the plan is talked through with the person, and whether the captain's turn ended on it.
def held(feature: Feature) -> tuple[bool, bool]:
    with LocalState(default_path()) as rows:
        body = rows.get(f"{PLAN}{feature.project['id']}") or {}
    talked = body.get("stage") == _stage(feature) and features.replanning(feature)
    return talked, talked and body.get("waits") is True


def turn(rows: LocalState, waits: bool) -> None:
    for key, body in rows.keyed(PLAN).items():
        if body.get("waits") is not waits:
            rows.put(key, body | {"waits": waits})
    if not waits:
        for key in rows.keyed(STORY):
            rows.drop(key)
