from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from deckhand import queue, startable
from deckhand.features import Feature
from deckhand.store import Store

POLICY = "policy"
POLICY_LINE = "its stories do not start until it is fixed"
CLONE = "clone"
NO_CLONE = "{refs} cannot start: this machine has no clone of {label}"
NO_LABEL = "{refs} cannot start: no repository is named on it; give it its repository label in Linear"
CLONE_IT = "clone it, then run /deckhand:setup to name its folder"
TRUST = "trust"
UNTRUSTED = "untrusted:"


def policy_items(feature: Feature | None, clones: Mapping[str, Path], broken: Mapping[Path, str]) -> list[queue.Item]:
    stories = feature.live if feature is not None else []
    named = sorted({label for s in stories for label in s["labels"] if label in clones and clones[label] in broken})
    return [
        queue.Item(POLICY, queue.POLICY_RANK, label, f"clone {label}", "", 0, [broken[clones[label]], POLICY_LINE], [])
        for label in named
    ]


# Only the person can clone a repository here, so the story it keeps from starting is told, never asked.
def missing_items(
    store: Store, feature: Feature | None, me: str | None, clones: Mapping[str, Path]
) -> list[queue.Item]:
    if feature is None or me is None:
        return []
    refs: dict[str, list[str]] = {}
    for story in startable.unclonable(store, feature, me, clones):
        refs.setdefault(", ".join(story["labels"]), []).append(story["identifier"])
    found = []
    for label, named in sorted(refs.items()):
        said = (NO_CLONE if label else NO_LABEL).format(refs=", ".join(named), label=label)
        lines = [said, CLONE_IT] if label else [said]
        found.append(queue.Item(CLONE, queue.POLICY_RANK, label or named[0], f"clone {label}", "", 0, lines, []))
    return found


# A clone Claude Code refused to start a hand in; only the person accepts its trust, outside deckhand.
def trust_items(rows: Mapping[str, dict], clones: Mapping[str, Path]) -> list[queue.Item]:
    labels = {path: label for label, path in clones.items()}
    found = []
    for key in sorted(rows):
        folder = Path(key.removeprefix(UNTRUSTED))
        if folder not in labels:
            continue
        lines = [f"Claude Code does not trust {folder} yet", f"open claude in {folder} once and accept"]
        found.append(queue.Item(TRUST, queue.POLICY_RANK, labels[folder], f"clone {labels[folder]}", "", 0, lines, []))
    return found
