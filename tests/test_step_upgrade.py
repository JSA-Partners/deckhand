from __future__ import annotations

import os
from pathlib import Path

import pytest

from deckhand.cli import main
from tests.test_upgrade import five_x_clone, named


@pytest.fixture(autouse=True)
def no_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)


def test_upgrade_context_prints_with_no_config_or_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    assert not Path(os.environ["DECKHAND_CONFIG_DIR"]).exists()
    assert main(["upgrade", "context"]) == 0
    out = capsys.readouterr().out
    assert "deckhand 6.0" in out
    assert "/deckhand:setup" in out and "5.1.2" in out
    assert "5.x work in" not in out
    assert not Path(os.environ["DECKHAND_CONFIG_DIR"]).exists()
    assert not Path(os.environ["DECKHAND_STATE_DIR"]).exists()


def test_upgrade_context_names_5x_work_in_this_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    clone = five_x_clone(tmp_path / "widgets")
    monkeypatch.chdir(clone / ".claude" / "worktrees" / "a")
    assert main(["upgrade", "context"]) == 0
    assert named("widgets", "a", "b") in capsys.readouterr().out.splitlines()


def test_upgrade_has_no_apply(capsys: pytest.CaptureFixture[str]):
    assert main(["upgrade", "apply"]) == 1
    assert "upgrade has no apply" in capsys.readouterr().err
