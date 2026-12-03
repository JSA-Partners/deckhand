from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from deckhand import (
    answers,
    asks,
    clock,
    crew,
    features,
    fleet,
    planning,
    queue,
    review,
    review_gaps,
    sections,
    spikes,
    stalls,
    timebox,
    turns,
)
from deckhand.features import Feature, Phase
from deckhand.records import Record
from deckhand.store import Store


# A crew member who did not plan the feature answers its decision items and its approval, never its planning.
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
) -> list[queue.Item]:
    if role not in (crew.CREWS, crew.PLANS):
        return []
    at = clock.since(store, team, feature.project)
    planned = _planning(store, team, feature, at)
    if role == crew.CREWS:
        return _decisions(feature, at) + [i for i in planned if i.lines[0] in (queue.READY, queue.REAPPROVE)]
    cap = _cap(feature) if features.replanning(feature) else []
    found = _findings(feature) + cap + planned
    if features.phase(feature) is Phase.BUILDING:
        return found
    restarts, failures = counts
    return found + _spikes(store, feature, read, restarts, failures, idle, quiet, now)


def _decisions(feature: Feature, at: str) -> list[queue.Item]:
    gaps = features.decision_gaps(feature) if features.replanning(feature) else []
    return [_planning_item(feature, gaps[0], at)] if gaps else []


def _planning_item(feature: Feature, line: str, at: str) -> queue.Item:
    name = feature.project["name"]
    return queue.Item("planning", 3, name, name, at, 0, [line], [queue.FEATURE_SKILL])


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
        lines = [name, *queue.finding_lines(records, proposal.subject)]
        next = [f"decide context finding {project} --finding {proposal.subject}"]
        found.append(queue.Item(review.DECISION, 1, name, name, proposal.at, 0, lines, next))
    return found


def _cap(feature: Feature) -> list[queue.Item]:
    project, name = feature.project["id"], feature.project["name"]
    latest = queue.capped(_feature_records(feature), f"{project}:feature")
    if latest is None:
        return []
    lines = ["three feature review rounds left a P1 open"]
    next = [f"decide context review-cap {project} --stage feature"]
    return [queue.Item(review.DECISION, 1, name, name, latest.at, 0, lines, next)]


def _planning(store: Store, team: str, feature: Feature, at: str) -> list[queue.Item]:
    if not features.replanning(feature):
        return []
    held = features.review_outcome(feature)
    asked = {p.id for p in held.p1 if p.proposed or held.capped}
    typed = features.review_gap_list(store, feature)
    shown = [g for g in typed if not (g.kind == review_gaps.P1_KIND and g.id in asked)]
    plain = features.plain_gaps(store, team, feature)
    covered = len(shown) < len(typed)
    found = [*plain, *(g.person for g in shown)] or (
        [] if covered else [queue.REAPPROVE if feature.reapproval_due else queue.READY]
    )
    return [_planning_item(feature, found[0], at)] if found else []


def _spikes(
    store: Store,
    feature: Feature,
    read: fleet.Fleet,
    restarts: Mapping[str, int],
    failures: Mapping[str, int],
    idle: frozenset[str],
    quiet: frozenset[str],
    now: datetime | None,
) -> list[queue.Item]:
    if feature.stories and features.phase(feature) is not Phase.PLANNING:
        return []
    project = feature.project["id"]
    found, answered = [], set()
    facts, linked = planning.saved_at(store, feature, "Facts"), _linked(store, feature)
    for document in spikes.answered(store, feature):
        key = spikes.key_of(project, document) or ""
        answered.add(key)
        if facts is not None and facts > document["at"] and key in linked:
            continue
        lines = [f"spike answered, read it: {document['title']}"]
        found.append(
            queue.Item(
                queue.SPIKE, queue.SPIKE_RANK, key, document["title"], document["at"], 0, lines, [document["url"]]
            )
        )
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
        next = [f"claude attach {session.id}"]
        if key not in asked:
            continue
        if fleet.alive(session) and session.waiting_for:
            lines = [f"{session.name} waits on {session.waiting_for}", *next]
            ask = [f"decide context {queue.PROMPT} {session.id}"]
            found.append(
                queue.Item(queue.PROMPT, queue.SPIKE_RANK, key, session.name, session.started_at, 0, lines, ask)
            )
        elif key in answered or key in held or key in quiet or restarts.get(key) == 0:
            continue
        elif key in idle and turns.failed_turn(failures.get(key, 0)):
            continue
        elif fleet.failed(session) or key in idle:
            lines = [f"{session.name} is {'idle' if key in idle else session.state} with no answer document"]
            found.append(
                queue.Item(stalls.STALLED, queue.SPIKE_RANK, key, session.name, session.started_at, 0, lines, next)
            )
    return found


# An answer is read once a Facts saved after it names its key; a Facts saved for other reasons leaves it unread.
def _linked(store: Store, feature: Feature) -> set[str]:
    body = planning.section(store, feature, "Facts")
    held = sections.data(body) if body is not None else None
    found = held.get("facts") if held is not None else None
    return {f.get("spike") for f in found if isinstance(f, dict)} if isinstance(found, list) else set()
