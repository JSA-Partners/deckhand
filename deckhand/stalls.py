from __future__ import annotations

from deckhand import asks, chores, features, fleet, queue
from deckhand.records import Record

STALLED = "stalled"
RESTART, LEAVE = "Restart", "Leave it stopped"
STUCK = "its hand never started its first turn and is still listed working though the engine stopped it"


def waiting(story: dict, records: list[Record], second: bool, approved: queue.Approved = None) -> bool:
    asked = queue.for_person(story, records, 2, approved=approved) or asks.open_proposals(records)
    if second or asked:
        return True
    return asks.wake_due(records, story["id"], queue.merged_at(story)) is not None


def stalled(
    story: dict,
    records: list[Record],
    session: fleet.Session | None,
    launch: str,
    second: bool = False,
    idle: bool = False,
    approved: queue.Approved = None,
) -> bool:
    start = queue.last_start(records, launch)
    if start is None or (session is not None and fleet.alive(session) and not idle):
        return False
    return not waiting(story, records, second, approved) and not chores.finished(story, records, start)


def _new_since_start(records: list[Record], launch: str) -> bool:
    start = queue.last_start(records, launch)
    quiet = (asks.HAND_START, STALLED, "queue-time")
    return start is not None and any(r.at > start.at and r.kind not in quiet for r in records)


def auto_restart(records: list[Record], launch: str, restarts: int | None) -> bool:
    return restarts == 0 or _new_since_start(records, launch)


def stall_answer(records: list[Record], launch: str) -> str | None:
    start = queue.last_start(records, launch)
    if start is None:
        return None
    found = [r for r in records if r.kind == STALLED and r.version == start.at]
    return str(found[-1].data.get("answer")) if found else None


def items(
    story: dict,
    records: list[Record],
    session: fleet.Session | None,
    rank: int,
    launch: str,
    second: bool,
    restarts: int | None,
    idle: bool = False,
    failures: int = 0,
    approved: queue.Approved = None,
) -> list[queue.Item]:
    from deckhand import turns

    if features.done(story) or not stalled(story, records, session, launch, second, idle, approved):
        return []
    if auto_restart(records, launch, restarts) or (idle and turns.failed_turn(failures)):
        return []
    start = queue.last_start(records, launch)
    if start is None or stall_answer(records, launch) is not None:
        return []
    state = "idle" if idle else session.state if session is not None else "gone"
    lines = [f"its hand is {state}, and no record is new since it last started"]
    if session is not None and not session.turned and session.state == fleet.WORKING:
        lines = [STUCK]
    next = [f"decide context {STALLED} {story['identifier']}"]
    return [queue.story_item(STALLED, rank, story, start.at, lines, next)]
