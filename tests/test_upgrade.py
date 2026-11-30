from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deckhand import git, upgrade
from deckhand.step import Refusal
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.origin import IDENTITY


def _git(clone: Path, *args: str) -> None:
    subprocess.run(["git", *IDENTITY, *args], cwd=clone, capture_output=True, text=True, check=True)


def five_x_clone(clone: Path, *, ref: bool = True, worktrees: tuple[str, ...] = ("b", "a")) -> Path:
    clone.mkdir(parents=True, exist_ok=True)
    _git(clone, "init", "--quiet", "-b", "main")
    _git(clone, "commit", "--quiet", "--allow-empty", "-m", "start")
    if ref:
        _git(clone, "update-ref", "refs/deckhand/reviewed/1", "HEAD")
    for name in worktrees:
        _git(clone, "worktree", "add", "--quiet", "--detach", str(clone / ".claude" / "worktrees" / name))
    return clone


def named(label: str, *worktrees: str) -> str:
    return (
        f"clone {label} has deckhand 5.x work in .claude/worktrees ({', '.join(worktrees)}): finish or park it"
        " on 5.1.2 first (see Upgrading from 5.x in the README); 6.0 starts nothing for it"
    )


def test_a_clone_with_5x_refs_and_worktrees_is_named(tmp_path: Path):
    clone = five_x_clone(tmp_path / "widgets")
    assert upgrade.legacy({"widgets": clone}, tmp_path / "home") == [named("widgets", "a", "b")]


def test_claude_code_worktrees_alone_are_not_5x(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clone = five_x_clone(tmp_path / "widgets", ref=False)
    home = tmp_path / "home"
    assert upgrade.legacy({"widgets": clone}, home) == []
    (home / ".cache" / "deckhand").mkdir(parents=True)
    assert upgrade.legacy({"widgets": clone}, home) == [named("widgets", "a", "b")]


def test_a_5x_project_setting_marks_the_clone(tmp_path: Path):
    clone = five_x_clone(tmp_path / "widgets", ref=False, worktrees=("a",))
    (clone / ".claude" / "settings.json").write_text('{"env": {"DECKHAND_PROJECT": "1"}}')
    assert upgrade.legacy({"widgets": clone}, tmp_path / "home") == [named("widgets", "a")]


def test_a_5x_clone_with_no_worktrees_and_a_missing_clone_name_nothing(tmp_path: Path):
    clone = five_x_clone(tmp_path / "widgets", worktrees=())
    assert upgrade.legacy({"widgets": clone, "gone": tmp_path / "gone"}, tmp_path / "home") == []


def test_a_config_failure_keeps_the_mark_and_drops_only_the_notice(monkeypatch: pytest.MonkeyPatch):
    def broken() -> None:
        raise Refusal("config.toml: not valid TOML")

    monkeypatch.setattr(upgrade.config, "local", broken)
    with LocalState(default_path()) as state:
        assert upgrade.start(state, "2026-11-30T10:00:00.000Z", git.run) == ("2026-11-30T10:00:00.000Z", [])
        assert upgrade.first_run(state, "2026-12-01T10:00:00.000Z") == "2026-11-30T10:00:00.000Z"


def test_first_run_is_stored_once():
    with LocalState(default_path()) as state:
        assert upgrade.first_run(state, "2026-11-30T10:00:00.000Z") == "2026-11-30T10:00:00.000Z"
        assert upgrade.first_run(state, "2026-12-01T10:00:00.000Z") == "2026-11-30T10:00:00.000Z"
