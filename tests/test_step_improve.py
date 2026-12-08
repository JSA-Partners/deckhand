from __future__ import annotations

import os
from pathlib import Path

import pytest

from deckhand import __version__
from deckhand.cli import _load_steps, main
from deckhand.step import REGISTRY
from tests.test_transcripts import SESSION, call, result, write

LIST = f"candidates-after-{__version__}.md"


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder


def state() -> Path:
    return Path(os.environ["DECKHAND_STATE_DIR"])


def refused_session(claude: Path) -> None:
    rows = [
        call("t1", "deckhand merge apply ACME-1"),
        result("t1", "Exit code 1\ndeckhand: ACME-1 is not signed off", True),
    ]
    write(claude / "projects" / "widgets", rows)


def context(capsys: pytest.CaptureFixture[str], *args: str) -> list[str]:
    assert main(["improve", "context", *args]) == 0
    return capsys.readouterr().out.splitlines()


def test_context_on_a_fresh_machine_prints_every_section_and_writes_nothing(
    claude: Path, capsys: pytest.CaptureFixture[str]
):
    shown = context(capsys)
    assert shown[0] == "pulse:"
    assert f"state: no deckhand.db in {state()}; deckhand has not run here" in shown
    assert "versions: no session ran deckhand; installed none" in shown
    assert "evidence, last 24h:" in shown and "Nothing found." in shown
    assert f"candidates: none yet; apply add writes {state() / 'improve' / LIST}" in shown
    assert not state().exists()


def test_context_prints_a_session_s_evidence(claude: Path, capsys: pytest.CaptureFixture[str]):
    refused_session(claude)
    shown = context(capsys, "--since", "72")
    assert "evidence, last 72h:" in shown
    assert "  refused: deckhand: ACME-1 is not signed off" in shown
    assert any(line.startswith(f"{SESSION[:8]} widgets") for line in shown)


def test_new_prints_each_line_once(claude: Path, capsys: pytest.CaptureFixture[str]):
    refused_session(claude)
    assert "  refused: deckhand: ACME-1 is not signed off" in context(capsys, "--new")
    again = context(capsys, "--new")
    assert "  refused: deckhand: ACME-1 is not signed off" not in again
    assert "Nothing new in 1 other session." in again


def test_around_reads_one_session(claude: Path, capsys: pytest.CaptureFixture[str]):
    refused_session(claude)
    shown = context(capsys, "--session", SESSION[:8], "--around", "not signed off", "--width", "1")
    assert shown == ["  CALL deckhand merge apply ACME-1", "> RES Exit code 1 deckhand: ACME-1 is not signed off"]


@pytest.mark.parametrize(
    ("args", "line"),
    [
        (["--since", "soon"], "--since takes a number of hours"),
        (["--around", "x"], "--session and --around go together"),
        (["--bogus"], "unknown argument --bogus"),
    ],
)
def test_context_names_a_bad_argument(claude: Path, capsys: pytest.CaptureFixture[str], args: list[str], line: str):
    [shown] = context(capsys, *args)
    assert shown.startswith(f"deckhand: improve context: {line}")


def test_ship_names_the_source_clone_or_how_to_set_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    [shown] = context(capsys, "--ship")
    assert shown.startswith("deckhand: improve context: no source clone is set; run deckhand setup apply")
    config = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config.mkdir()
    (config / "config.toml").write_text(f'source = "{tmp_path}"\n')
    assert context(capsys, "--ship") == [
        f"source: {tmp_path}",
        f"candidates: {state() / 'improve' / LIST}",
    ]


def test_add_and_drop_keep_the_list(claude: Path, capsys: pytest.CaptureFixture[str]):
    assert main(["improve", "apply", "add", "--cost", "speed", "--text", "the captain reads twice"]) == 0
    assert main(["improve", "apply", "add", "--cost", "correctness", "--text", "a stall restarts"]) == 0
    assert main(["improve", "apply", "drop", "1"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == ["done: added finding 1 (speed)", "done: added finding 2 (correctness)", "done: dropped finding 1"]
    shown = context(capsys)
    assert f"candidates: {state() / 'improve' / LIST}" in shown
    assert "2. a stall restarts" in shown and "1. the captain reads twice" not in shown


@pytest.mark.parametrize(
    ("args", "rule"),
    [
        (["add", "--cost", "taste", "--text", "x"], "cost must be one of correctness, speed, wording"),
        (["add", "--cost", "speed"], "add needs --cost and --text"),
        (["drop", "one"], "drop takes the number of a finding"),
        (["drop", "3"], "no finding 3 on the list"),
        (["keep"], "improve apply takes add or drop"),
    ],
)
def test_a_bad_apply_is_refused_before_any_write(capsys: pytest.CaptureFixture[str], args: list[str], rule: str):
    assert main(["improve", "apply", *args]) == 1
    assert rule in capsys.readouterr().err
    assert not state().exists()


def test_improve_is_registered():
    _load_steps()
    assert "improve" in REGISTRY


def test_a_list_left_from_an_earlier_version_is_named(claude: Path, capsys: pytest.CaptureFixture[str]):
    old = state() / "improve" / "candidates-0.0.1.md"
    old.parent.mkdir(parents=True)
    old.write_text("x")
    assert f"older list: {old}" in context(capsys)


def test_sessions_in_the_source_clone_are_skipped(claude: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    source = tmp_path / "deckhand"
    config = Path(os.environ["DECKHAND_CONFIG_DIR"])
    config.mkdir()
    (config / "config.toml").write_text(f'source = "{source}"\n')
    rows = [call("t1", "deckhand merge apply ACME-1"), result("t1", "Exit code 1\ndeckhand: no", True)]
    rows[0]["cwd"] = str(source / ".worktrees" / "fix")
    write(claude / "projects" / "deckhand", rows)
    assert "  refused: deckhand: no" not in context(capsys)
