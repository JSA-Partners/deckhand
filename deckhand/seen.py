from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import answers, git, signoff, talk, wording
from deckhand.decisions import Pending, fitted
from deckhand.records import Record
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

if TYPE_CHECKING:
    from deckhand.steps.build import Located

KEY = "seen:"
COMMITS = 5
SAME = "Nothing changed since you last looked."
ANSWERED = "Its hand answered:"
CHANGED = "Changed since you last looked, at {at}:"


@dataclass(frozen=True)
class Seen:
    head: str
    lines: frozenset[str]
    changed: list[str]


# Only a recorded answer proves the person read the reminder; a Later or a Back leaves it unread.
def note(pending: Pending) -> None:
    if not pending.head:
        return
    key = f"{KEY}{pending.stories[0]}"
    cut = set(fitted(pending, answers.state_dir()).cut)
    shown = {line for n, line in enumerate(pending.chat) if n not in cut} - set(pending.words.splitlines())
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
    asked = _asked(at.records, story, old, shown)
    if old == head:
        answered = [line for line in asked if ANSWERED in line]
        return Seen(old, shown, [CHANGED.format(at=old[:12]), *answered] if answered else [SAME])
    moved = [CHANGED.format(at=old[:12]), *_commits(at.path or at.clone, old, head, runner)]
    return Seen(old, shown, moved + _why(at.records, story, old) + asked)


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
    return [f"why: {void.data.get('reason')}"] if void is not None else []


# An answer the last look did not show is news at any head; a bare request only explains the move from its own.
def _asked(records: Sequence[Record], story: str, old: str, shown: frozenset[str]) -> list[str]:
    held = talk.asked(records, story)
    if held is None:
        return []
    reply = talk.answer_of(records, story, held)
    said = reply.data.get("answers", {}) if reply is not None else {}
    found = []
    for item in talk.items(held):
        line = f"You asked: {talk.joined(talk.item_line(item))}"
        if item["id"] in said:
            line = f"{line.rstrip('.')}. {ANSWERED} {wording.brief(talk.joined(said[item['id']]))}"
        found.append(line)
    return [line for line in found if line not in shown] if said or signoff.signed_head(held) == old else []
