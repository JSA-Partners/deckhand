from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from deckhand import asks, claims, config, features, fleet, queue, reading, reassign, standing
from deckhand.actions import Remove, Stop
from deckhand.acts import Acts
from deckhand.reconcile import reconcile
from deckhand.records import HAND, Record
from deckhand.store.fake import FakeStore
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState
from tests.shell import Shell, row
from tests.test_reconcile import facts, held, launch, story
from tests.test_step_hand import ME, building, clone, state

__all__ = ["clone", "state"]

OLD = "bob/acme-1-orders"
STOPPED = "ACME-1 now belongs to bob; its hand is stopped"


def claimed(by: str, branch: str = OLD, at: str = "", seq: int = 0) -> Record:
    found = Record(claims.KIND, "s1", by, "agent:engine", {"by": by, "name": by, "branch": branch})
    return replace(found, at=at, seq=seq)


def in_progress(owner: str, *claims_by: str) -> FakeStore:
    store = building()
    store.assign("s1", owner)
    store.set_issue_state("s1", reassign.IN_PROGRESS)
    for by in claims_by:
        store.put_record("s1", claimed(by))
    return store


def test_reassigned_story_stops_the_old_owners_hand_with_a_line(clone: Path):
    store = in_progress("bob", ME, "bob")
    live = row("ACME-1", "working", "busy")
    [stop] = reconcile(facts(store, live, hands=(held(),)), store)
    assert stop == Stop("hand-ACME-1", "id-ACME-1", STOPPED, say=STOPPED)


def test_the_race_loser_is_stopped_even_when_its_claim_wins_the_tie(clone: Path):
    store = in_progress("bob")
    feature = features.current(store, "ACME")
    assert feature is not None
    tied = [claimed("bob", at="2026-12-01T10:00:00.000Z", seq=3), claimed(ME, at="2026-12-01T10:00:00.001Z", seq=3)]
    feature = replace(feature, records={**feature.records, "s1": [*feature.records["s1"], *tied]})
    latest = claims.latest(feature.records["s1"])
    assert latest is not None and latest.data["by"] == ME
    hands = fleet.hands(fleet.sessions(Shell(row("ACME-1", "working", "busy"))).sessions)
    assert reassign.stops(feature, ME, hands) == [Stop("hand-ACME-1", "id-ACME-1", STOPPED, say=STOPPED)]


def test_a_hand_of_a_story_still_mine_or_unassigned_is_not_stopped(clone: Path):
    live = row("ACME-1", "working", "busy")
    for owner in (ME, None):
        store = building()
        if owner is not None:
            store.assign("s1", owner)
        found = reconcile(facts(store, live, hands=(held(),), cap=2), store)
        assert not any(isinstance(action, Stop) for action in found)


def test_reassigned_story_starts_fresh_for_the_new_owner_from_the_pushed_branch(clone: Path, tmp_path: Path):
    store = in_progress(ME, "bob")
    assert reconcile(facts(store), store) == [launch(store, clone)]
    assert reassign.branch(story(store, "ACME-1"), store.records("s1")) == OLD
    shell = Shell(pushed=(OLD,))
    store.writes.clear()
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, shell).run(launch(store, clone)) is None
    worktree = clone / ".worktrees" / OLD
    assert ["git", "worktree", "add", "-b", OLD, str(worktree), f"origin/{OLD}"] in [argv for argv, _ in shell.calls]
    latest = claims.latest(store.records("s1"))
    assert latest is not None and latest.data == {"by": ME, "name": ME, "branch": OLD, "launch": "story"}
    assert ("assign", "s1", ME) not in store.writes


def test_same_operator_on_another_machine_is_still_held_elsewhere(clone: Path):
    for claims_by in ((), (ME,), ("bob", ME)):
        store = in_progress(ME, *claims_by)
        assert reassign.held_elsewhere(story(store, "ACME-1"), store.records("s1"), ME)
        assert reconcile(facts(store), store) == [launch(store, clone, "ACME-2")]


def test_a_story_with_a_local_start_or_the_latest_claim_by_another_is_not_held_elsewhere(clone: Path):
    store = in_progress(ME, "bob")
    assert not reassign.held_elsewhere(story(store, "ACME-1"), store.records("s1"), ME)
    start = Record(asks.HAND_START, "s1", "", HAND, {"kind": queue.STORY_HAND, "session": "hand-ACME-1"})
    mine = in_progress(ME, ME)
    assert not reassign.held_elsewhere(story(mine, "ACME-1"), [*mine.records("s1"), start], ME)


def test_the_branch_is_none_while_the_latest_claim_is_the_owners():
    store = in_progress(ME, "bob", ME)
    assert reassign.branch(story(store, "ACME-1"), store.records("s1")) is None
    assert reassign.branch(story(store, "ACME-1"), []) is None


def test_a_reassignment_stop_keeps_the_worktree_and_reads_under_team(clone: Path, tmp_path: Path):
    store = in_progress("bob", ME, "bob")
    live = row("ACME-1", "working", "busy")
    [stop] = reconcile(facts(store, live, hands=(held(),)), store)
    shell = Shell(live)
    db = tmp_path / "deckhand.db"
    with LocalState(db) as rows:
        assert Acts(rows, LocalRecords(db), lambda: store, shell).run(stop) is None
    assert [argv for argv, _ in shell.calls] == [["claude", "stop", "id-ACME-1"]]
    stopped = row("ACME-1", "stopped")
    assert not any(isinstance(a, Remove) for a in reconcile(facts(store, stopped, hands=(held(),)), store))
    read = fleet.sessions(Shell(stopped))
    found = reading.read(store, lambda: store, "ACME", read, config.local(), datetime(2026, 12, 1, tzinfo=UTC))
    hands = standing.live(read.sessions)
    kinds = [(e.kind, e.ref) for e in standing.classify(found.facts | {"stories": found.facts["order"]}, hands)]
    assert (standing.TEAM, "ACME-1") in kinds
