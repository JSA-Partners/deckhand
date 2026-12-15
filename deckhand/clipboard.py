from __future__ import annotations

import shutil
import time

from deckhand import git
from deckhand.step import Refusal
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

REQUEST = "clipboard"
ONCE = "copied-once:"
EVERY = 1.0
FRESH_FOR = 60.0


def copied(text: str, runner: git.Runner) -> bool:
    if shutil.which("pbcopy") is None or shutil.which("pbpaste") is None:
        return False
    try:
        git.call(["pbcopy"], None, runner, text)
        return git.call(["pbpaste"], None, runner) == text
    except git.GitError:
        return False


def copy(text: str, runner: git.Runner) -> str:
    return f"copied: {text}" if copied(text, runner) else f"copy this: {text}"


# A line run again, as a stray context in a terminal might be, is printed but never copied over the person's own copy.
def copy_once(text: str, key: str, runner: git.Runner) -> str:
    try:
        with LocalState(default_path()) as rows:
            if rows.get(f"{ONCE}{key}") == text:
                return f"copy this: {text}"
            said = copy(text, runner)
            if said.startswith("copied:"):
                rows.put(f"{ONCE}{key}", text)
            return said
    except Refusal:
        return f"copy this: {text}"


# The engine runs in the person's own terminal tab, so only its copy is told; the line prints either way.
def ask_engine(text: str, now: float) -> None:
    try:
        with LocalState(default_path()) as rows:
            rows.put(REQUEST, {"text": text, "at": now, "tried": False, "copied": False})
    except Refusal:
        return


def serve(runner: git.Runner, now: float) -> None:
    with LocalState(default_path()) as rows:
        held = rows.get(REQUEST)
        if held is None or held.get("tried"):
            return
        # A request the engine reaches late is dropped, so the person's clipboard is never overwritten minutes on.
        if now - float(held.get("at", 0)) > FRESH_FOR:
            rows.swap(REQUEST, held, held | {"tried": True})
            return
        claimed = held | {"tried": True}
        if not rows.swap(REQUEST, held, claimed):
            return
        rows.swap(REQUEST, claimed, claimed | {"copied": copied(str(held.get("text", "")), runner), "copied_at": now})


def engine_copied(text: str, now: float | None = None) -> bool:
    try:
        with LocalState(default_path()) as rows:
            held = rows.get(REQUEST)
    except Refusal:
        return False
    if held is None or held.get("text") != text or held.get("copied") is not True:
        return False
    return (time.time() if now is None else now) - float(held.get("copied_at", 0)) <= FRESH_FOR
