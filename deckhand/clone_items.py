from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from deckhand import queue
from deckhand.features import Feature

POLICY = "policy"
POLICY_LINE = "its stories do not start until it is fixed"
TRUST = "trust"
UNTRUSTED = "untrusted:"


def policy_items(feature: Feature | None, clones: Mapping[str, Path], broken: Mapping[Path, str]) -> list[queue.Item]:
    stories = feature.live if feature is not None else []
    named = sorted({label for s in stories for label in s["labels"] if label in clones and clones[label] in broken})
    return [
        queue.Item(POLICY, queue.POLICY_RANK, label, f"clone {label}", "", 0, [broken[clones[label]], POLICY_LINE], [])
        for label in named
    ]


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
