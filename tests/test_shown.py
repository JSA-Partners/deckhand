from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from deckhand import fleet, shown
from deckhand.fleet import Fleet, Session
from deckhand.records import iso
from tests.shell import row
from tests.test_reconcile import alone, facts, held, mail
from tests.test_step_hand import clone, state

__all__ = ["clone", "state"]

NAME = "hand-ACME-1"


def test_a_name_busy_with_no_launch_resume_or_stop_is_neither_quiet_nor_counted(clone: Path):
    store = alone()
    found = replace(facts(store, row("ACME-1", "idle", "idle"), hands=(held(),)), busy=frozenset({NAME}))
    assert shown.held(found, frozenset()) == (frozenset(), 0, frozenset())


def test_a_reserved_hand_whose_resume_is_in_flight_counts_once_and_stays_resuming(clone: Path):
    store = alone()
    found = facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(mail(),), unheard=frozenset({1}))
    assert shown.held(found, frozenset({NAME})) == (frozenset({"ACME-1"}), 1, frozenset({NAME}))
    assert shown.held(found, frozenset()) == (frozenset({"ACME-1"}), 1, frozenset({NAME}))


def since(reads: list[tuple[fleet.Fleet, frozenset[str]]]) -> list[str]:
    seen, found = {}, []
    for read, idle in reads:
        stamped, seen = shown.stamped(read, idle, seen)
        found += [s.since for s in stamped.sessions]
    return found


WAITING = Session("id-1", NAME, "sid", "/w", iso(1795000000000), "blocked", "waiting", fleet.PERMISSION)


def test_a_wait_keeps_the_read_that_first_saw_it_until_it_clears():
    working = replace(WAITING, state="working", status="busy", waiting_for=None)
    reads = [
        (Fleet([s], read_at=at), frozenset())
        for at, s in zip(range(100, 500, 100), (WAITING, WAITING, working, WAITING), strict=True)
    ]
    assert since(reads) == [iso(100000), iso(100000), "", iso(400000)]


def test_an_idle_hand_is_stamped_from_the_read_that_first_saw_it_idle():
    idle = replace(WAITING, status="idle", waiting_for=None)
    reads = [(Fleet([idle], read_at=at), names) for at, names in ((100, {NAME}), (200, {NAME}), (300, set()))]
    assert since([(read, frozenset(names)) for read, names in reads]) == [iso(100000), iso(100000), ""]


def test_a_wait_of_another_kind_is_a_new_wait():
    sandbox = replace(WAITING, waiting_for="sandbox request")
    assert since([(Fleet([WAITING], read_at=100), frozenset()), (Fleet([sandbox], read_at=200), frozenset())]) == [
        iso(100000),
        iso(200000),
    ]


def test_a_failed_fleet_read_keeps_what_was_seen():
    failed = Fleet([], "the fleet read failed", 200)
    reads = [
        (Fleet([WAITING], read_at=100), frozenset()),
        (failed, frozenset()),
        (Fleet([WAITING], read_at=300), frozenset()),
    ]
    assert since(reads) == [iso(100000), iso(100000)]


def test_a_hand_blocked_on_nothing_is_stamped_from_the_read_that_first_saw_it():
    retrying = replace(WAITING, status="busy", waiting_for=None)
    working = replace(WAITING, state="working", status="busy", waiting_for=None)
    reads = [(Fleet([s], read_at=at), frozenset()) for at, s in ((100, retrying), (200, retrying), (300, working))]
    assert since(reads) == [iso(100000), iso(100000), ""]
