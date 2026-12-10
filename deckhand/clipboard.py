from __future__ import annotations

import shutil

from deckhand import git


# A clipboard that cannot take the line leaves it printed for the person to copy.
def copy(text: str, runner: git.Runner) -> str:
    if shutil.which("pbcopy") is None:
        return f"copy this: {text}"
    try:
        git.call(["pbcopy"], None, runner, text)
    except git.GitError:
        return f"copy this: {text}"
    return f"copied: {text}"
