from __future__ import annotations

import shutil

from deckhand import git


def copied(text: str, runner: git.Runner) -> bool:
    if shutil.which("pbcopy") is None:
        return False
    try:
        git.call(["pbcopy"], None, runner, text)
    except git.GitError:
        return False
    return True


# A clipboard that cannot take the line leaves it printed for the person to copy.
def copy(text: str, runner: git.Runner) -> str:
    return f"copied: {text}" if copied(text, runner) else f"copy this: {text}"
