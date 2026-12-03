from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from deckhand import inputs, launch
from deckhand.step import Refusal


def test_a_hand_may_hand_in_a_file_from_its_input_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    folder = launch.make_hand_input("ACME-7", "draft")
    (folder / "DRAFT.md").write_text("Outcome: an order is placed.")
    assert inputs.read(str(folder / "DRAFT.md"), "--file", "") == "Outcome: an order is placed."


def test_a_hand_may_hand_in_a_file_from_the_sandbox_temporary_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, scratch = tmp_path / "claude-501", tmp_path / "scratch"
    state = sandbox / "state"
    state.mkdir(parents=True)
    scratch.mkdir()
    monkeypatch.setattr(launch, "sandbox_tmp", lambda: [sandbox])
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(state))
    (sandbox / "question.md").write_text("Which queue?")
    assert inputs.read(str(sandbox / "question.md"), "--file", "") == "Which queue?"
    (state / "question.md").write_text("Which queue?")
    with pytest.raises(Refusal, match=inputs.CONFINED):
        inputs.read(str(state / "question.md"), "--file", "")


def test_a_hand_is_told_to_change_files_with_its_tools_not_an_in_place_shell_edit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-7")
    monkeypatch.setenv("DECKHAND_HAND_KIND", "story")
    inputs.name_folder()
    [_, commands] = capsys.readouterr().out.splitlines()
    assert "change files with the Edit or Write tools, never with sed -i, perl -i" in commands
