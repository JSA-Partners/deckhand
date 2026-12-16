from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deckhand import behind, git, wakes
from deckhand.actions import Post
from deckhand.acts import Acts
from deckhand.store.fake import FakeStore
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState

NOW = datetime(2026, 12, 16, tzinfo=UTC)


def run(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def commit(cwd: Path, name: str, text: str) -> None:
    (cwd / name).write_text(text)
    run(cwd, "add", name)
    run(cwd, "commit", "-q", "-m", name)


@pytest.fixture
def origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@t")
    main = tmp_path / "origin"
    main.mkdir()
    run(main, "init", "-q", "-b", "main")
    commit(main, "a.txt", "one\n")
    run(tmp_path, "clone", "-q", str(main), "story")
    run(tmp_path / "story", "checkout", "-q", "-b", "story")
    commit(tmp_path / "story", "a.txt", "story\n")
    return main


def sync(worktree: Path, key: str = "sync:s1:hand-ACME-2") -> Post:
    return Post("hand-ACME-2", key, wakes.SYNC, "ACME-1 merged.", "s2", None, clash=worktree)


def posted(tmp_path: Path, action: Post, runner: git.Runner = git.run, now: datetime = NOW) -> list[str]:
    store = FakeStore()
    with LocalState(tmp_path / "state.db") as state:
        records = LocalRecords(tmp_path / "state.db")
        assert Acts(state, records, lambda: store, runner, now=lambda: now).run(action) is None
        return [m.key for m in state.pending()]


def test_a_held_message_goes_out_once_the_merge_conflicts_and_never_moves_the_worktree(tmp_path: Path, origin: Path):
    worktree, head = tmp_path / "story", git.head(tmp_path / "story")
    commit(origin, "b.txt", "two\n")
    assert posted(tmp_path, sync(worktree)) == []
    commit(origin, "a.txt", "main\n")
    assert posted(tmp_path, sync(worktree, "sync:s3:hand-ACME-2")) == ["sync:s3:hand-ACME-2"]
    assert git.head(worktree) == head and not git.dirty(worktree)


def test_a_merge_found_clean_is_not_fetched_again_at_that_head(tmp_path: Path, origin: Path):
    fetches = []

    def counting(argv, cwd=None, stdin=None, timeout=None):
        fetches.extend([argv] if argv[:2] == ["git", "fetch"] else [])
        return git.run(argv, cwd, stdin)

    for _ in range(3):
        posted(tmp_path, sync(tmp_path / "story"), counting, NOW + timedelta(hours=1))
    assert len(fetches) == 1
    commit(tmp_path / "story", "c.txt", "three\n")
    posted(tmp_path, sync(tmp_path / "story"), counting)
    assert len(fetches) == 2


def test_a_fetch_that_fails_is_tried_again_after_a_minute(tmp_path: Path, origin: Path):
    commit(origin, "a.txt", "main\n")
    origin.rename(tmp_path / "away")
    assert posted(tmp_path, sync(tmp_path / "story")) == []
    (tmp_path / "away").rename(origin)
    assert posted(tmp_path, sync(tmp_path / "story"), now=NOW + timedelta(seconds=5)) == []
    assert posted(tmp_path, sync(tmp_path / "story"), now=NOW + behind.RETRY) == ["sync:s1:hand-ACME-2"]
