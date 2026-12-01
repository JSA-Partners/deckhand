from __future__ import annotations

from deckhand import asks, claims, features, ops, settings
from deckhand.features import Feature
from deckhand.records import Record, epoch
from deckhand.store import Store

KIND = "story-cut"
RESHAPED = "reshaped"
AUTHOR = "person:cut"
WHY = ("missed_by", "for", "into")


def subject(project: str, story: str) -> str:
    return f"{project}:{story}"


def of(team_records: list[Record], project: str) -> list[Record]:
    return [r for r in team_records if r.kind == KIND and r.subject.startswith(f"{project}:")]


def open_stories(feature: Feature) -> list[dict]:
    return [s for s in feature.live if s["state"] not in features.FINISHED]


def drop(store: Store, story: dict) -> None:
    store.set_issue_project(story["id"], None)


def _label(store: Store, team: str, story: dict) -> str:
    group = set(store.repository_labels(team))
    return next((label for label in story["labels"] if label in group), "")


def note(store: Store, team: str, feature: Feature, story: dict, cause: str, by: str, version: str, **why: str) -> None:
    claim = claims.latest(feature.records.get(story["id"], []))
    data = {
        "ref": story["identifier"],
        "title": story["title"],
        "cause": cause,
        **{name: why.get(name, "") for name in WHY},
        "branch": str(claim.data.get("branch", "")) if claim is not None else "",
        "assignee": story["assignee"] or "",
        "label": _label(store, team, story),
        "plannable": [],
        "by": by,
    }
    record = Record(KIND, subject(feature.project["id"], story["id"]), version, AUTHOR, data)
    ops.ensure_record(store, settings.issue_id(team), record)


# A feature left with no Done story has nothing to release, so it leaves every read and its documents stay.
def retire(store: Store, feature: Feature) -> None:
    project = store.project(feature.project["id"])
    if project is None or any(s["state"] == "Done" for s in store.project_issues(project["id"])):
        return
    ops.ensure_project_dates(store, project["id"], None, None)
    if features.FEATURE_LABEL in project["labels"]:
        labels = sorted(set(project["labels"]) - {features.FEATURE_LABEL})
        store.set_project_labels(project["id"], labels)


def cut(store: Store, team: str, feature: Feature, cause: str, by: str, nonce: str, **why: str) -> list[dict]:
    held = open_stories(feature)
    for story in held:
        note(store, team, feature, story, cause, by, nonce, **why)
        drop(store, story)
    retire(store, feature)
    return held


def reshape(store: Store, team: str, feature: Feature, by: str, nonce: str) -> tuple[str, list[dict]]:
    held = open_stories(feature)
    if not held:
        return "", []
    project, name = feature.project["id"], feature.project["name"]
    description = f"Reference (not a decision):\n- {features.describe(feature.project)}"
    key = f"{team}:reshaped:{project}:{nonce}"
    into = ops.ensure_project(
        store, key, features.PURPOSE, team, f"{name} (reshaped)", description, [features.FEATURE_LABEL]
    )
    for story in held:
        note(store, team, feature, story, "reshaped", by, nonce, into=into)
        ops.ensure_record(store, story["id"], Record(RESHAPED, into, nonce, AUTHOR, {"from": project, "by": by}))
        store.set_issue_project(story["id"], into)
    retire(store, feature)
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
