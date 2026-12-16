from __future__ import annotations

import os
from pathlib import Path

# Claude Code 2.1.350 cuts a longer question from its end, where the question itself stands.
ROOM = 2000
MORE = "{n} more lines, all of it in: {path}"
REST = "the rest of it in: {path}"


# Claude Code counts as JavaScript does, so a character outside the basic plane takes two.
def units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def lines(chat: object) -> list[str]:
    return [line for line in chat if isinstance(line, str)] if isinstance(chat, list) else []


def full(pending_path: Path) -> Path:
    return pending_path.with_suffix(".txt")


def fits(question: str, chat: list[str]) -> bool:
    return units(_joined(question, chat)) <= ROOM


def shown(question: str, chat: list[str], path: Path) -> str:
    if not chat or fits(question, chat):
        return _joined(question, chat)
    for kept in range(len(chat) - 1, 0, -1):
        text = _joined(question, [*chat[:kept], MORE.format(n=len(chat) - kept, path=path)])
        if units(text) <= ROOM:
            return text
    rest = REST.format(path=path)
    room = ROOM - units(_joined(question, ["", rest]))
    return _joined(question, [chat[0][: max(room // 2, 0)], rest])


def keep(chat: list[str], path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(chat) + "\n")


def _joined(question: str, chat: list[str]) -> str:
    return "\n".join([*chat, "", question]) if chat else question
