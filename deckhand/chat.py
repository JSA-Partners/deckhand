from __future__ import annotations

import json
import os
import re

from deckhand import dialogs, signoff
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

TRANSCRIPT = "captain-transcript"
TYPED = (None, "typed")
RELAY = re.compile(r"\bdeckhand signoff apply \S+ reply\b")
CONTEXT = re.compile(r"\bdeckhand signoff context (\S+)(?!.*--screen)")
LOADED = re.compile(r"^# Sign-off (\S+)$", re.MULTILINE)
DECIDED = re.compile(r"\bdeckhand decide context \S+ (\S+)")
FEATURE = re.compile(r"^# Feature$", re.MULTILINE)
PLANNING = re.compile(r"\bdeckhand (?:feature|stories|captain apply hold)\b")
SIGNING = (signoff.IN_TUICR, signoff.KIND, signoff.SECOND)


def _rows(path: str) -> list[dict]:
    found, seen = [], set()
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(row, dict):
                continue
            # A transcript may record an entry twice, so a row counts once by its uuid.
            uuid = row.get("uuid")
            if isinstance(uuid, str):
                if uuid in seen:
                    continue
                seen.add(uuid)
            found.append(row)
    return found


def _content(row: dict) -> object:
    message = row.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _blocks(row: dict) -> list[dict]:
    content = _content(row)
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _command(block: dict) -> str:
    held = block.get("input")
    return str(held.get("command") or "") if block.get("name") == "Bash" and isinstance(held, dict) else ""


# A reply passed to a hand ends the words like an answered dialog, so it is never sent twice.
def _asks(rows: list[dict]) -> dict[str, bool]:
    return {
        b["id"]: b.get("name") != "AskUserQuestion"
        for row in rows
        if row.get("type") == "assistant"
        for b in _blocks(row)
        if b.get("type") == "tool_use" and isinstance(b.get("id"), str)
        if b.get("name") == "AskUserQuestion" or RELAY.search(_command(b))
    }


# A denied or dismissed dialog leaves an error result, so only an answered one ends the words.
def _answered(row: dict, asks: dict[str, bool]) -> list[bool]:
    return [
        asks[str(b.get("tool_use_id"))]
        for b in _blocks(row)
        if b.get("type") == "tool_result" and str(b.get("tool_use_id")) in asks and not b.get("is_error")
    ]


# Command wrappers, task notifications and reminders are strings that start with a tag.
def _typed(row: dict) -> str | None:
    origin = row.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human" or row.get("promptSource") not in TYPED:
        return None
    if row.get("isMeta") or row.get("isSidechain") or row.get("isCompactSummary"):
        return None
    content = _content(row)
    if not isinstance(content, str) or not content.strip() or content.lstrip().startswith("<"):
        return None
    return content.strip()


# The story a row puts the chat on, "" for planning, None when it names neither.
def _turned(row: dict) -> str | None:
    if row.get("isSidechain"):
        return None
    for block in _blocks(row):
        text = str(block.get("text") or "") if row.get("isMeta") else ""
        command = _command(block) if row.get("type") == "assistant" else ""
        if found := LOADED.search(text) or CONTEXT.search(command) or DECIDED.search(command):
            return found.group(1).casefold()
        if FEATURE.search(text) or PLANNING.search(command):
            return ""
    return None


# Every typed message since the last answer, then the story the chat is on and those typed since it turned there.
def _words(path: str) -> tuple[list[str], str, list[str]]:
    words: list[str] = []
    story, since = "", []
    try:
        rows = _rows(path)
        asks = _asks(rows)
        for row in rows:
            if (turned := _turned(row)) is not None:
                # Showing the same story again keeps what was typed about it.
                story, since = turned, since if turned == story else []
            elif row.get("type") != "user":
                continue
            elif answered := _answered(row, asks):
                words, story, since = [], "" if any(answered) else story, []
            elif (text := _typed(row)) is not None:
                words, since = [*words, text], [*since, text]
        return words, story, since
    except (OSError, ValueError, RecursionError):
        return [], "", []


def called(path: str, tool_use_id: str) -> bool:
    return any(
        b.get("type") == "tool_use" and b.get("id") == tool_use_id
        for row in _rows(path)
        if row.get("type") == "assistant"
        for b in _blocks(row)
    )


def _said(row: dict) -> bool:
    if row.get("type") != "assistant" or row.get("isSidechain"):
        return False
    return any(b.get("type") == "text" and str(b.get("text") or "").strip() for b in _blocks(row))


# The uuid of the newest typed message, unless the captain has written anything since.
def unanswered(path: str) -> str | None:
    left = None
    for row in _rows(path):
        if row.get("type") == "user" and _typed(row) is not None:
            left = row.get("uuid")
        elif _said(row):
            left = None
    return left if isinstance(left, str) else None


def keep(session_id: object, path: object) -> None:
    if isinstance(path, str) and path:
        with LocalState(default_path()) as rows:
            rows.put(TRANSCRIPT, {"session_id": str(session_id or ""), "path": path})


def captain() -> bool:
    return os.environ.get("DECKHAND_ROLE") == "captain"


# With another story shown since, only the newest message is surely about this one.
def typed_since(ref: str) -> tuple[str, str]:
    if not captain():
        return "", ""
    with LocalState(default_path()) as rows:
        row = rows.get(TRANSCRIPT) or {}
    path = row.get("path")
    words, story, since = _words(path) if isinstance(path, str) else ([], "", [])
    sent = since if story == ref.casefold() and since else words[-1:]
    return "\n".join(sent), str(row.get("session_id") or "")


# A sign-off's words go to a hand, so they are only those typed since its story was shown.
def carried(path: str, kind: str, ref: str) -> str:
    words, story, since = _words(path)
    return "\n".join(words if kind not in SIGNING else since if story == ref.casefold() else [])


# Only the captain's own messages are offered, and only on a dialog whose option carries them.
def offered(kind: str, ref: str) -> str:
    if kind not in dialogs.WORDS or not captain():
        return ""
    with LocalState(default_path()) as rows:
        row = rows.get(TRANSCRIPT) or {}
    path = row.get("path")
    return carried(path, kind, ref) if isinstance(path, str) else ""
