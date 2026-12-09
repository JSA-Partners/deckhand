from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from deckhand import config, review, texts

PLAN, CHANGE = "plan", "change"


def _within(clone: Path, path: Path) -> str | None:
    parts = path.relative_to(clone).parts
    if parts[:1] != (".worktrees",):
        return path.relative_to(clone).as_posix()
    trees = (clone.joinpath(*parts[:n]) for n in range(2, len(parts)))
    tree = next((tree for tree in trees if (tree / ".git").exists()), None)
    return path.relative_to(tree).as_posix() if tree else None


# A worktree's branch may hold a slash, so its root is the folder that holds the .git file.
def placer(
    home: tuple[str, Path] | None, stage: str, state: Path, clones: Mapping[str, Path] | None = None
) -> review.Place:
    known = {**(config.local().clones if clones is None else clones), **dict([home] if home else [])}
    roots = sorted(((label, clone.resolve()) for label, clone in known.items()), key=lambda root: -len(root[1].parts))
    saved, folder = (CHANGE, state) if stage == "branch" else (PLAN, state / texts.FOLDER)

    def place(raw: str) -> tuple[str, str] | None:
        if not os.path.isabs(raw):
            return ("", raw) if raw in (PLAN, CHANGE) else (home[0] if home else "", raw)
        path = Path(raw).resolve()
        if path.is_relative_to(folder.resolve()):
            return "", saved
        label, clone = next(((label, clone) for label, clone in roots if path.is_relative_to(clone)), ("", None))
        within = _within(clone, path) if clone else None
        return (label, within) if within else None

    return place
