from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from deckhand import claims, invariants, signoff, status
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.implplan import ImplPlan
from deckhand.store.fake import FakeStore
from deckhand.store.state import LocalState
from tests.test_implplan import BASE, Git, manifest
from tests.test_invariants import Recording
from tests.test_status import AT, FACTS
from tests.test_step_review import PLAN, TEAM, planned, repo

__all__ = ["repo"]

BRANCH = "acme-1-orders"


def store_with_story() -> FakeStore:
    store = FakeStore(viewer="ann")
    store.create_issue("s1", "ACME", "One", "", None, [])
    store.writes.clear()
    return store


def test_me_is_the_viewer_of_the_given_store():
    assert claims.me(FakeStore(viewer="ann")) == "ann"


def test_claim_is_idempotent():
    store = store_with_story()
    claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "story", 1)
    claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "story", 1)
    assert store.writes == [("assign", "s1", "ann"), ("put_record", "s1", claims.KIND, "s1")]
    assert store.issue("s1")["assignee"] == "ann"


def test_claim_refuses_taken_story():
    store = store_with_story()
    store.assign("s1", "bob")
    store.writes.clear()
    with pytest.raises(Refusal, match="^ACME-1 belongs to bob$"):
        claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "story", 1)
    assert store.writes == []


def test_claim_reads_the_assignee_uncached_and_refuses_a_newer_one():
    store = store_with_story()
    seen = store.issue("s1")
    store.assign("s1", "bob")
    store.writes.clear()
    with pytest.raises(Refusal, match="^ACME-1 was just taken by bob$"):
        claims.claim(store, seen, "ann", "Ann", BRANCH, "story", 1)
    assert store.writes == []


def test_claim_refuses_when_the_response_names_someone_else(monkeypatch: pytest.MonkeyPatch):
    store = store_with_story()
    monkeypatch.setattr(store, "assign", lambda issue, user: FakeStore.assign(store, issue, "bob"))
    with pytest.raises(Refusal, match="^ACME-1 was just taken by bob$"):
        claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "story", 1)
    assert claims.latest(store.records("s1")) is None


def test_claim_writes_a_claim_record_with_the_branch():
    store = store_with_story()
    claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "story", 1)
    latest = claims.latest(store.records("s1"))
    wanted = {"by": "ann", "name": "Ann", "branch": BRANCH, "launch": "story", claims.TENURE: 1}
    assert latest is not None and latest.data == wanted


def test_a_draft_claim_writes_its_record_and_assigns_nobody():
    store = store_with_story()
    claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "draft", 1)
    held = claims.latest(store.records("s1"), draft=True)
    assert claims.latest(store.records("s1")) is None
    assert store.issue("s1")["assignee"] is None and store.writes == [("put_record", "s1", claims.KIND, "s1:draft")]
    assert held is not None and (held.data["by"], held.data["launch"]) == ("ann", "draft")


def test_a_draft_claim_from_a_stale_read_refuses_a_story_now_someone_elses():
    store = store_with_story()
    seen = store.issue("s1")
    store.assign("s1", "bob")
    store.writes.clear()
    with pytest.raises(Refusal, match="^ACME-1 was just taken by bob$"):
        claims.claim(store, seen, "ann", "Ann", BRANCH, "draft", 1)
    assert store.writes == []


def test_a_build_claim_after_a_draft_claim_assigns_its_operator():
    store = store_with_story()
    claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "draft", 1)
    claims.claim(store, store.issue("s1"), "bob", "Bob", BRANCH, "story", 2)
    held = claims.latest(store.records("s1"))
    assert store.issue("s1")["assignee"] == "bob" and held is not None and held.data["by"] == "bob"
    with pytest.raises(Refusal, match="^ACME-1 belongs to bob$"):
        claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "story", 2)


def test_an_unassigned_story_is_held_only_under_the_readers_own_draft_claim():
    store = store_with_story()
    assert not claims.holds(store.issue("s1"), store.records("s1"), "ann")
    claims.claim(store, store.issue("s1"), "ann", "Ann", BRANCH, "draft", 1)
    records = store.records("s1")
    assert claims.holds(store.issue("s1"), records, "ann") and not claims.holds(store.issue("s1"), records, "bob")
    claims.claim(store, store.issue("s1"), "bob", "Bob", BRANCH, "story", 2)
    records = store.records("s1")
    assert claims.holds(store.issue("s1"), records, "bob") and not claims.holds(store.issue("s1"), records, "ann")
    unassigned = {**store.issue("s1"), "assignee": None, "assignee_name": None}
    assert not claims.holds(unassigned, records, "ann")


def test_owned_now_refuses_anyone_but_the_assignee_read_now():
    store = store_with_story()
    seen = store.issue("s1")
    store.assign("s1", "ann")
    claims.owned_now(store, seen, "ann")
    with pytest.raises(Refusal, match="^ACME-1 belongs to ann$"):
        claims.owned_now(store, seen, "bob")
    store.assign("s1", None)
    with pytest.raises(Refusal, match="^ACME-1 has no owner in Linear$"):
        claims.owned_now(store, seen, "ann")


def test_local_me_reads_the_snapshot(tmp_path: Path):
    assert claims.local_me(tmp_path) is None
    with LocalState(tmp_path / "deckhand.db") as rows:
        status.put(rows, status.snapshot(AT, "ACME", FACTS | {"me": "ann"}, [], []))
    assert claims.local_me(tmp_path) == "ann"


def test_owned_passes_the_owner_and_an_unclaimed_story():
    store = store_with_story()
    claims.owned(store.issue("s1"), "ann")
    store.assign("s1", "ann")
    claims.owned(store.issue("s1"), "ann")
    with pytest.raises(Refusal, match="^ACME-1 belongs to ann$"):
        claims.owned(store.issue("s1"), "bob")


def test_race_loser_next_write_refuses(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    claims.claim(store, store.issue("s1"), "ann", "ann", BRANCH, "story", 1)
    store.assign("s1", "bob")
    assert store.issue("s1")["assignee"] == "bob"
    plan, found = tmp_path / "again.md", tmp_path / "again.json"
    plan.write_text(PLAN + "- [ ] more\n")
    found.write_text(json.dumps(manifest()))
    store.writes.clear()
    with pytest.raises(Refusal, match="^ACME-1 belongs to bob$"):
        ImplPlan(store, Git(BASE), repo, me=lambda: "ann").apply(
            ["s1", *TEAM, "--plan", str(plan), "--manifest", str(found)]
        )
    assert store.writes == []
    ImplPlan(store, Git(BASE), repo, me=lambda: "bob").apply(
        ["s1", *TEAM, "--plan", str(plan), "--manifest", str(found)]
    )
    assert store.writes


def test_latest_breaks_a_tie_on_seq_and_at_by_the_writer():
    first = replace(Record(claims.KIND, "s1", "ann", "agent:engine", {"by": "ann"}), at=AT, seq=2)
    second = replace(Record(claims.KIND, "s1", "bob", "agent:engine", {"by": "bob"}), at=AT, seq=2)
    assert claims.latest([second, first]) == second
    assert claims.latest([first, second]) == second


def claim_by(by: str, tenure: int | None) -> Record:
    return Record(claims.KIND, "s1", by, "agent:engine", {"by": by} | ({claims.TENURE: tenure} if tenure else {}))


def test_a_fresh_tenure_follows_the_visible_one_and_a_continued_claim_keeps_it():
    assert claims.next_tenure([], fresh=True) == 1
    assert claims.next_tenure([claim_by("ann", None)], fresh=True) == 1
    assert claims.next_tenure([claim_by("bob", 4)], fresh=True) == 5
    assert claims.next_tenure([claim_by("bob", 4)], fresh=False) == 4
    assert claims.stamp([claim_by("bob", 4)]) == {claims.TENURE: 4} and claims.stamp([]) == {}


def test_a_plan_saved_after_a_claim_carries_its_tenure(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    claims.claim(store, store.issue("s1"), "ann", "ann", BRANCH, "story", 7)
    plan, found = tmp_path / "again.md", tmp_path / "again.json"
    plan.write_text(PLAN + "- [ ] more\n")
    found.write_text(json.dumps(manifest()))
    ImplPlan(store, Git(BASE), repo, me=lambda: "ann").apply(
        ["s1", *TEAM, "--plan", str(plan), "--manifest", str(found)]
    )
    [held] = [r for r in store.records("s1") if r.kind == "implplan"]
    assert held.data[claims.TENURE] == 7


class Turns:
    def __init__(self, order: list[str]) -> None:
        self._order = order
        self._done: set[str] = set()
        self._lock = threading.Condition()

    def _mine(self, who: str) -> bool:
        while self._order and self._order[0] in self._done:
            self._order.pop(0)
        return not self._order or self._order[0] == who

    def step(self, who: str, call: Callable[[], Any]) -> Any:
        with self._lock:
            self._lock.wait_for(lambda: self._mine(who))
            try:
                return call()
            finally:
                if self._order:
                    self._order.pop(0)
                self._lock.notify_all()

    def free(self, call: Callable[[], Any]) -> Any:
        with self._lock:
            return call()

    def finish(self, who: str) -> None:
        with self._lock:
            self._done.add(who)
            self._lock.notify_all()


class Gated:
    def __init__(self, store: Recording, who: str, turns: Turns) -> None:
        self._store, self._who, self._turns = store, who, turns

    def assignee(self, issue: str) -> str | None:
        return self._turns.step(self._who, lambda: self._store.assignee(issue))

    def assign(self, issue: str, user: str) -> str | None:
        return self._turns.step(self._who, lambda: self._store.assign(issue, user))

    def put_record(self, issue: str, record: Record) -> None:
        self._turns.step(self._who, lambda: self._store.put_record(issue, record))

    def __getattr__(self, name: str) -> Callable[..., Any]:
        found = getattr(self._store, name)
        return lambda *args, **kwargs: self._turns.free(lambda: found(*args, **kwargs))


@settings(max_examples=200, deadline=None)
@given(order=st.permutations(["ann", "ann", "ann", "bob", "bob", "bob"]))
def test_racing_claims_leave_one_owner_who_can_sign(order: list[str]):
    store = Recording(viewer="ann")
    store.create_issue("s1", "ACME", "One", "", None, [])
    seen = store.issue("s1")
    turns, won = Turns(list(order)), []

    def race(who: str) -> None:
        try:
            claims.claim(Gated(store, who, turns), seen, who, who.title(), BRANCH, "story", 1)
            won.append(who)
        except Refusal:
            pass
        finally:
            turns.finish(who)

    racers = [threading.Thread(target=race, args=(who,)) for who in ("ann", "bob")]
    for racer in racers:
        racer.start()
    for racer in racers:
        racer.join(timeout=5)
    assert not any(racer.is_alive() for racer in racers)
    owner = store.assignee("s1")
    assert owner in won
    if len(set(order[:3])) == 1:
        assert won == [order[0]]
    signs = [Record(signoff.KIND, "s1", "c1:d", "person:s", {"answer": signoff.SIGN, "by": who}) for who in won]
    kept = signoff.by_owner(signs, owner)
    assert [r.data["by"] for r in kept] == [owner]
    store.put_record("s1", kept[0])
    assert invariants.one_claim_wins(store.history()) == []
