from __future__ import annotations

from urllib.parse import urlparse

from deckhand import features, ops, startable
from deckhand.actions import Heal
from deckhand.features import Feature, Phase
from deckhand.linear.client import LinearError
from deckhand.records import Record, epoch
from deckhand.store import Store, shared
from deckhand.store.shared import Shared

NOUNS = {features.APPROVAL: "approval", "crew-join": "crew join", "feature-review": "review outcome"}


def found(store: Store, feature: Feature) -> list[Shared]:
    if feature.issues is None or not feature.live:
        return []
    won = shared.winners(store.project_records(feature.project["id"]))
    return [row for key, row in sorted(won.items()) if row.issue not in feature.issues and not _covered(feature, row)]


# A crew member whose cache never held the stray writes at a lower version, yet its record is the newer one.
def _covered(feature: Feature, row: Shared) -> bool:
    held = feature.shared.get((row.record.kind, row.record.subject))
    return held is not None and (held.seq >= row.version or _written(held) > _written(row.record))


def _written(record: Record) -> float:
    return epoch(record.at) if record.at else 0.0


# A heal waiting in the outbox already outranks the record that left, so it is not written again each tick.
def heals(store: Store, feature: Feature, me: str | None) -> list[Heal]:
    if me is None or features.phase(feature) is Phase.RELEASED:
        return []
    queued = store.project_queued(feature.project["id"])
    own = [
        row
        for row in found(store, feature)
        if row.by == me and queued.get((row.record.kind, row.record.subject), 0) < row.version
    ]
    if not own:
        return []
    anchor = features.anchor(store, feature)
    project, name = feature.project["id"], feature.project["name"]
    return [
        Heal(project, name, row.issue, _ref(row.url), anchor["id"], anchor["identifier"], row.record) for row in own
    ]


def notes(store: Store, feature: Feature, me: str | None) -> list[str]:
    name = feature.project["name"]
    return [
        f"{name}'s {NOUNS[row.record.kind]} was on {_ref(row.url)}, which left the feature; "
        "only its writer's engine writes it again"
        for row in found(store, feature)
        if me is not None and row.by != me
    ]


# Only an approval decides the phase, and a fresh approval by any crew member outranks the one that left.
def guarded(store: Store, feature: Feature, works: list[startable.Work]) -> list[startable.Work]:
    if not any(row.record.kind == features.APPROVAL for row in found(store, feature)):
        return works
    return [work for work in works if work.kind != startable.DRAFT]


# A trashed story keeps its project but is gone from the read, so only a live story back in the feature is skipped.
def heal(store: Store, held: Heal) -> str | None:
    named = f"{held.feature}'s {NOUNS[held.record.kind]}"
    try:
        story = store.issue(held.left)
    except LinearError as error:
        return (
            f"Linear did not read {held.left_ref} yet, so {named} is not written again: {error.code}: {error.message}"
        )
    if story is not None and story["project"] == held.project and not story["archived"]:
        return f"{named} is on {held.left_ref}, which is in the feature again; it is not written again"
    ops.ensure_record(store, held.anchor, held.record)
    key = (held.record.kind, held.record.subject)
    left = f"{named} was on {held.left_ref}, which left the feature"
    if store.project_queued(held.project).get(key, 0) > _landed(store, held, key):
        return f"{left}; it is queued for {held.anchor_ref} until Linear takes it"
    return f"{left}; it is written again on {held.anchor_ref}"


# A heal takes a version above every cached and queued one, so an older queued row of the key never means it waits.
def _landed(store: Store, held: Heal, key: tuple[str, str]) -> int:
    rows = store.project_records(held.project)
    return max(
        (row.version for row in rows if row.issue == held.anchor and (row.record.kind, row.record.subject) == key),
        default=0,
    )


# The snapshot's URL is the story's own Linear URL, so naming the story costs no read.
def _ref(url: str) -> str:
    parts = urlparse(url).path.split("/")
    return parts[parts.index("issue") + 1] if "issue" in parts[:-1] else "a story that left"
