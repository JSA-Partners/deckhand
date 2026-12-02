from __future__ import annotations

from deckhand import crew, feature_items, features, queue
from deckhand.fleet import Fleet
from deckhand.store.fake import FakeStore
from tests.test_clock import started
from tests.test_crew import BEA, CY, joined, owned
from tests.test_feature_approval import expect, load, reviewed, setup
from tests.test_queue import ME

UNDECIDED = "ACME-2: decision item Send receipts by email is not decided"


def lines(store: FakeStore, me: str) -> list[list[str]]:
    feature = load(store)
    found = feature_items.items(
        store, "ACME", feature, Fleet([], ""), ({}, {}), frozenset(), frozenset(), crew.role(feature, me)
    )
    return [item.lines for item in found]


def test_an_open_decision_item_reaches_every_crew_member():
    store = owned()
    joined(store, BEA)
    expect(store, "s2", "receipts", "Send receipts by email")
    assert features.replanning(load(store))
    assert [lines(store, who) for who in (ME, BEA, CY)] == [[[UNDECIDED]], [[UNDECIDED]], []]


def test_the_approval_item_reaches_every_crew_member():
    store = owned()
    joined(store, BEA)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed(store)
    assert [lines(store, who) for who in (ME, BEA, CY)] == [[[queue.REAPPROVE]], [[queue.REAPPROVE]], []]


def test_a_feature_with_no_owner_gives_everyone_its_approval_item():
    store = owned(lead=None)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    reviewed(store)
    assert lines(store, CY) == lines(store, ME) == [[queue.REAPPROVE]]


def test_the_planning_item_ages_from_the_clock():
    store = setup()
    started(store, "2026-11-30T09:15:00Z")
    feature = load(store)
    found = feature_items.items(store, "ACME", feature, Fleet([], ""), ({}, {}), frozenset(), frozenset(), crew.PLANS)
    [planning] = [i for i in found if i.kind == "planning"]
    assert planning.at == "2026-11-30T09:15:00Z"
