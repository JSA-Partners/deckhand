from __future__ import annotations

import shutil
import subprocess

import pytest

from deckhand import clipboard


class Recorded:
    def __init__(self, code: int = 0) -> None:
        self.code = code
        self.calls: list[tuple[list[str], object, str | None]] = []

    def __call__(self, argv, cwd=None, stdin=None):
        self.calls.append((argv, cwd, stdin))
        return subprocess.CompletedProcess(argv, self.code, "", "")


def test_copy_puts_the_line_on_the_clipboard(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")
    calls = Recorded()
    out = clipboard.copy("tuicr -r a..b", calls)
    assert calls.calls == [(["pbcopy"], None, "tuicr -r a..b")] and out == "copied: tuicr -r a..b"


def test_copy_without_pbcopy_asks_the_person_to_copy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    calls = Recorded()
    assert clipboard.copy("tuicr -r a..b", calls) == "copy this: tuicr -r a..b" and calls.calls == []


def test_a_failed_copy_asks_the_person_to_copy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")
    assert clipboard.copy("tuicr -r a..b", Recorded(code=1)) == "copy this: tuicr -r a..b"


def test_copied_says_whether_the_line_reached_the_clipboard(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")
    assert clipboard.copied("tuicr -r a..b", Recorded()) and not clipboard.copied("tuicr -r a..b", Recorded(code=1))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert not clipboard.copied("tuicr -r a..b", Recorded())
