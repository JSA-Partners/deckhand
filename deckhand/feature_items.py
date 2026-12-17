from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime

from deckhand import (
    answers,
    approval,
    asks,
    blocked,
    clock,
    conversation,
    crew,
    drafts,
    features,
    fleet,
    queue,
    review,
    sections,
    spikes,
    stalls,
    timebox,
    turns,
)
from deckhand.features import Feature, Phase
from deckhand.records import Record, epoch
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

# Behind the hand's own item: a planning line that only waits on a hand is not one the person can act on.
BEHIND_HAND = queue.POLICY_RANK


# A crew member who did not plan the feature answers its approval, never its planning.
def items(
    store: Store,
    team: str,
    feature: Feature,
    read: fleet.Fleet,
    counts: tuple[Mapping[str, int], Mapping[str, int]],
    idle: frozenset[str],
    quiet: frozenset[str],
    role: str,
    now: datetime | None = None,
    asking: Mapping[str, str] | None = None,
) -> list[queue.Item]:
    if role not in (crew.CREWS, crew.PLANS):
        return []
    at = clock.since(store, team, feature.project)
    planned = _planning(store, team, feature, at, asking or {})
    if role == crew.CREWS:
        return [i for i in planned if i.lines[0] in (queue.READY, queue.REAPPROVE)]
    cap = _cap(feature) if features.replanning(feature) else []
    prompts = _gap_prompts(feature, read, now)
    found = _findings(feature) + cap + _talked(feature, planned) + prompts
    if features.phase(feature) is Phase.BUILDING:
        return found + _added(feature, at)
    restarts, failures = counts
    return found + _spikes(store, feature, read, restarts, failures, idle, quiet, now, {i.ref for i in prompts})


# Once a feature was approved, its gaps are work the captain owes a build, so only the approval waits in the talk.
# A plan that only waits on its draft hands does not wait on the person.
def _talked(feature: Feature, found: list[queue.Item]) -> list[queue.Item]:
    talked, waits = conversation.held(feature)
    if not talked:
        return found
    if feature.approved_once:
        return [replace(i, talked=i.lines[0] in (queue.READY, queue.REAPPROVE)) for i in found]
    found = [replace(i, talked=True) for i in found]
    return [
        replace(i, state=queue.ASKS, lines=[conversation.WAITS, i.lines[-1]])
        if waits and i.state == queue.PLANNING and not i.lines[-1].endswith(drafts.WRITING)
        else i
        for i in found
    ]


def _gap_prompts(feature: Feature, read: fleet.Fleet, now: datetime | None) -> list[queue.Item]:
    if read.note or not fleet.spikes(read.sessions):
        return []
    with LocalState(default_path()) as rows:
        gaps = {key: rows.get(f"spike-gap:{key}") or [] for key in fleet.spikes(read.sessions)}
    return spike_prompts(feature, read, gaps, now)


def spike_prompts(
    feature: Feature, read: fleet.Fleet, gaps: Mapping[str, list[dict]], now: datetime | None = None
) -> list[queue.Item]:
    asked = spikes.keys(answers.state_dir(), feature.project["id"])
    found = []
    for key, session in sorted(fleet.spikes(read.sessions).items()):
        if key in asked and _prompting(session, gaps.get(key, [])):
            wait = session.waiting_for
            if wait in (None, "permission", fleet.PERMISSION):
                wait = "a permission prompt"
            title = f"the {spikes.name(answers.state_dir(), key)} spike"
            lines = [f"{title} waits on {wait}", f"claude attach {session.id}"]
            ask = [f"decide context {queue.PROMPT} {session.id}"]
            at = session.since or session.started_at
            item = queue.Item(queue.PROMPT, queue.SPIKE_RANK, key, title, at, 0, lines, ask)
            seen = [at, *(g["at"] for g in gaps.get(key, [])[-1:] if isinstance(g.get("at"), str))]
            put_off = fleet.put_off(session, max(seen, key=epoch), now.timestamp() if now is not None else None)
            found.append(replace(item, put_off=put_off))
    return found


def _prompting(session: fleet.Session, held: list[dict]) -> bool:
    if not fleet.alive(session):
        return False
    if session.waiting_for:
        return True
    if session.state != fleet.BLOCKED or not held or held[-1].get("event") not in blocked.PROMPTS:
        return False
    since = session.since or session.started_at
    at = held[-1].get("at")
    return bool(since and isinstance(at, str) and at) and epoch(at) >= epoch(since) - blocked.SLACK


def _added(feature: Feature, at: str) -> list[queue.Item]:
    if features.replanning(feature):
        return []
    gaps = [gap for story in feature.live for gap in approval.added_gaps(feature, story)]
    return [_planning_item(feature, line, at, state=state) for state, line in sorted(gaps)[:1]]


def _planning_item(
    feature: Feature, line: str, at: str, rank: int = 3, state: str = queue.ASKS, gap: str = ""
) -> queue.Item:
    name = feature.project["name"]
    lines = [line, gap] if gap else [line]
    return queue.Item("planning", rank, name, name, at, 0, lines, [queue.FEATURE_SKILL], state=state)


def _feature_records(feature: Feature) -> list[Record]:
    return [r for s in feature.live for r in feature.records.get(s["id"], [])]


def _feature_proposals(feature: Feature) -> list[Record]:
    records = _feature_records(feature)
    return [p for p in asks.open_proposals(records) if queue.of_feature(records, p.subject)]


def _findings(feature: Feature) -> list[queue.Item]:
    records = _feature_records(feature)
    project, name = feature.project["id"], feature.project["name"]
    found = []
    for proposal in _feature_proposals(feature):
        if not queue.is_head(records, proposal.subject):
            continue
        lines = [name, *queue.finding_lines(records, proposal.subject)]
        next = [f"decide context finding {project} --finding {proposal.subject}"]
        found.append(queue.Item(review.DECISION, 1, name, name, proposal.at, 0, lines, next))
    return found


def _cap(feature: Feature) -> list[queue.Item]:
    project, name = feature.project["id"], feature.project["name"]
    latest = queue.capped(_feature_records(feature), f"{project}:feature")
    if latest is None:
        return []
    lines = [f"{review.CAP} feature review rounds left a P1 open"]
    next = [f"decide context review-cap {project} --stage feature"]
    return [queue.Item(review.DECISION, 1, name, name, latest.at, 0, lines, next)]


def _planning(store: Store, team: str, feature: Feature, at: str, asking: Mapping[str, str]) -> list[queue.Item]:
    if not features.replanning(feature):
        return []
    gaps = approval.split(store, team, feature)
    if gaps.asks:
        return [_planning_item(feature, gaps.asks[0], at)]
    if gaps.planning:
        return [_waiting_on_hands(feature, gaps.planning, at, asking)]
    if gaps.waits:
        named = spikes.name(answers.state_dir(), gaps.waits[0])
        return [_planning_item(feature, f"planning, waiting on the {named} spike", at, state=queue.WAITING)]
    if gaps.covered:
        return []
    return [_planning_item(feature, queue.REAPPROVE if feature.reapproval_due else queue.READY, at)]


# A draft hand that asks the person holds its planning line; the person answers the hand's item first.
def _waiting_on_hands(feature: Feature, found: list[str], at: str, asking: Mapping[str, str]) -> queue.Item:
    held = {f"{ref}: {drafts.WRITING}": f"{ref}: its draft waits on its {kind} item" for ref, kind in asking.items()}
    actionable = [line for line in found if not line.endswith(f": {drafts.WRITING}")]
    if not any(line in held for line in found):
        return _planning_item(feature, "planning", at, state=queue.PLANNING, gap=found[0])
    if actionable:
        return _planning_item(feature, "planning", at, state=queue.PLANNING, gap=actionable[0])
    line = next(held[line] for line in found if line in held)
    return _planning_item(feature, line, at, BEHIND_HAND, queue.WAITING)


def _spikes(
    store: Store,
    feature: Feature,
    read: fleet.Fleet,
    restarts: Mapping[str, int],
    failures: Mapping[str, int],
    idle: frozenset[str],
    quiet: frozenset[str],
    now: datetime | None,
    prompted: set[str],
) -> list[queue.Item]:
    if feature.stories and features.phase(feature) is not Phase.PLANNING:
        return []
    project = feature.project["id"]
    found, answered, unread = [], set(), sections.unread(store, feature)
    for document in spikes.answered(store, feature):
        key = spikes.key_of(project, document) or ""
        answered.add(key)
        if key not in unread:
            continue
        lines, next = [f"spike answered, read it: {document['title']}"], [document["url"], queue.FEATURE_SKILL]
        title, when = document["title"], document["at"]
        item = queue.Item(queue.SPIKE, queue.SPIKE_RANK, key, title, when, 0, lines, next, state=queue.PLANNING)
        found.append(item)
    if feature.stories:
        return found
    boxes = timebox.held()
    waiting = timebox.items(boxes, feature, answered, now) if now is not None else []
    found += waiting
    held = {i.ref for i in waiting} | timebox.stopped(boxes)
    if read.note:
        return found
    asked = spikes.keys(answers.state_dir(), project)
    for key, session in sorted(fleet.spikes(read.sessions).items()):
        next, at = [f"claude attach {session.id}"], session.since or session.started_at
        if key not in asked:
            continue
        if key in prompted:
            continue
        if key in answered or key in held or key in quiet or restarts.get(key) == 0:
            continue
        elif key in idle and turns.failed_turn(failures.get(key, 0)):
            continue
        elif fleet.failed(session) or key in idle:
            title = f"the {spikes.name(answers.state_dir(), key)} spike"
            lines = [f"{title} is {'idle' if key in idle else session.state} with no answer document"]
            ask = [f"decide context {stalls.STALLED} {key}", *next]
            found.append(queue.Item(stalls.STALLED, queue.SPIKE_RANK, key, title, at, 0, lines, ask))
    return found
