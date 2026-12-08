from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import candidates, sections
from deckhand.candidates import Finding, Ledger
from deckhand.step import Refusal


def test_next_version_is_the_patch_after_the_running_one():
    assert candidates.next_version("6.0.0") == "6.0.1"
    assert candidates.next_version("5.1.9") == "5.1.10"


def test_the_file_is_named_for_the_next_version(tmp_path: Path):
    assert candidates.path(tmp_path, "6.0.0") == tmp_path / "improve" / "candidates-6.0.1.md"


def test_a_missing_file_holds_no_findings(tmp_path: Path):
    assert candidates.read(tmp_path / "absent.md") == Ledger()


def test_added_findings_are_numbered_and_grouped_by_cost(tmp_path: Path):
    found = candidates.added(Ledger(), "speed", "the captain reads the snapshot twice")
    found = candidates.added(found, "correctness", "a stall is restarted after its answer")
    found = candidates.added(found, "wording", "the refusal names no fix")
    text = candidates.render("6.0.1", found)
    assert sections.markdown(text).splitlines() == [
        "# deckhand 6.0.1 candidates",
        "",
        "## Correctness",
        "",
        "2. a stall is restarted after its answer",
        "",
        "## Speed",
        "",
        "1. the captain reads the snapshot twice",
        "",
        "## Wording",
        "",
        "3. the refusal names no fix",
    ]
    file = tmp_path / "candidates.md"
    file.write_text(text)
    assert candidates.read(file) == found


def test_a_number_is_never_reused_after_a_drop(tmp_path: Path):
    found = candidates.added(candidates.added(Ledger(), "speed", "one"), "speed", "two")
    found = candidates.dropped(found, 2)
    file = tmp_path / "candidates.md"
    file.write_text(candidates.render("6.0.1", found))
    assert candidates.added(candidates.read(file), "speed", "three").findings[-1] == Finding(3, "speed", "three")


@pytest.mark.parametrize(
    ("cost", "text", "rule"),
    [
        ("taste", "a finding", "cost must be one of correctness, speed, wording"),
        ("speed", "  ", "a finding needs text"),
        ("speed", "two\nlines", "a finding is one line"),
        ("speed", "an em — dash", "a finding is ASCII only"),
        ("speed", "known", "finding 1 already says that"),
    ],
)
def test_an_add_that_breaks_a_rule_is_refused(cost: str, text: str, rule: str):
    with pytest.raises(Refusal, match=rule):
        candidates.added(Ledger((Finding(1, "speed", "known"),), 2), cost, text)


def test_dropping_a_number_not_on_the_list_is_refused():
    with pytest.raises(Refusal, match="no finding 4"):
        candidates.dropped(Ledger((Finding(1, "speed", "known"),), 2), 4)


def test_a_file_that_lost_its_tail_is_refused(tmp_path: Path):
    file = tmp_path / "candidates.md"
    file.write_text("# deckhand 6.0.1 candidates\n\n1. hand written\n")
    with pytest.raises(Refusal, match="no deckhand tail"):
        candidates.read(file)
