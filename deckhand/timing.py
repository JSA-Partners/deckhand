from __future__ import annotations

from deckhand import claims, clock, close, deadline, dialogs, learning, ops, projects, spikes, timebox
from deckhand.answers import Answer
from deckhand.decisions import Pending
from deckhand.linear.client import LinearError
from deckhand.records import Record, iso
from deckhand.step import Refusal
from deckhand.store import Store

PROJECT_KINDS = (clock.BUDGET, projects.PRIORITY, deadline.KIND)
CLOSE_KINDS = (close.KIND, close.OFFER)


def _project(store: Store, team: str, pending: Pending, by: str) -> str:
    if pending.kind in PROJECT_KINDS:
        return pending.subject
    if pending.kind in CLOSE_KINDS:
        return pending.version if pending.kind == close.OFFER else pending.subject.partition(":")[0]
    try:
        story = store.issue(pending.stories[0]) if pending.stories else None
        if story is not None:
            return story["project"] or ""
        if pending.kind == timebox.KIND:
            return spikes.feature_of(store, team, claims.local_me() or by, pending.subject).project["id"]
        if not pending.story_labels or not team:
            return ""
        # A story hand runs under its issue's ref, a spike hand under its spike's key.
        ref = pending.story_labels[0]
        id = ops.issue_id_or_none(store, ref)
        held = store.issue(id) if id else None
        if held is not None:
            return held["project"] or ""
        return spikes.feature_of(store, team, claims.local_me() or by, ref).project["id"]
    except (Refusal, LinearError):
        return ""


def record(store: Store, pending: Pending, found: Answer, recorded: bool, by: str, team: str) -> None:
    shown = [dialogs.recorded(pending.kind, o) for o in pending.options]
    data = {
        "project": _project(store, team, pending, by),
        "kind": pending.kind,
        "subject": pending.subject,
        "shown": pending.shown_at,
        "answered": iso(int(found.at * 1000)),
        "answer": found.answer if found.answer in shown else learning.OWN_WORDS,
        "recorded": recorded,
        "by": by,
    }
    home = pending.stories[0] if pending.stories else learning.QUEUE_TIME
    author = f"person:{found.session_id}"
    ops.ensure_record(store, home, Record(learning.QUEUE_TIME, pending.nonce, pending.version, author, data))
