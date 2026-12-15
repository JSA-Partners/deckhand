from __future__ import annotations

import shutil
import subprocess

import pytest

from deckhand import clipboard
from deckhand.store.local import default_path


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


def test_a_request_the_engine_serves_lands_on_the_clipboard_and_is_stamped(pbcopy):
    board = Pasteboard()
    clipboard.ask_engine("tuicr -r a..b", now=100.0)
    assert not clipboard.engine_copied("tuicr -r a..b", now=100.0)
    clipboard.serve(board, now=101.0)
    assert board.held == "tuicr -r a..b" and clipboard.engine_copied("tuicr -r a..b", now=102.0)
    assert not clipboard.engine_copied("tuicr -r c..d", now=102.0)
    clipboard.serve(board, now=102.0)
    assert [argv for argv, _, _ in board.calls] == [["pbcopy"], ["pbpaste"]]


def test_a_copy_stamp_expires_like_the_request(pbcopy):
    clipboard.ask_engine("tuicr -r a..b", now=100.0)
    clipboard.serve(Pasteboard(), now=101.0)
    assert not clipboard.engine_copied("tuicr -r a..b", now=101.0 + clipboard.FRESH_FOR + 1)


def test_a_new_request_written_while_the_engine_copies_is_kept_for_the_next_serve(pbcopy):
    class Racing(Pasteboard):
        def __call__(self, argv, cwd=None, stdin=None):
            if argv == ["pbcopy"] and stdin == "tuicr -r a..b":
                clipboard.ask_engine("tuicr -r c..d", now=101.5)
            return super().__call__(argv, cwd, stdin)

    board = Racing()
    clipboard.ask_engine("tuicr -r a..b", now=100.0)
    clipboard.serve(board, now=101.0)
    assert not clipboard.engine_copied("tuicr -r a..b", now=102.0)
    clipboard.serve(board, now=102.0)
    assert board.held == "tuicr -r c..d" and clipboard.engine_copied("tuicr -r c..d", now=102.0)


def test_a_stale_request_never_overwrites_the_clipboard(pbcopy):
    board = Pasteboard()
    clipboard.ask_engine("tuicr -r a..b", now=100.0)
    clipboard.serve(board, now=100.0 + clipboard.FRESH_FOR + 1)
    assert board.calls == [] and not clipboard.engine_copied("tuicr -r a..b", now=100.0)


def test_a_request_the_engine_cannot_copy_is_tried_once_and_never_stamped(pbcopy):
    board = Pasteboard(reaches=False)
    clipboard.ask_engine("tuicr -r a..b", now=100.0)
    clipboard.serve(board, now=101.0)
    clipboard.serve(board, now=102.0)
    assert len(board.calls) == 2 and not clipboard.engine_copied("tuicr -r a..b", now=102.0)


def test_a_state_folder_that_cannot_be_opened_never_stops_the_request(pbcopy):
    default_path().mkdir(parents=True)
    clipboard.ask_engine("tuicr -r a..b", now=100.0)
    assert not clipboard.engine_copied("tuicr -r a..b", now=100.0)


def test_copy_once_copies_each_distinct_line_once_and_prints_it_every_time(pbcopy):
    board = Pasteboard()
    assert clipboard.copy_once("one", "line", board) == "copied: one"
    board.held = "mine"
    assert clipboard.copy_once("one", "line", board) == "copy this: one"
    assert board.held == "mine"
    assert clipboard.copy_once("two", "line", board) == "copied: two"


def test_copy_once_tries_again_after_a_failed_copy(pbcopy):
    assert clipboard.copy_once("one", "line", Pasteboard(code=1)) == "copy this: one"
    assert clipboard.copy_once("one", "line", Pasteboard()) == "copied: one"
