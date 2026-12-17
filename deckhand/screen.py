from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

# Claude Code 2.1.350 cuts a longer question from its end, where the question itself stands.
ROOM = 2000
MORE = "{n} more line{s}, all of it in: {path}"
CUT = "cut lines, with no room in the dialog; say these in chat before you open it:"
ACT, KEPT, REST = 0, 1, 2
# A line cut shorter than this says too little to stand for the whole.
PART = 80
INDENT = "    "
ESCAPE = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|.)")


# A long dialog gives up its plain lines first, then these, and what the person acts on last of all.
class Kept(str):
    rank = KEPT


class Act(Kept):
    rank = ACT


def kept(lines: Sequence[str]) -> list[str]:
    return [line if isinstance(line, Kept) else Kept(line) for line in lines]


def act(lines: Sequence[str]) -> list[str]:
    return [Act(line) for line in lines]


def ranks(chat: Sequence[str]) -> list[int]:
    return [line.rank if isinstance(line, Kept) else REST for line in chat]


@dataclass(frozen=True)
class Fit:
    text: str
    lines: list[str]
    cut: list[int]


# A check tail holds terminal escapes, so only printable text reaches the chat.
def clean(lines: Sequence[object]) -> list[str]:
    found = []
    for text in lines:
        for line in ESCAPE.sub("", str(text)).expandtabs(4).splitlines():
            printable = "".join(c for c in line if c.isprintable()).rstrip()
            found += [printable] if printable.strip() else []
    return found


# Text from a hand or a reviewer may hold line breaks, so what follows one never reads as deckhand's own line.
def entry(text: str) -> str:
    first, *rest = clean([text]) or [""]
    return "\n".join([first, *(INDENT + line for line in rest)])


# Claude Code counts as JavaScript does, so a character outside the basic plane takes two.
def units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def full(pending_path: Path) -> Path:
    return pending_path.with_suffix(".txt")


def _joined(question: str, lines: Sequence[str]) -> str:
    return "\n".join([*lines, "", question]) if lines else question


def _part(text: str, room: int) -> str:
    return text.encode("utf-16-le", "surrogatepass")[: 2 * room].decode("utf-16-le", "ignore") + " ..."


def fit(question: str, chat: object, ranked: object, path: Path) -> Fit:
    lines = [entry(line) for line in chat if isinstance(line, str)] if isinstance(chat, list) else []
    if units(_joined(question, lines)) <= ROOM:
        return Fit(_joined(question, lines), lines, [])
    marked = ranked if isinstance(ranked, list) and len(ranked) == len(lines) else [REST] * len(lines)
    room = ROOM - units(_joined(question, [MORE.format(n=len(lines), s="s", path=path)]))
    shown: dict[int, str] = {}
    partial = None
    for at in sorted(range(len(lines)), key=lambda n: (marked[n], n)):
        if units(lines[at]) + 1 > room:
            if room > PART:
                partial, shown[at] = at, _part(lines[at], room - 5)
            break
        shown[at] = lines[at]
        room -= units(lines[at]) + 1
    cut = [n for n in range(len(lines)) if n not in shown or n == partial]
    more = MORE.format(n=len(cut), s="" if len(cut) == 1 else "s", path=path)
    found = []
    for n in range(len(lines)):
        found += [shown[n]] if n in shown else []
        found += [more] if n == cut[0] else []
    return Fit(_joined(question, found), found, cut)


def unshown(chat: Sequence[str], fitted: Fit) -> list[str]:
    return [entry(chat[n]) for n in fitted.cut]


# What the captain reads before it asks: the dialog's own lines, then those it must say itself.
def told(chat: Sequence[str], fitted: Fit) -> list[str]:
    left = unshown(chat, fitted)
    return ["the dialog shows:", *fitted.lines, *([CUT, *left] if left else [])]


def keep(chat: Sequence[str], path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(map(entry, chat)) + "\n")


# A dialog asked again gets a new nonce, so the full text of the one before it is of no more use.
def forget(folder: Path, replaced: set[str]) -> None:
    for path in folder.glob("*.txt"):
        if path.stem in replaced or not path.with_suffix(".json").exists():
            path.unlink(missing_ok=True)


def drop(pending_path: Path) -> None:
    pending_path.unlink(missing_ok=True)
    full(pending_path).unlink(missing_ok=True)
