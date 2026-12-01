from __future__ import annotations

from collections.abc import Iterable

from deckhand import features
from deckhand.store import Store


def anchors(store: Store, subjects: Iterable[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for id in sorted({subject.partition(":")[0] for subject in subjects}):
        project = store.project(id)
        if project is None:
            continue
        feature = features.Feature(project, store.project_issues(id))
        if feature.live:
            found[id] = features.anchor(store, feature)["id"]
    return found
