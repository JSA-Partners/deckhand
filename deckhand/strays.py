from __future__ import annotations

from deckhand import features, ops, startable
from deckhand.actions import Heal
from deckhand.features import Feature
from deckhand.store import Store, shared
from deckhand.store.shared import Shared

NOUNS = {features.APPROVAL: "approval", "crew-join": "crew join", "feature-review": "review outcome"}


def found(store: Store, feature: Feature) -> list[Shared]:
    if feature.issues is None or not feature.live:
        return []
    won = shared.winners(store.project_records(feature.project["id"]))
    return [row for key, row in sorted(won.items()) if row.issue not in feature.issues and not _covered(feature, row)]


def _covered(feature: Feature, row: Shared) -> bool:
    held = feature.shared.get((row.record.kind, row.record.subject))
    return held is not None and held.seq >= row.version


def heals(store: Store, feature: Feature, me: str | None) -> list[Heal]:
    own = [row for row in found(store, feature) if me is not None and row.by == me]
    if not own:
        return []
    anchor = features.anchor(store, feature)
    project, name = feature.project["id"], feature.project["name"]
    return [Heal(project, name, row.issue, anchor["id"], anchor["identifier"], row.record) for row in own]


def notes(store: Store, feature: Feature, me: str | None) -> list[str]:
    name = feature.project["name"]
    return [
        f"{name}'s {NOUNS[row.record.kind]} was on {_ref(store.issue(row.issue))}, which left the feature; "
        "only its writer's engine writes it again"
        for row in found(store, feature)
        if me is not None and row.by != me
    ]


# Until the record that left is written again, the feature only looks like it is planning.
def guarded(store: Store, feature: Feature, works: list[startable.Work]) -> list[startable.Work]:
    if not found(store, feature):
        return works
    return [work for work in works if work.kind != startable.DRAFT]


# A captain's write since the read can make a story look gone, so the story is read again before the write.
def heal(store: Store, held: Heal) -> str | None:
    story = store.issue(held.left)
    if story is not None and story["project"] == held.project:
        return None
    ops.ensure_record(store, held.anchor, held.record)
    named = f"{held.feature}'s {NOUNS[held.record.kind]}"
    return f"{named} was on {_ref(story)}, which left the feature; it is written again on {held.anchor_ref}"


def _ref(story: dict | None) -> str:
    return story["identifier"] if story is not None else "a deleted story"
