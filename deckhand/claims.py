from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from deckhand import answers, ops
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import Store

KIND = "claim"
TENURE = "tenure"
AUTHOR = "agent:engine"


def me(person: Store) -> str:
    return person.viewer()["id"]


def here(person: Callable[[], Store]) -> str:
    return local_me() or me(person())


def owned(story: dict, me: str) -> None:
    if story["assignee"] not in (None, me):
        raise Refusal(f"{story['identifier']} belongs to {story['assignee_name']}")


def _name(store: Store, story: dict, who: str) -> str:
    if who == story["assignee"] and story["assignee_name"]:
        return story["assignee_name"]
    fresh = store.issue(story["id"])
    return fresh["assignee_name"] if fresh and fresh["assignee"] == who and fresh["assignee_name"] else who


def _drafts(launch: object) -> bool:
    from deckhand import queue

    return launch == queue.DRAFT_HAND


# An unassigned story under my draft hand's claim is mine until a build claim assigns it.
def holds(story: dict, records: list[Record], me: str) -> bool:
    if story["assignee"] is not None:
        return story["assignee"] == me
    held = latest(records)
    return held is not None and held.data.get("by") == me and _drafts(held.data.get("launch"))


# Linear has no conditional update, so the claim reads the assignee uncached and trusts the assignment's response.
def _assign(person: Store, story: dict, me: str) -> None:
    owned(story, me)
    ref = story["identifier"]
    who = person.assignee(story["id"])
    if who not in (None, me):
        raise Refusal(f"{ref} was just taken by {_name(person, story, who)}")
    if who != me:
        who = person.assign(story["id"], me)
        if who is None:
            raise Refusal(f"Linear did not assign {ref}")
        if who != me:
            raise Refusal(f"{ref} was just taken by {_name(person, story, who)}")


# A draft hand only plans, so its claim leaves the story unassigned for whoever crews the build.
def claim(person: Store, story: dict, me: str, name: str, branch: str, launch: str, tenure: int) -> int:
    if not _drafts(launch):
        _assign(person, story, me)
    data = {"by": me, "name": name, "branch": branch, "launch": launch, TENURE: tenure}
    return ops.ensure_record(person, story["id"], Record(KIND, story["id"], me, AUTHOR, data))


def owned_now(store: Store, story: dict, me: str) -> None:
    who = store.assignee(story["id"])
    if who is None:
        raise Refusal(f"{story['identifier']} has no owner in Linear")
    if who != me:
        raise Refusal(f"{story['identifier']} belongs to {_name(store, story, who)}")


def latest(records: list[Record]) -> Record | None:
    return max(
        (r for r in records if r.kind == KIND), key=lambda r: (r.seq, r.at, str(r.data.get("by", ""))), default=None
    )


def local_me(state_dir: Path | None = None) -> str | None:
    from deckhand import status

    found = status.read(state_dir if state_dir is not None else answers.state_dir())
    me = found.get("me") if found is not None else None
    return me if isinstance(me, str) else None


def tenure(records: list[Record]) -> int | None:
    held = latest(records)
    found = held.data.get(TENURE) if held is not None else None
    return found if type(found) is int else None


# Racing claims see one visible tenure, so both take the same next one and a tie never splits it.
def next_tenure(records: list[Record], fresh: bool) -> int:
    held = tenure(records)
    return (held or 0) + 1 if fresh or held is None else held


def stamp(records: list[Record]) -> dict:
    held = tenure(records)
    return {TENURE: held} if held is not None else {}


# A record from before this tenure began never counts; one with no stamp predates tenures and still does.
def current(records: list[Record], record: Record) -> bool:
    found = record.data.get(TENURE)
    return record.kind == KIND or found is None or found == tenure(records)


def of_tenure(records: list[Record]) -> list[Record]:
    return [r for r in records if current(records, r)]
