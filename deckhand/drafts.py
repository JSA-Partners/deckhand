from __future__ import annotations

from deckhand import asks, claims, ops, queue, stalls
from deckhand.records import Record
from deckhand.store import Store

# Linear moves a story here from its pull request, which only a story hand opens.
PUSHED = ("In Progress", "In Review")


def drafted(records: list[Record]) -> bool:
    return any(r.kind in (queue.DRAFT, *queue.TAKEN_KINDS) for r in records)


def untaken(records: list[Record]) -> Record | None:
    if any(r.kind in queue.TAKEN_KINDS for r in records):
        return None
    return next((r for r in records if r.kind == queue.DRAFT), None)


# A claim names the hand it started on any machine; a hand start is only this machine's.
def _claimed(records: list[Record]) -> str | None:
    held = claims.latest(records)
    launch = held.data.get("launch") if held is not None else None
    return launch if isinstance(launch, str) else None


def built(records: list[Record]) -> bool:
    started = any(r.kind == asks.HAND_START and r.data.get("kind") == queue.STORY_HAND for r in records)
    return started or _claimed(records) == queue.STORY_HAND


def writing(records: list[Record]) -> bool:
    launch = _claimed(records)
    if launch is not None:
        return launch == queue.DRAFT_HAND
    return queue.last_start(records, queue.DRAFT_HAND) is not None


def gaps(records: list[Record], ref: str, due: bool) -> list[str]:
    if untaken(records) is not None:
        return [f"{ref}: its draft is not taken"]
    if any(r.kind in queue.TAKEN_KINDS for r in records):
        return []
    if stalls.stall_answer(records, queue.DRAFT_HAND) == stalls.LEAVE:
        return []
    if writing(records):
        return [f"{ref}: its draft is being written"]
    return [f"{ref}: it has no draft yet"] if due else []


# Leaving a draft hand stopped settles its story's draft for every machine, as dropping a saved one does.
def left(store: Store, story: str, version: str) -> None:
    records = store.records(story)
    start = queue.last_start(records, queue.DRAFT_HAND)
    if start is not None and start.at == version and not drafted(records):
        ops.ensure_record(store, story, Record(queue.DROPPED_DRAFT, story, version, "agent:captain", {}))
