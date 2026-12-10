from __future__ import annotations

import stat
from pathlib import Path

from deckhand import texts


def test_a_saved_text_reads_back_and_is_private(tmp_path: Path):
    path = texts.save(tmp_path, "s1", "v1", "# Plan\n")
    assert texts.saved(tmp_path, "s1", "v1") == "# Plan\n"
    assert path == texts.path(tmp_path, "s1", "v1")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_a_text_never_saved_reads_as_none(tmp_path: Path):
    assert texts.saved(tmp_path, "s1", "v1") is None


def test_the_diff_names_the_reviewed_and_the_revised_text():
    found = texts.diff("one\n", "two\n")
    assert found.splitlines()[:2] == ["--- reviewed", "+++ revised"]
    assert "-one" in found and "+two" in found
    assert texts.diff("same\n", "same\n") == ""
