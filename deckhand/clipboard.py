from __future__ import annotations

import shutil

from deckhand import git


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
