from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from deckhand import screen
from deckhand.questions import valid_nonce
from deckhand.step import Refusal

FILE = "answers.jsonl"
ASKED = "asked"
PENDING = "pending"
TOOL_USE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
UNBOUND = "deckhand: hook answer found no deckhand binding for tool_use_id {}, so the answer is not recorded"


def state_dir() -> Path:
    return Path(os.environ.get("DECKHAND_STATE_DIR") or Path.home() / ".local" / "state" / "deckhand")


@dataclass(frozen=True)
class Answer:
    nonce: str
    question: str
    answer: str
    at: float
    session_id: str = ""
    copied: bool = False
    options: list[dict] | None = None
    multi: bool | None = None
    role: str = "plain"


MIN_COPIED = 20
RECENT = 5


def _recent_assistant_text(path: str) -> str:
    texts = []
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") != "assistant":
                continue
            content = (row.get("message") or {}).get("content") or []
            text = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
            if text:
                texts.append(text)
    return "\n".join(texts[-RECENT:])


def only_labels(answer: str, labels: list[str]) -> bool:
    return any(
        answer == label or (answer.startswith(label + ", ") and only_labels(answer[len(label) + 2 :], labels))
        for label in labels
    )


def _is_copied(item: dict, answer: str, hook_input: dict) -> bool:
    labels = [str(o.get("label", "")) for o in item.get("options") or []]
    if len(answer) < MIN_COPIED or only_labels(answer, labels):
        return False
    try:
        return answer in _recent_assistant_text(hook_input.get("transcript_path") or "")
    except (OSError, ValueError, RecursionError, TypeError, AttributeError):
        print("deckhand: hook answer could not read the transcript, copied check skipped", file=sys.stderr)
        return False


def role() -> str:
    return os.environ.get("DECKHAND_ROLE") or "plain"


def _private_folder(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)


def valid_tool_use_id(tool_use_id: object) -> bool:
    return isinstance(tool_use_id, str) and TOOL_USE_ID.fullmatch(tool_use_id) is not None


def bind(tool_use_id: str, nonce: str, state: Path) -> None:
    check_nonce(nonce)
    if not valid_tool_use_id(tool_use_id):
        raise Refusal(f"{tool_use_id!r} is not a tool_use_id deckhand can keep as a file name")
    if nonce in bindings(tool_use_id, state):
        return
    _private_folder(state)
    _private_folder(state / ASKED)
    fd = os.open(state / ASKED / tool_use_id, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(nonce + "\n")


def bindings(tool_use_id: object, state: Path) -> list[str]:
    if not valid_tool_use_id(tool_use_id):
        return []
    try:
        text = (state / ASKED / str(tool_use_id)).read_text(encoding="utf-8")
    except OSError:
        return []
    return [line for line in text.splitlines() if valid_nonce(line)]


def bound(tool_use_id: str, state: Path) -> str | None:
    return next(iter(bindings(tool_use_id, state)), None)


# The question a dialog was built with, under each text it can come back with: its own, and the one the hook shows.
def _pending_question(path: Path) -> dict[str, str]:
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
        question = held.get("question")
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(question, str):
        return {}
    shown = screen.fit(question, held.get("chat"), held.get("ranks"), screen.full(path)).text
    return dict.fromkeys((question, shown), question)


def _pending_questions(state: Path) -> set[str]:
    try:
        paths = list((state / PENDING).glob("*.json"))
    except OSError:
        return set()
    return {text for path in paths for text in _pending_question(path)}


# A tool call may ask several dialogs at once; each binds its own nonce, and a question line is unique within one call.
def _bound_by_text(tool_use_id: object, state: Path) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for nonce in bindings(tool_use_id, state):
        for text, question in _pending_question(state / PENDING / f"{nonce}.json").items():
            found.setdefault(text, (nonce, question))
    return found


def record(hook_input: dict, state: Path) -> None:
    response = hook_input.get("tool_response") or {}
    given = response.get("answers") or {}
    tool_use_id = hook_input.get("tool_use_id", "")
    dialogs = _bound_by_text(tool_use_id, state)
    rows = []
    unbound = False
    for item in response.get("questions") or []:
        text = item.get("question", "")
        if text not in given:
            continue
        if text not in dialogs:
            unbound = unbound or text in _pending_questions(state)
            continue
        nonce, question = dialogs[text]
        rows.append(
            {
                "at": time.time(),
                "session_id": hook_input.get("session_id", ""),
                "tool_use_id": tool_use_id,
                "nonce": nonce,
                "header": item.get("header", ""),
                "question": question,
                "answer": given[text],
                "copied": _is_copied(item, str(given[text]), hook_input),
                "options": [
                    {"label": o.get("label"), "description": o.get("description")} for o in item.get("options") or []
                ],
                "multiSelect": item.get("multiSelect"),
                "role": role(),
            }
        )
    if unbound:
        print(UNBOUND.format(tool_use_id if valid_tool_use_id(tool_use_id) else "(none)"), file=sys.stderr)
    if not rows:
        return
    _private_folder(state)
    fd = os.open(state / FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        for row in rows:
            handle.write(json.dumps(row) + "\n")


def check_nonce(nonce: str) -> None:
    if not valid_nonce(nonce):
        raise Refusal(f"{nonce!r} is not a deckhand nonce, eight lowercase hexadecimal digits")


def find(nonce: str, question: str, state: Path) -> Answer | None:
    check_nonce(nonce)
    path = state / FILE
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise Refusal(f"{path} is readable by others, run: chmod 600 {path}")
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise Refusal(f"cannot read {path}: {error.strerror}") from None
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("nonce") == nonce:
            if row.get("question") != question:
                raise Refusal(f"the recorded question for {nonce} differs from the one asked")
            return Answer(
                nonce,
                question,
                row.get("answer", ""),
                row.get("at", 0.0),
                row.get("session_id", ""),
                bool(row.get("copied", False)),
                row.get("options"),
                row.get("multiSelect"),
                row.get("role") or "plain",
            )
    return None
