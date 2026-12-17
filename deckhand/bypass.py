from __future__ import annotations

import tomllib
from pathlib import Path

from deckhand import git
from deckhand.policy import FILE
from deckhand.summary import policy_files

KEY = "admin_merge"
ON = (
    f"This story turns {KEY} on in {FILE}: once it merges, deckhand merges signed-off stories with your"
    " GitHub admin bypass, which skips GitHub's review rule and every other rule on the branch."
)
OFF = f"This story sets {KEY} to off in {FILE}: deckhand does not use your GitHub admin bypass."
UNREAD = f"Whether this story changes {KEY} in {FILE} is unknown, since the file cannot be read."


# The line lets deckhand use the person's own rights, so the sign-off names it rather than only the file.
def said(worktree: Path, base: str, head: str, runner: git.Runner = git.run) -> list[str]:
    try:
        changed = git.changed_files(worktree, base, runner, head=head)
    except git.GitError:
        return [UNREAD]
    return _said(worktree, base, head, runner) if FILE in changed else []


def named(worktree: Path, changed: list[str], base: str, head: str, runner: git.Runner = git.run) -> list[str]:
    found = [f"policy file changed: {path}" for path in policy_files(changed)]
    return found + (_said(worktree, base, head, runner) if FILE in changed else [])


def _said(worktree: Path, base: str, head: str, runner: git.Runner) -> list[str]:
    try:
        old = _key(worktree, git.merge_base(worktree, base, head, runner), runner)
        new = _key(worktree, head, runner)
    except (git.GitError, tomllib.TOMLDecodeError):
        return [UNREAD]
    if new == old:
        return []
    return [OFF if new in (None, False) else ON]


def _key(worktree: Path, ref: str, runner: git.Runner) -> object:
    if FILE not in git.ls_files(worktree, ref, runner):
        return None
    return tomllib.loads(git.show(worktree, ref, FILE, runner)).get(KEY)
