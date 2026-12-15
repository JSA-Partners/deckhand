from __future__ import annotations

from datetime import datetime

from deckhand import chores, claims, clock, close, deadline, features, projects, settings, signoff, spikes, timebox
from deckhand.decisions import Pending
from deckhand.step import Refusal
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

MADE = {clock.BUDGET: clock.made, projects.PRIORITY: projects.made}


def made(store: Store, pending: Pending, team: str, by: str, now: datetime, notes: list[str], answer: str) -> dict:
    if pending.kind == signoff.KIND:
        return claims.stamp(store.records(pending.stories[0]))
    # A feature a cut retired keeps its project, so the same answer can finish what a failure left.
    if pending.kind == deadline.KIND:
        project = store.project(pending.subject)
        if project is None:
            raise Refusal(f"no feature {pending.subject} is left to cut")
        return deadline.made(store, team, features.load(store, project), answer, by, pending.nonce, now, notes)
    if pending.kind in MADE:
        return MADE[pending.kind](store, team, pending.subject, answer)
    if pending.kind == timebox.KIND:
        timebox.unanswered(store, spikes.feature_of(store, team, by, pending.subject), pending.subject)
        with LocalState(default_path()) as rows:
            timebox.made(rows, pending.subject, answer)
        return {}
    if pending.kind == close.OFFER:
        held = store.records(settings.issue_id(team))
        return {"project": close.make_check(store, team, pending.subject, held)} if answer == close.MAKE else {}
    if pending.kind != chores.AFTER:
        return {}
    story = store.issue(pending.stories[0])
    records, n = store.records(story["id"]), int(pending.subject.rpartition(":")[2])
    if answer != chores.MAKE_STORY:
        chores.unmake_story(store, team, story, n)
        return {}
    text = chores.after_items(records, story["id"])[n - 1]
    _, left = chores.after_status(records, story["id"], n, text)
    why = str(left.data.get("why", "")) if left is not None else ""
    return {"project": chores.make_story(store, team, story, n, text, why)}
