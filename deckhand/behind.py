from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from deckhand import git, queue, signoff
from deckhand.policy import ORIGIN
from deckhand.records import Record
from deckhand.store.state import LocalState

CHECKED = "main-checked:"
RETRY = timedelta(minutes=1)


# A merge into the branch moves the head, which voids the review the person is in or has signed.
def with_person(records: list[Record], story: str, head: str | None, approved: queue.Approved = None) -> bool:
    if head is None or signoff.held_summary(records, story, head) is None:
        return False
    sign = signoff.signed(records, story)
    if signoff.held_for_change(sign, head, records):
        return True
    void = signoff.voided(records, story, sign) if sign is not None else None
    if void is not None and void.data.get("head") == head:
        return False
    return not signoff.hand_gaps(records, story, head, approved() if approved else None)


# Each held message looks at main once per head, since only its own merge makes it due.
def clashes(state: LocalState, key: str, worktree: Path, now: datetime, runner: git.Runner) -> bool:
    saved, head = state.get(f"{CHECKED}{key}") or {}, git.known_head(worktree, runner)
    if saved.get("head") == head and (saved.get("read") or now - datetime.fromisoformat(saved["at"]) < RETRY):
        return False
    found, read = False, True
    try:
        git.fetch_unnested(worktree, runner)
        found = git.conflicts(worktree, ORIGIN, runner)
    except git.GitError:
        read = False
    state.put(f"{CHECKED}{key}", {"head": head, "read": read, "at": now.isoformat()})
    return found
