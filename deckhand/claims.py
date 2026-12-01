from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from deckhand import answers, ops, status
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import Store

KIND = "claim"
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


# Linear has no conditional update, so the claim reads the assignee uncached and trusts the assignment's response.
def claim(person: Store, story: dict, me: str, name: str, branch: str, launch: str) -> None:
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
    data = {"by": me, "name": name, "branch": branch, "launch": launch}
    ops.ensure_record(person, story["id"], Record(KIND, story["id"], me, AUTHOR, data))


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
    found = status.read(state_dir if state_dir is not None else answers.state_dir())
    me = found.get("me") if found is not None else None
    return me if isinstance(me, str) else None
