from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

from deckhand import chores, config, features, git, ops, order
from deckhand.features import Feature
from deckhand.hosts import SEMVER
from deckhand.reading import Reading
from deckhand.records import Record, epoch
from deckhand.step import Refusal
from deckhand.store import Store
from deckhand.store.state import LocalState

FIRST_RUN = "first-run"
MERGED_BEFORE = "merged before deckhand first ran on this machine"
WORKTREES = Path(".claude") / "worktrees"
SETTINGS = Path(".claude") / "settings.json"
MARKER = "DECKHAND_PROJECT"
ROOT = Path(__file__).resolve().parent.parent
RESTART = "deckhand {new} is installed and this engine runs {old}: press q, then start the engine again"
LINE = (
    "clone {label} has deckhand 5.x work in .claude/worktrees ({names}): finish or park it on 5.1.2 first"
    " (see Upgrading from 5.x in the README); 6.0 starts nothing for it"
)


def _cached(home: Path) -> bool:
    xdg = os.environ.get("XDG_CACHE_HOME")
    return any(place.is_dir() for place in ([Path(xdg) / "deckhand"] if xdg else []) + [home / ".cache" / "deckhand"])


def _ran_here(clone: Path, runner: git.Runner) -> bool:
    if git.call(["git", "for-each-ref", "refs/deckhand"], clone, runner).strip():
        return True
    try:
        return MARKER in (clone / SETTINGS).read_text(encoding="utf-8")
    except OSError:
        return False


def _worktrees(clone: Path, runner: git.Runner) -> list[str]:
    listing = git.call(["git", "worktree", "list", "--porcelain"], clone, runner)
    under = (clone / WORKTREES).resolve()
    paths = [Path(line[len("worktree ") :]).resolve() for line in listing.splitlines() if line.startswith("worktree ")]
    return sorted(str(path.relative_to(under)) for path in paths if path.is_relative_to(under) and path != under)


def legacy(clones: Mapping[str, Path], home: Path, runner: git.Runner = git.run) -> list[str]:
    cached = _cached(home)
    found = []
    for label, clone in sorted(clones.items()):
        try:
            if not (cached or _ran_here(clone, runner)):
                continue
            names = _worktrees(clone, runner)
        except (git.GitError, OSError):
            continue
        if names:
            found.append(LINE.format(label=label, names=", ".join(names)))
    return found


def first_run(state: LocalState, now: str) -> str:
    held = state.get(FIRST_RUN)
    if held is not None and isinstance(held.get("at"), str):
        return held["at"]
    state.put(FIRST_RUN, {"at": now})
    return now


def start(state: LocalState, now: str, runner: git.Runner) -> tuple[str, list[str]]:
    try:
        known = state.get(FIRST_RUN) is not None
        mark = first_run(state, now)
    except (Refusal, OSError):
        return "", []
    if known:
        return mark, []
    try:
        return mark, legacy(config.local().clones, Path.home(), runner)
    except (Refusal, OSError):
        return mark, []


def merged_before(features: Iterable[Feature], me: str, since: str) -> list[tuple[str, Record]]:
    found = []
    for feature in features:
        for story in feature.live:
            records = feature.records.get(story["id"], [])
            done = story["state"] == order.DONE and story.get("completed_at")
            if story["assignee"] != me or not done or epoch(story["completed_at"]) >= epoch(since):
                continue
            if chores.open_chores(story, records):
                found += [(story["id"], record) for record in chores.hand_over(story, records, "", MERGED_BEFORE)]
    return found


def settle(store: Store, found: Reading | None, since: str) -> Reading | None:
    if found is None or found.me is None or not since:
        return found
    written = merged_before(found.held, found.me, since)
    for story, record in written:
        ops.ensure_record(store, story, record)
    if not written:
        return found
    fresh = {story: store.records(story) for story, _ in written}

    def kept(feature: Feature) -> Feature:
        ids = {s["id"] for s in feature.stories}
        return features.refreshed(feature, {**feature.records, **{k: v for k, v in fresh.items() if k in ids}})

    feature = kept(found.feature) if found.feature is not None else None
    return replace(found, feature=feature, chores=[kept(f) for f in found.chores])


def _semver(name: str) -> tuple[int, ...]:
    return tuple(int(part) for part in name.split("."))


def newest_installed(root: Path) -> str | None:
    versions = root.parent
    if not (SEMVER.match(root.name) and versions.name == "deckhand" and versions.parent.parent.name == "cache"):
        return None
    try:
        names = [
            place.name
            for place in versions.iterdir()
            if SEMVER.match(place.name)
            and not (place / ".orphaned_at").exists()
            and os.access(place / "bin" / "deckhand", os.X_OK)
        ]
    except OSError:
        return None
    return max(names, key=_semver, default=None)


def newer(root: Path, running: str) -> str | None:
    newest = newest_installed(root) if SEMVER.match(running) else None
    return newest if newest is not None and _semver(newest) > _semver(running) else None
