from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from deckhand import answers, fleet, queue, spikes
from deckhand.actions import Stop
from deckhand.features import Feature
from deckhand.step import Refusal
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

DEFAULT = 120
LIMITS = (15, 480)
PREFIX = "spike-box:"
ROW = PREFIX + "{key}"
KIND = "spike-box"
ANOTHER, STOP = "Another box", "Stop it"
OPTIONS = [ANOTHER, STOP]
DESCRIPTIONS = ["the spike runs for one more box", "the spike stops; a fact resting on it reads unverified"]
RANK = queue.SPIKE_RANK


def check(minutes: int) -> int:
    if not LIMITS[0] <= minutes <= LIMITS[1]:
        raise Refusal(f"--box takes {LIMITS[0]} to {LIMITS[1]} minutes")
    return minutes


def row(minutes: int, asked_at: str) -> dict:
    return {"minutes": minutes, "asked_at": asked_at, "boxes": 1, "stopped": False}


def read(state: LocalState) -> dict[str, dict]:
    return {key.removeprefix(PREFIX): body for key, body in state.keyed(PREFIX).items()}


def held() -> dict[str, dict]:
    try:
        with LocalState(default_path()) as state:
            return read(state)
    except Refusal:
        return {}


def stopped(rows: Mapping[str, dict]) -> set[str]:
    return {key for key, body in rows.items() if body.get("stopped") is True}


def end(body: Mapping) -> datetime | None:
    minutes, boxes, asked = body.get("minutes"), body.get("boxes"), body.get("asked_at")
    if type(minutes) is not int or type(boxes) is not int or not isinstance(asked, str):
        return None
    try:
        start = datetime.fromisoformat(asked)
    except ValueError:
        return None
    return start + timedelta(minutes=minutes * boxes) if start.tzinfo is not None else None


def items(rows: Mapping[str, dict], feature: Feature, answered: set[str], now: datetime) -> list[queue.Item]:
    asked = spikes.keys(answers.state_dir(), feature.project["id"])
    found = []
    for key in sorted(asked - answered - stopped(rows)):
        body = rows.get(key)
        ends = end(body) if body is not None else None
        if ends is None or now < ends:
            continue
        text = spikes.question_path(answers.state_dir(), key).read_text(encoding="utf-8")
        title = f"the {spikes.name(answers.state_dir(), key)} spike"
        lines = [f"{title} ran past its {body['minutes']}-minute box: {text}"]
        at = ends.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        found.append(queue.Item(KIND, RANK, key, title, at, 0, lines, [f"decide context {KIND} {key}"]))
    return found


def stops(rows: Mapping[str, dict], hands: Mapping[str, fleet.Session]) -> list[Stop]:
    found = []
    for key in sorted(stopped(rows)):
        session = hands.get(key)
        if session is None or not fleet.alive(session):
            continue
        line = (
            f"{spikes.called(answers.state_dir(), key)} was stopped at its box; a fact resting on it reads unverified"
        )
        found.append(Stop(fleet.spike_name(key), session.id, line, say=line))
    return found


def made(state: LocalState, key: str, answer: str) -> None:
    body = read(state).get(key)
    if body is None:
        raise Refusal(f"no time box is recorded for spike {key}")
    kept = body | ({"stopped": True} if answer == STOP else {"boxes": int(body["boxes"]) + 1})
    state.put(ROW.format(key=key), kept)


def unanswered(store: Store, feature: Feature, key: str) -> None:
    project = feature.project["id"]
    if key in {spikes.key_of(project, document) for document in spikes.answered(store, feature)}:
        raise Refusal(f"spike {key} has answered, so its box needs no decision")
