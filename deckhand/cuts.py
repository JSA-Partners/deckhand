from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from deckhand import asks, claims, clock, features, fleet, ops, projects, settings, versions
from deckhand.actions import ClosePull, Stop
from deckhand.features import Feature
from deckhand.linear.client import LinearError
from deckhand.records import Record, epoch
from deckhand.step import Refusal
from deckhand.store import Store

KIND = "story-cut"
RESHAPED = "reshaped"
AUTHOR = "person:cut"
WHY = ("missed_by", "for", "into")
PULL_CLOSED = "pull-closed"
DISCOVERED_KIND = versions.ADDED
DISCOVERED = frozenset({DISCOVERED_KIND})


def subject(project: str, story: str) -> str:
    return f"{project}:{story}"


def of(team_records: list[Record], project: str) -> list[Record]:
    return [r for r in team_records if r.kind == KIND and r.subject.startswith(f"{project}:")]


def open_stories(feature: Feature) -> list[dict]:
    return [s for s in feature.live if not features.finished(s)]


def cut_from(team_records: Mapping[tuple[str, str], Record], project: str, story: str) -> bool:
    return (KIND, subject(project, story)) in team_records


# A story moved back into a feature it was cut from starts no hand there, so the person is told why it waits.
def returned(feature: Feature, team_records: Mapping[tuple[str, str], Record]) -> list[str]:
    name, project = feature.project["name"], feature.project["id"]
    return [
        f"{s['identifier']} was cut from {name} and is back in it, so it starts no hand there"
        for s in open_stories(feature)
        if cut_from(team_records, project, s["id"])
    ]


# A hand started after its story's cut is the fresh one it was given, so only an older hand is held back.
def left_since(team_records: Mapping[tuple[str, str], Record], issue: str, session: fleet.Session) -> bool:
    held = [r for r in team_records.values() if r.kind == KIND and r.subject.partition(":")[2] == issue]
    return any(before(session, r, r.data.get("cause") == RESHAPED) for r in held)


def drop(store: Store, story: dict) -> None:
    store.set_issue_project(story["id"], None)


def _label(store: Store, story: dict) -> str:
    group = set(store.repository_labels(story["team"]))
    return next((label for label in story["labels"] if label in group), "")


def missed(records: list[Record]) -> str | None:
    found = [r for r in since_reshape(records, DISCOVERED) if r.kind == DISCOVERED_KIND]
    latest = max(found, key=_at, default=None)
    return str(latest.data.get("missed_by", "")) if latest is not None else None


def note(store: Store, team: str, feature: Feature, story: dict, cause: str, by: str, version: str, **why: str) -> None:
    from deckhand import learning

    records = feature.records.get(story["id"], [])
    claim = claims.latest(records)
    data = {
        "ref": story["identifier"],
        "title": story["title"],
        "feature": feature.project["name"],
        "cause": cause,
        **{name: why.get(name, "") for name in WHY},
        "branch": str(claim.data.get("branch", "")) if claim is not None else "",
        "assignee": story["assignee"] or "",
        "label": _label(store, story),
        "plannable": learning.lenses(since_reshape(records, frozenset({learning.PLANNABLE}))),
        "missed": missed(records) or "",
        "by": by,
    }
    record = Record(KIND, subject(feature.project["id"], story["id"]), version, AUTHOR, data)
    ops.ensure_record(store, settings.issue_id(team), record)


# A feature left with no Done story has nothing to release, so it leaves every read and its documents stay.
def retire(store: Store, team: str, feature: Feature, notes: list[str] | None = None) -> None:
    project = store.project(feature.project["id"])
    if project is None or any(features.done(s) for s in features.viewed(store, project["id"])):
        return
    clock.stop(store, team, project)
    if features.FEATURE_LABEL in project["labels"]:
        labels = sorted(set(project["labels"]) - {features.FEATURE_LABEL})
        store.set_project_labels(project["id"], labels)
    # The feature leaves every read once unlabeled, so a refused Canceled is said once and never retried.
    note = projects.best_effort(store, project, projects.CANCELED, (Refusal, LinearError))
    if note is not None and notes is not None:
        notes.append(note)


def cut(
    store: Store,
    team: str,
    feature: Feature,
    cause: str,
    by: str,
    nonce: str,
    notes: list[str] | None = None,
    **why: str,
) -> list[dict]:
    held = open_stories(feature)
    for story in held:
        note(store, team, feature, story, cause, by, nonce, **why)
        drop(store, story)
    retire(store, team, feature, notes)
    return held


def reshaped_name(name: str) -> str:
    return f"{name} (reshaped)"


def reshape(
    store: Store, team: str, feature: Feature, by: str, nonce: str, notes: list[str] | None = None
) -> tuple[str, list[dict]]:
    held = open_stories(feature)
    if not held:
        return "", []
    project, name = feature.project["id"], feature.project["name"]
    description = f"Reference (not a decision):\n- {features.describe(feature.project)}"
    key = f"{team}:reshaped:{project}:{nonce}"
    into = ops.ensure_project(
        store, key, features.PURPOSE, team, reshaped_name(name), description, [features.FEATURE_LABEL]
    )
    for story in held:
        note(store, team, feature, story, "reshaped", by, nonce, into=into)
        ops.ensure_record(store, story["id"], Record(RESHAPED, into, nonce, AUTHOR, {"from": project, "by": by}))
        store.set_issue_project(story["id"], into)
    retire(store, team, feature, notes)
    return into, held


def _at(record: Record) -> float:
    return epoch(record.at) if record.at else 0.0


def since_reshape(records: list[Record], kinds: frozenset[str]) -> list[Record]:
    latest = max((_at(r) for r in records if r.kind == RESHAPED), default=None)
    if latest is None:
        return records
    return [r for r in records if r.kind not in kinds or _at(r) >= latest]


def after_reshape(records: list[Record]) -> list[Record]:
    return since_reshape(records, frozenset({asks.HAND_START}))


def actions(
    team_records: Mapping[tuple[str, str], Record],
    me: str,
    hands: Mapping[str, fleet.Session],
    clones: Mapping[str, Path],
    closed: frozenset[str],
) -> list[Stop | ClosePull]:
    stops: dict[str, Stop] = {}
    pulls: dict[str, ClosePull] = {}
    for record in sorted((r for r in team_records.values() if r.kind == KIND), key=_at):
        data, story = record.data, record.subject.partition(":")[2]
        ref, name = str(data.get("ref", "")), str(data.get("feature", ""))
        reshaped = data.get("cause") == RESHAPED
        session = hands.get(ref)
        if session is not None and fleet.alive(session) and before(session, record, reshaped):
            line = f"{ref} moved to {reshaped_name(name)}" if reshaped else f"{ref} was cut from {name}"
            stops[ref] = Stop(fleet.hand_name(ref), session.id, line, say=line)
        branch, clone = str(data.get("branch", "")), clones.get(str(data.get("label", "")))
        if not reshaped and data.get("assignee") == me and branch and story not in closed and clone is not None:
            pulls[story] = ClosePull(f"pull:{ref}", story, ref, name, clone, branch)
    return [*stops.values(), *pulls.values()]


# A hand started after the record is the fresh one its story was given, so it is left running.
def before(session: fleet.Session, record: Record, reshaped: bool) -> bool:
    if not session.started_at:
        return not reshaped
    return epoch(session.started_at) < _at(record)
