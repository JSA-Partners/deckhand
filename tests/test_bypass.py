from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import bypass, git
from deckhand.policy import FILE

LABEL = 'repository_label = "widgets"\n'
ON, OFF = f"{LABEL}admin_merge = true\n", f"{LABEL}admin_merge = false\n"


def story(clone: Path, before: str | None, after: str | None) -> list[str]:
    def run(*argv: str) -> None:
        git.call(["git", "-c", "user.name=A", "-c", "user.email=a@example.test", *argv], clone, git.run)

    def save(text: str | None, branch: str) -> None:
        (clone / FILE).unlink(missing_ok=True)
        if text is not None:
            (clone / FILE).write_text(text)
        (clone / "note").write_text(branch)
        run("add", "-A")
        run("commit", "-qm", branch)

    (clone / FILE).parent.mkdir(parents=True)
    run("init", "-qb", "main")
    save(before, "main")
    run("switch", "-qc", "story")
    save(after, "story")
    return bypass.said(clone, "main", "HEAD")


@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        (LABEL, ON, [bypass.ON]),
        (OFF, ON, [bypass.ON]),
        (None, ON, [bypass.ON]),
        (ON, OFF, [bypass.OFF]),
        (ON, LABEL, [bypass.OFF]),
        (LABEL, OFF, [bypass.OFF]),
        (ON, None, [bypass.OFF]),
        (LABEL, f'{LABEL}checks = ["make"]\n', []),
        (ON, ON, []),
        (LABEL, "admin_merge = tru", [bypass.UNREAD]),
    ],
)
def test_a_story_that_changes_the_bypass_says_so_in_plain_words(
    tmp_path: Path, before: str | None, after: str | None, said: list[str]
):
    assert story(tmp_path, before, after) == said


def test_a_bypass_main_turned_on_since_is_not_the_storys_change(tmp_path: Path):
    assert story(tmp_path, LABEL, LABEL) == []
    git.call(["git", "switch", "-q", "main"], tmp_path, git.run)
    (tmp_path / FILE).write_text(ON)
    git.call(["git", "-c", "user.name=A", "-c", "user.email=a@example.test", "commit", "-qam", "on"], tmp_path, git.run)
    assert bypass.said(tmp_path, "main", "story") == []
