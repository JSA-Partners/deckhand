from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import git, signoff, talk, wording
from deckhand.decisions import Pending
from deckhand.records import Record
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

if TYPE_CHECKING:
    from deckhand.steps.build import Located

KEY = "seen:"
COMMITS = 5
SAME = "Nothing changed since you last looked."
CHANGED = "Changed since you last looked, at {at}:"


@dataclass(frozen=True)
class Seen:
    head: str
    lines: frozenset[str]
    changed: list[str]


# Only an answered dialog proves the person read the reminder it came with.
def note(pending: Pending) -> None:
    if not pending.head:
        return
    key = f"{KEY}{pending.stories[0]}"
    shown = set(pending.chat) - set(pending.words.splitlines())
    with LocalState(default_path()) as rows:
        held = (rows.get(key) or {}).get("lines", [])
        rows.put(key, {"head": pending.head, "lines": sorted({*held, *shown})})


def last(at: Located, runner: git.Runner) -> Seen | None:
    story, head = at.story["id"], at.head or ""
    with LocalState(default_path()) as rows:
        held = rows.get(f"{KEY}{story}")
    if held is None:
        return None
    old, shown = held["head"], frozenset(held["lines"])
    if old == head:
        return Seen(old, shown, [SAME])
    moved = [CHANGED.format(at=old[:12]), *_commits(at.path or at.clone, old, head, runner)]
    return Seen(old, shown, moved + _why(at.records, story, old))


def _commits(path: Path, old: str, head: str, runner: git.Runner) -> list[str]:
    try:
        found = git.call(["git", "log", "--first-parent", "--oneline", f"{old}..{head}"], path, runner).splitlines()
    except git.GitError:
        return ["- the commits since then cannot be read here"]
    more = len(found) - COMMITS
    rest = f"and {wording.count(more, 'more commit')}: git log --first-parent {old[:12]}..{head[:12]}"
    return [f"- {line}" for line in found[:COMMITS]] + ([rest] if more > 0 else [])


def _why(records: Sequence[Record], story: str, old: str) -> list[str]:
    held = signoff.signed(list(records), story)
    if held is None or signoff.signed_head(held) != old:
        return []
    void = signoff.voided(list(records), story, held)
    if void is not None:
        return [f"why: {void.data.get('reason')}"]
    asked = talk.items(held) if held.data.get("answer") == signoff.NOT_YET and held.data.get("note") else []
    return [f"You asked: {talk.joined(talk.item_line(item))}" for item in asked]
