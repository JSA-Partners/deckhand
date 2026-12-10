from __future__ import annotations

import json
import os

from deckhand import dialogs
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

TRANSCRIPT = "captain-transcript"
TYPED = (None, "typed")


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


def _asks(rows: list[dict]) -> set[str]:
    return {
        b.get("id")
        for row in rows
        if row.get("type") == "assistant"
        for b in _blocks(row)
        if b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion" and isinstance(b.get("id"), str)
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


def said(path: str) -> str:
    try:
        rows = _rows(path)
        asks = _asks(rows)
        words: list[str] = []
        for row in rows:
            if row.get("type") != "user":
                continue
            if _answered(row, asks):
                words = []
            elif (text := _typed(row)) is not None:
                words.append(text)
        return "\n".join(words)
    except (OSError, ValueError, RecursionError):
        return ""


def keep(session_id: object, path: object) -> None:
    if isinstance(path, str) and path:
        with LocalState(default_path()) as rows:
            rows.put(TRANSCRIPT, {"session_id": str(session_id or ""), "path": path})


def captain() -> bool:
    return os.environ.get("DECKHAND_ROLE") == "captain"


# Only the captain's own messages are offered, and only on a dialog whose option carries them.
def offered(kind: str) -> str:
    if kind not in dialogs.WORDS or not captain():
        return ""
    with LocalState(default_path()) as rows:
        row = rows.get(TRANSCRIPT) or {}
    path = row.get("path")
    return said(path) if isinstance(path, str) else ""
