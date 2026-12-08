from __future__ import annotations

import os
from pathlib import Path

import pytest

from deckhand import budget, decisions, engine, gaps, learning, pulse, status
from deckhand.records import Record, epoch
from deckhand.store.cache import SharedCache
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState
from tests.test_status import FACTS, question

ISSUE = "7c1f3a52-0b7e-4c1e-9a55-3f7a1d2b9e10"
AT = "2026-11-20T10:00:00.000Z"
NOW = epoch(AT)
DAY = 24.0


@pytest.fixture
def state(tmp_path: Path) -> Path:
    folder = Path(os.environ["DECKHAND_STATE_DIR"])
    folder.mkdir(parents=True)
    return folder


def rows(state: Path) -> LocalState:
    return LocalState(state / "deckhand.db")


def test_a_machine_deckhand_never_ran_on_says_so_and_creates_nothing(tmp_path: Path):
    folder = tmp_path / "fresh"
    assert pulse.lines(folder, NOW, DAY) == [f"state: no deckhand.db in {folder}; deckhand has not run here"]
    assert not folder.exists()


def test_a_running_engine_says_since_when(state: Path):
    with rows(state) as held:
        held.beat(42, NOW - 5)
    lock = state / engine.LOCK
    lock.write_text("42\n")
    os.utime(lock, (NOW - 7200, NOW - 7200))
    assert pulse.lines(state, NOW, DAY)[0] == "engine: running for 2h (pid 42)"


def test_a_stopped_engine_says_when_it_last_beat(state: Path):
    with rows(state) as held:
        held.beat(42, NOW - 3 * 3600)
    assert pulse.lines(state, NOW, DAY)[0] == "engine: not running; last beat 3h ago"


def test_an_engine_that_never_beat(state: Path):
    rows(state).close()
    assert pulse.lines(state, NOW, DAY) == ["engine: not running", "waiting: no snapshot"]


def test_waiting_items_come_oldest_first_with_their_wait(state: Path):
    found = status.snapshot(
        AT, "ACME", FACTS, [question("q2", "2026-11-20T09:30:00.000Z"), question("q1", "2026-11-20T07:00:00.000Z")], []
    )
    with rows(state) as held:
        status.put(held, status.stale(found, "2026-11-20T09:50:00.000Z", "Linear read failed: timeout"))
    shown = pulse.lines(state, NOW, DAY)
    assert shown[1:5] == [
        "waiting: 2 items, oldest first",
        "  question ACME-1 Orders, 3h",
        "  question ACME-1 Orders, 30m",
        "snapshot: stale for 10m: Linear read failed: timeout",
    ]


def test_restarted_and_failing_hands_are_named(state: Path):
    with rows(state) as held:
        held.want("hand-ACME-1", "ACME-1", ISSUE, "story", "/w")
        held.want("hand-ACME-2", "ACME-2", ISSUE, "story", "/w")
        held.restarted("hand-ACME-1")
        held.restarted("hand-ACME-1")
        held.turn_ended("hand-ACME-1", failed=True)
    assert "hands: hand-ACME-1 restarted 2 times, 1 failed turn" in pulse.lines(state, NOW, DAY)


def test_linear_pause_and_held_writes(state: Path):
    with rows(state) as held:
        budget.keep(held, "app", {"budget": {"at": NOW, "until": NOW + 600}, "costs": {}})
    record = Record("claim", "s1", "v1", "ana", {})
    SharedCache(state / "deckhand.db").queue(ISSUE, record, 1)
    shown = pulse.lines(state, NOW, DAY)
    assert any(line.startswith("linear: Linear paused until ") for line in shown)
    assert "held writes: 1 Linear has not taken" in shown


def test_recent_permission_gaps_are_listed(state: Path):
    store = LocalRecords(state / "deckhand.db", now=lambda: "2026-11-20T09:00:00.000Z")
    store.put_record(ISSUE, gaps.record(ISSUE, "PermissionRequest", "Bash", "git push origin main", "not allowed"))
    old = LocalRecords(state / "deckhand.db", now=lambda: "2026-11-10T09:00:00.000Z")
    old.put_record(ISSUE, gaps.record(ISSUE, "PermissionRequest", "Bash", "npm install", ""))
    shown = pulse.lines(state, NOW, DAY)
    assert shown[-2:] == ["permission gaps: 1 in the last 24h", "  Bash: git push origin main (not allowed)"]


def test_the_engine_stderr_tail_is_shown_redacted(state: Path):
    rows(state).close()
    (state / engine.STDERR).write_text("ok\nLinearError: token lin_api_abc rejected\n\n")
    os.utime(state / engine.STDERR, (NOW - 60, NOW - 60))
    assert "engine stderr: LinearError: token [redacted] rejected" in pulse.lines(state, NOW, DAY)


def test_a_section_that_fails_says_so_and_the_rest_still_print(state: Path, monkeypatch: pytest.MonkeyPatch):
    rows(state).close()

    def broken(*_: object) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(status, "read", broken)
    shown = pulse.lines(state, NOW, DAY)
    assert shown == ["engine: not running", "waiting: could not be read: ValueError"]


def queue_time(store: LocalRecords, subject: str, shown: str, answered: str | None, answer: str | None) -> None:
    data = {"kind": "approval", "subject": subject, "shown": shown, "answered": answered, "answer": answer}
    data |= {"recorded": answer not in (None, "Later"), "by": "ana"}
    store.put_record(learning.QUEUE_TIME, Record(learning.QUEUE_TIME, subject, "v1", "ana", data))


def test_the_wait_on_the_queue_is_summed_by_kind(state: Path):
    store = LocalRecords(state / "deckhand.db")
    queue_time(store, "a", "2026-11-20T08:00:00.000Z", "2026-11-20T08:01:00.000Z", "approve")
    queue_time(store, "b", "2026-11-20T08:10:00.000Z", "2026-11-20T08:15:00.000Z", "approve")
    queue_time(store, "c", "2026-11-20T08:20:00.000Z", "2026-11-20T08:23:00.000Z", "Later")
    queue_time(store, "d", "2026-11-01T08:00:00.000Z", "2026-11-01T09:00:00.000Z", "approve")
    queue_time(store, "e", "2026-11-20T09:00:00.000Z", None, None)
    assert "queue: approval 3 answered, median 3m, 90th percentile 5m, 1 with no record" in pulse.lines(state, NOW, DAY)


def test_a_question_shown_and_never_answered_is_named(state: Path):
    rows(state).close()
    folder = state / decisions.PENDING
    folder.mkdir()
    for name, age in (("old.json", 3 * 86400), ("new.json", 600)):
        (folder / name).write_text("{}")
        os.utime(folder / name, (NOW - age, NOW - age))
    shown = pulse.lines(state, NOW, DAY)
    assert "queue: shown, never answered: old.json, 3d" in shown
    assert not any("new.json" in line for line in shown)
