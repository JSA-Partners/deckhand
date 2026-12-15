from __future__ import annotations

import shutil

from deckhand import git
from deckhand.step import Refusal
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

REQUEST = "clipboard"
EVERY = 1.0
FRESH_FOR = 60.0


# A sandboxed pbcopy can exit clean and reach no clipboard, so only reading the text back proves the copy.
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


# The engine runs in the person's own terminal tab, where the clipboard is reachable.
def ask_engine(text: str, now: float) -> None:
    with LocalState(default_path()) as rows:
        rows.put(REQUEST, {"text": text, "at": now, "tried": False, "copied": False})


# A sandbox may read back what it never reached, so the engine copies the line whatever this session saw.
def copy_or_ask(text: str, runner: git.Runner, now: float) -> str:
    said = copy(text, runner)
    ask_engine(text, now)
    return said


def serve(runner: git.Runner, now: float) -> None:
    with LocalState(default_path()) as rows:
        held = rows.get(REQUEST)
        if held is None or held.get("tried"):
            return
        # A request the engine reaches late is dropped, so the person's clipboard is never overwritten minutes on.
        if now - float(held.get("at", 0)) > FRESH_FOR:
            rows.drop(REQUEST)
            return
        rows.put(REQUEST, held | {"tried": True, "copied": copied(str(held.get("text", "")), runner)})


def engine_copied(text: str) -> bool:
    try:
        with LocalState(default_path()) as rows:
            held = rows.get(REQUEST)
    except Refusal:
        return False
    return held is not None and held.get("text") == text and held.get("copied") is True
