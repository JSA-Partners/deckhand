from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from deckhand import clock, settings
from deckhand.features import FEATURE_LABEL
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore

P1 = create_id("ACME:Alpha", "feature")
SETTINGS = settings.issue_id("ACME")
STARTED = datetime(2026, 11, 30, 9, 15, tzinfo=UTC)


def budgeted(store: FakeStore, project: str = P1, weeks: int = 1, at: str = "2026-11-30T09:15:00Z") -> None:
    store.put_record(SETTINGS, Record(clock.BUDGET, project, at, clock.AUTHOR, {"weeks": weeks, "by": "viewer-1"}))


def started(store: FakeStore, at: str, project: str = P1) -> None:
    store.put_record(SETTINGS, Record(clock.CLOCK, project, at, clock.AUTHOR, {"started": at, "by": "viewer-1"}))


def parked() -> FakeStore:
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings())
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    return store


def project(store: FakeStore) -> dict:
    found = store.project(P1)
    assert found is not None
    return found


def test_start_writes_the_clock_and_one_week_of_dates():
    store = parked()
    store.writes.clear()
    assert clock.start(store, "ACME", project(store), STARTED) == "2026-12-07"
    assert store.writes == [
        ("create_issue", SETTINGS),
        ("cancel_issue", SETTINGS),
        ("put_record", SETTINGS, clock.CLOCK, P1),
        ("set_project_dates", P1, "2026-11-30", "2026-12-07"),
    ]
    [held] = [r for r in store.records(SETTINGS) if r.kind == clock.CLOCK]
    assert (held.version, held.data) == ("2026-11-30T09:15:00Z", {"started": "2026-11-30T09:15:00Z", "by": "viewer-1"})


def test_start_leaves_a_running_clock_alone():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    store.writes.clear()
    assert clock.start(store, "ACME", project(store), STARTED + timedelta(days=2)) == "2026-12-07"
    assert store.writes == []


def test_days_used_are_calendar_days_and_the_deadline_is_exact():
    store = parked()
    started(store, "2026-11-30T23:00:00Z")
    store.set_project_dates(P1, "2026-11-30", "2026-12-07")
    early = clock.of(store, "ACME", project(store), datetime(2026, 12, 1, 1, tzinfo=UTC))
    assert early is not None and early.days_used == 1 and early.elapsed < 0.1 and not early.over
    late = clock.of(store, "ACME", project(store), datetime(2026, 12, 7, 23, tzinfo=UTC))
    assert late is not None and late.over and late.deadline == datetime(2026, 12, 7, 23, tzinfo=UTC)
    before = clock.of(store, "ACME", project(store), datetime(2026, 12, 7, 22, 59, tzinfo=UTC))
    assert before is not None and not before.over


def test_half_passes_after_three_and_a_half_days():
    store = parked()
    started(store, "2026-11-30T09:15:00Z")
    store.set_project_dates(P1, "2026-11-30", "2026-12-07")
    at = [STARTED + timedelta(days=3, hours=12), STARTED + timedelta(days=3, hours=12, minutes=1)]
    found = [clock.of(store, "ACME", project(store), now) for now in at]
    assert [c.half for c in found if c is not None] == [False, True]


def test_an_edited_target_date_changes_nothing():
    store = parked()
    started(store, "2026-11-30T09:15:00Z")
    store.set_project_dates(P1, "2026-11-30", "2026-12-30")
    found = clock.of(store, "ACME", project(store), STARTED + timedelta(days=7))
    assert found is not None and found.budget_days == 7 and found.over


def test_the_budget_sets_the_weeks():
    store = parked()
    started(store, "2026-11-30T09:15:00Z")
    store.set_project_dates(P1, "2026-11-30", "2026-12-07")
    budgeted(store, weeks=2)
    found = clock.of(store, "ACME", project(store), STARTED + timedelta(days=8))
    assert found is not None and (found.weeks, found.set, found.recorded, found.over) == (2, True, True, False)


def test_a_feature_with_no_clock_reads_linears_dates():
    store = parked()
    store.set_project_dates(P1, "2026-11-16", "2026-11-30")
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    found = clock.of(store, "ACME", project(store), now)
    assert found is not None and (found.weeks, found.recorded, found.days_used) == (2, False, 4)
    assert found.started == datetime(2026, 11, 16, tzinfo=UTC)
    store.set_project_dates(P1, "2026-11-16", "2026-11-26")
    found = clock.of(store, "ACME", project(store), now)
    assert found is not None and (found.weeks, found.recorded, found.budget_days) == (1, False, 7)


def test_a_parked_feature_has_no_clock():
    store = parked()
    assert clock.of(store, "ACME", project(store), STARTED) is None
    clock.start(store, "ACME", project(store), STARTED)
    clock.stop(store, "ACME", project(store))
    assert clock.of(store, "ACME", project(store), STARTED) is None
    assert clock.since(store, "ACME", project(store)) == ""


def test_stop_writes_an_empty_start_and_clears_the_dates():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    store.writes.clear()
    clock.stop(store, "ACME", project(store))
    assert store.writes == [("put_record", SETTINGS, clock.CLOCK, P1), ("set_project_dates", P1, None, None)]


def test_a_malformed_start_falls_back_to_linears_dates():
    store = parked()
    started(store, "yesterday")
    store.set_project_dates(P1, "2026-11-30", "2026-12-07")
    found = clock.of(store, "ACME", project(store), STARTED)
    assert found is not None and not found.recorded


def test_a_second_operator_reads_the_same_budget():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    budgeted(store, weeks=2)
    other = store.operator("viewer-2", "Bea")
    now = STARTED + timedelta(days=9)
    mine, theirs = (clock.of(held, "ACME", project(held), now) for held in (store, other))
    assert mine == theirs and theirs is not None and (theirs.weeks, theirs.days_used) == (2, 9)


def test_since_is_the_clocks_start():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    assert clock.since(store, "ACME", project(store)) == "2026-11-30T09:15:00Z"


def test_set_weeks_moves_the_target_date_from_the_clock():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    store.writes.clear()
    assert clock.set_weeks(store, "ACME", project(store), 2) == {"weeks": 2}
    assert store.writes == [("set_project_dates", P1, "2026-11-30", "2026-12-14")]


def test_the_budget_is_set_only_in_planning():
    from tests.test_feature_approval import approve_everything, setup

    store = setup()
    approve_everything(store)
    store.writes.clear()
    with pytest.raises(Refusal, match="its budget is set only in planning"):
        clock.set_budget(store, "ACME", P1, 2, STARTED)
    assert store.writes == []


def test_a_budget_set_from_chat_is_the_one_the_clock_reads():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    clock.set_budget(store, "ACME", P1, 2, STARTED + timedelta(hours=1))
    found = clock.of(store, "ACME", project(store), STARTED + timedelta(hours=2))
    assert found is not None and (found.weeks, found.set) == (2, True)
    assert project(store)["target_date"] == "2026-12-14"


def test_a_budget_from_before_the_clock_restarted_is_not_carried():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    budgeted(store, weeks=2)
    clock.stop(store, "ACME", project(store))
    later = STARTED + timedelta(days=3)
    assert clock.start(store, "ACME", project(store), later) == "2026-12-10"
    found = clock.of(store, "ACME", project(store), later)
    assert found is not None and (found.weeks, found.set) == (1, False)


def test_a_budget_the_captain_saves_names_no_person_and_an_older_one_still_reads():
    store = parked()
    clock.start(store, "ACME", project(store), STARTED)
    clock.set_budget(store, "ACME", P1, 2, STARTED + timedelta(hours=1))
    [held] = [r for r in store.records(SETTINGS) if r.kind == clock.BUDGET]
    assert held.author == "agent:captain" and held.data["by"] == store.viewer()["id"]
    old = parked()
    clock.start(old, "ACME", project(old), STARTED)
    data = {"weeks": 2, "by": "viewer-1"}
    old.put_record(SETTINGS, Record(clock.BUDGET, P1, clock.stamp(STARTED), "person:feature", data))
    found = clock.of(old, "ACME", project(old), STARTED)
    assert found is not None and (found.weeks, found.set) == (2, True)
