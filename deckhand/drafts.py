from __future__ import annotations

from deckhand import asks, claims, ops, queue, stalls
from deckhand.records import Record
from deckhand.store import Store

# Linear moves a story here from its pull request, which only a story hand opens.
PUSHED = ("In Progress", "In Review")
WRITING = "its draft is being written"


def drafted(records: list[Record]) -> bool:
    return any(r.kind in (queue.DRAFT, *queue.TAKEN_KINDS) for r in records)


# A taken draft is the story's description until a drop restores the story map's text.
def owns_text(records: list[Record]) -> bool:
    kinds = {r.kind for r in records}
    return queue.TAKEN in kinds and queue.DROPPED_DRAFT not in kinds


def untaken(records: list[Record]) -> Record | None:
    if any(r.kind in queue.TAKEN_KINDS for r in records):
        return None
    return next((r for r in records if r.kind == queue.DRAFT), None)


# A claim names the hand it started on any machine; a hand start is only this machine's.
def _claimed(records: list[Record]) -> bool:
    held = claims.latest(records)
    return held is not None and held.data.get("launch") == queue.STORY_HAND


def built(records: list[Record]) -> bool:
    started = any(r.kind == asks.HAND_START and r.data.get("kind") == queue.STORY_HAND for r in records)
    return started or _claimed(records)


def writing(records: list[Record]) -> bool:
    if _claimed(records):
        return False
    if claims.latest(records, draft=True) is not None:
        return True
    return queue.last_start(records, queue.DRAFT_HAND) is not None


def gaps(records: list[Record], ref: str, due: bool) -> list[str]:
    if untaken(records) is not None:
        return [f"{ref}: its draft is not taken"]
    if any(r.kind in queue.TAKEN_KINDS for r in records):
        return []
    if stalls.stall_answer(records, queue.DRAFT_HAND) == stalls.LEAVE:
        return []
    if writing(records):
        return [f"{ref}: {WRITING}"]
    return [f"{ref}: it has no draft yet"] if due else []


def left_stopped(records: list[Record]) -> bool:
    start = queue.last_start(records, queue.DRAFT_HAND)
    return start is not None and any(r.kind == queue.DROPPED_DRAFT and r.version == start.at for r in records)


# Leaving a draft hand stopped settles its story's draft for every machine, as dropping a saved one does.
def left(store: Store, story: str, version: str) -> None:
    records = store.records(story)
    start = queue.last_start(records, queue.DRAFT_HAND)
    if start is not None and start.at == version and not drafted(records):
        ops.ensure_record(store, story, Record(queue.DROPPED_DRAFT, story, version, "agent:captain", {}))
