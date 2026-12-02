from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import claims, fleet, git, queue
from deckhand.actions import Launch, Remove, Stop
from deckhand.records import Record
from deckhand.store.state import HandRow

if TYPE_CHECKING:
    from deckhand.features import Feature

IN_PROGRESS = "In Progress"
STOPPED = "reassigned"


def elsewhere_owned(story: dict, me: str) -> bool:
    return story["assignee"] not in (None, me)


# The same operator's other machine holds it; a latest claim by someone else means it was handed over.
def held_elsewhere(story: dict, records: list[Record], me: str) -> bool:
    if story["state"] != IN_PROGRESS or story["assignee"] != me or queue.last_start(records) is not None:
        return False
    latest = claims.latest(records)
    return latest is None or latest.data.get("by") == me


# The assignee alone decides, so the loser of a claim race stops even when its claim record wins.
def stops(feature: Feature, me: str, hands: Mapping[str, fleet.Session]) -> list[Stop]:
    found = []
    for story in feature.live:
        ref = story["identifier"]
        session = hands.get(ref)
        if session is None or not fleet.alive(session) or not elsewhere_owned(story, me):
            continue
        line = f"{ref} now belongs to {story['assignee_name']}; its hand is stopped"
        found.append(Stop(fleet.hand_name(ref), session.id, line, say=line, reassigned=story["id"]))
    return found


def branch(story: dict, records: list[Record]) -> str | None:
    latest = claims.latest(records)
    if latest is None or latest.data.get("by") == story["assignee"]:
        return None
    found = latest.data.get("branch")
    return found if isinstance(found, str) and found else None


# A stop for a reassignment, or a later claim by someone else, means this machine's old hand is stale.
def handed_back(records: list[Record], me: str) -> bool:
    latest = claims.latest(records)
    return any(r.kind == STOPPED for r in records) or (latest is not None and latest.data.get("by") != me)


def marker(issue: str) -> Record:
    return Record(STOPPED, issue, "", claims.AUTHOR, {})


def backup(ref: str, row: HandRow) -> str:
    return f"refs/deckhand/stale/{ref}/{row.short or row.session or row.kind}"


def came_back(launch: Launch, row: HandRow) -> Launch:
    kept = backup(launch.ref, row)
    line = f"{launch.ref} came back; a fresh hand starts, and any earlier local work is kept at {kept}"
    return replace(launch, restart=False, backup=kept, say=line)


def retired(sessions: list[fleet.Session], row: HandRow) -> list[Remove]:
    return [Remove(row.name, s.id, stop=False) for s in sessions if row.session and s.session_id == row.session]


def _exists(clone: Path, ref: str, runner: git.Runner) -> bool:
    return runner(["git", "show-ref", "--verify", "--quiet", ref], clone, None).returncode == 0


# A kept ref is never moved, so a retried fresh start cannot replace the old work with the reset state.
def set_aside(clone: Path, branch: str, base: str, backup: str, runner: git.Runner) -> None:
    if not _exists(clone, f"refs/heads/{branch}", runner):
        return
    kept = _exists(clone, backup, runner)
    path = git.worktree_path(clone, branch)
    if not path.exists():
        if not kept:
            git.call(["git", "update-ref", backup, f"refs/heads/{branch}"], clone, runner)
        git.call(["git", "branch", "-f", branch, base], clone, runner)
        return
    if not kept:
        git.call(["git", "add", "--all"], path, runner)
        tree = git.call(["git", "write-tree"], path, runner).strip()
        work = git.call(["git", "commit-tree", tree, "-p", "HEAD", "-m", "deckhand: kept work"], path, runner)
        git.call(["git", "update-ref", backup, work.strip()], path, runner)
    git.call(["git", "reset", "--hard", base], path, runner)
    git.call(["git", "clean", "-fd"], path, runner)
