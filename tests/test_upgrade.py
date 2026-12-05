from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deckhand import chores, features, git, upgrade
from deckhand.reading import Reading
from deckhand.step import Refusal
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords, default_path
from deckhand.store.state import LocalState
from tests.fake_graphql import FakeGraphQL
from tests.origin import IDENTITY
from tests.test_chores import CHORES, released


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


def test_the_refs_6_0_writes_are_not_5x(tmp_path: Path):
    clone = five_x_clone(tmp_path / "widgets", ref=False)
    _git(clone, "update-ref", "refs/deckhand/review/acme-1-orders", "HEAD")
    _git(clone, "update-ref", "refs/deckhand/stale/ACME-1/3-hand", "HEAD")
    assert upgrade.legacy({"widgets": clone}, tmp_path / "home") == []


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


def installed(versions: Path, name: str, *, runnable: bool = True, orphaned: bool = False) -> Path:
    root = versions / name
    (root / "bin").mkdir(parents=True)
    if runnable:
        (root / "bin" / "deckhand").write_text("#!/bin/sh\n")
        (root / "bin" / "deckhand").chmod(0o755)
    if orphaned:
        (root / ".orphaned_at").write_text("1")
    return root


def test_the_newest_installed_version_skips_orphaned_and_half_written(tmp_path: Path):
    versions = tmp_path / "cache" / "acme" / "deckhand"
    root = installed(versions, "6.0.0")
    installed(versions, "6.0.1", orphaned=True)
    installed(versions, "6.0.2", runnable=False)
    installed(versions, "6.1.0")
    installed(versions, "6.0.10")
    (versions / "notes").mkdir()
    assert upgrade.newest_installed(root) == "6.1.0"
    assert upgrade.newer(root, "6.0.0") == "6.1.0"
    assert upgrade.newer(root, "6.1.0") is None
    assert upgrade.newer(root, "6.0.0rc1") is None


def test_a_plugin_dir_outside_the_cache_has_no_newer_version(tmp_path: Path):
    root = installed(tmp_path / "plugins" / "deckhand", "6.0.0")
    installed(tmp_path / "plugins" / "deckhand", "6.1.0")
    assert upgrade.newest_installed(root) is None
    assert upgrade.newer(root, "6.0.0") is None
    assert upgrade.newer(tmp_path / "deckhand", "6.0.0") is None


def test_settle_writes_the_hand_over_through_the_person(tmp_path: Path) -> None:
    fake = released(CHORES[:1])
    me = fake.viewer()["id"]
    feature = features.current(fake, "ACME")
    assert feature is not None
    path = tmp_path / "deckhand.db"
    person_client, app_client = FakeGraphQL(fake), FakeGraphQL(fake)
    person = LinearStore(person_client, LocalRecords(path))
    app = LinearStore(app_client, LocalRecords(path), role="app", person=lambda: person)
    held = Reading("ACME", feature, me, [], {}, [], crewed=[feature])
    found = upgrade.settle(app, held, "2999-01-01T00:00:00.000Z")
    assert found is not None and found.feature is not None
    assert "AttachmentCreate" in person_client.names and "AttachmentCreate" not in app_client.names
    assert [r.kind for r in LocalRecords(path).records("s1")] == []
    assert [r.kind for r in found.feature.records["s1"]] == [chores.AFTER_PERSON]
