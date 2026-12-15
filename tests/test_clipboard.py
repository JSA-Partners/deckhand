from __future__ import annotations

import shutil
import subprocess

import pytest

from deckhand import clipboard


class Pasteboard:
    def __init__(self, code: int = 0, reaches: bool = True) -> None:
        self.code, self.reaches, self.held = code, reaches, ""
        self.calls: list[tuple[list[str], object, str | None]] = []

    def __call__(self, argv, cwd=None, stdin=None):
        self.calls.append((argv, cwd, stdin))
        if argv == ["pbcopy"] and self.code == 0 and self.reaches:
            self.held = stdin or ""
        out = self.held if argv == ["pbpaste"] else ""
        return subprocess.CompletedProcess(argv, self.code, out, "")


@pytest.fixture
def pbcopy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


def test_copy_puts_the_line_on_the_clipboard_and_reads_it_back(pbcopy):
    board = Pasteboard()
    assert clipboard.copy("tuicr -r a..b", board) == "copied: tuicr -r a..b"
    assert [argv for argv, _, _ in board.calls] == [["pbcopy"], ["pbpaste"]] and board.held == "tuicr -r a..b"


def test_copy_without_pbcopy_asks_the_person_to_copy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    board = Pasteboard()
    assert clipboard.copy("tuicr -r a..b", board) == "copy this: tuicr -r a..b" and board.calls == []


def test_a_failed_copy_asks_the_person_to_copy(pbcopy):
    assert clipboard.copy("tuicr -r a..b", Pasteboard(code=1)) == "copy this: tuicr -r a..b"


def test_a_copy_that_exits_clean_but_never_reaches_the_clipboard_is_not_copied(pbcopy):
    assert clipboard.copy("tuicr -r a..b", Pasteboard(reaches=False)) == "copy this: tuicr -r a..b"
