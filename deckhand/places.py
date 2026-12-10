from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from deckhand import config, review, texts
from deckhand.step import Refusal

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


# A removed worktree leaves only its clone's .git, so a path under .worktrees is never shown from the clone.
def _root(path: Path) -> Path | None:
    found = next((folder for folder in path.parents if (folder / ".git").exists()), None)
    if ".worktrees" not in path.parts or (found is not None and ".worktrees" in found.parts):
        return found
    at = path.parts.index(".worktrees")
    return Path(*path.parts[: at + 2]) if len(path.parts) > at + 2 else None


# A finding saved before findings were placed holds an absolute path, shown from its clone or worktree root.
def shown(raw: str, clones: Mapping[str, Path] | None = None) -> tuple[str, str]:
    if not os.path.isabs(raw):
        return "", raw
    try:
        known = config.local().clones if clones is None else clones
    except Refusal:
        known = {}
    path = Path(raw).resolve()
    label = next((label for label, clone in known.items() if path.is_relative_to(clone.resolve())), "")
    root = _root(path)
    return label, path.relative_to(root).as_posix() if root is not None else path.name
