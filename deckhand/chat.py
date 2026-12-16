from __future__ import annotations

import json
import os
import re

from deckhand import dialogs
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

TRANSCRIPT = "captain-transcript"
TYPED = (None, "typed")
RELAY = re.compile(r"\bdeckhand signoff apply \S+ reply\b")
CONTEXT = re.compile(r"\bdeckhand signoff context (\S+)(?!.*--screen)")
LOADED = re.compile(r"^# Sign-off (\S+)$", re.MULTILINE)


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
def _asks(rows: list[dict]) -> set[str]:
    return {
        b.get("id")
        for row in rows
        if row.get("type") == "assistant"
        for b in _blocks(row)
        if b.get("type") == "tool_use" and isinstance(b.get("id"), str)
        if b.get("name") == "AskUserQuestion" or RELAY.search(_command(b))
    }


# A denied or dismissed dialog leaves an error result, so only an answered one ends the words.
def _answered(row: dict, asks: set[str]) -> bool:
    return any(
        b.get("type") == "tool_result" and str(b.get("tool_use_id")) in asks and not b.get("is_error")
        for b in _blocks(row)
    )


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


# A sign-off is shown by its loaded skill, a meta row, or by its context run in Bash.
def _shown(row: dict) -> str:
    if row.get("isSidechain"):
        return ""
    for block in _blocks(row):
        if row.get("isMeta") and (found := LOADED.search(str(block.get("text") or ""))):
            return found.group(1)
        if row.get("type") == "assistant" and (found := CONTEXT.search(_command(block))):
            return found.group(1)
    return ""


# Every typed message since the last answer, then the story shown last and those typed since it was shown.
def _words(path: str) -> tuple[list[str], str, list[str]]:
    words: list[str] = []
    story, since = "", []
    try:
        rows = _rows(path)
        asks = _asks(rows)
        for row in rows:
            if ref := _shown(row):
                story, since = ref, []
            elif row.get("type") != "user":
                continue
            elif _answered(row, asks):
                words, story, since = [], "", []
            elif (text := _typed(row)) is not None:
                words, since = [*words, text], [*since, text]
        return words, story, since
    except (OSError, ValueError, RecursionError):
        return [], "", []


def said(path: str) -> str:
    return "\n".join(_words(path)[0])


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
    sent = since if story == ref and since else words[-1:]
    return "\n".join(sent), str(row.get("session_id") or "")


# Only the captain's own messages are offered, and only on a dialog whose option carries them.
def offered(kind: str) -> str:
    if kind not in dialogs.WORDS or not captain():
        return ""
    with LocalState(default_path()) as rows:
        row = rows.get(TRANSCRIPT) or {}
    path = row.get("path")
    return said(path) if isinstance(path, str) else ""
