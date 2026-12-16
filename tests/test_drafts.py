from __future__ import annotations

import pytest

from deckhand import approval, claims, drafts, features, ops, queue
from deckhand.records import Record
from deckhand.store.fake import FakeStore
from tests.test_crew import BEA, owned
from tests.test_feature_approval import P1, load, mapped
from tests.test_queue import ME, started


def added(store: FakeStore) -> FakeStore:
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    mapped(store, "s3")
    assert load(store).reapproval_due
    return store.operator(BEA, "Bea")


def plain(store: FakeStore) -> list[str]:
    return approval.plain_gaps(store, "ACME", load(store))


def needs(feature: features.Feature) -> bool:
    return features.needs_draft(feature, next(s for s in feature.live if s["id"] == "s3"))


def claimed(store: FakeStore, who: str, launch: str) -> None:
    data = {"by": who, "name": who, "branch": "acme-3-refunds", "launch": launch}
    ops.ensure_record(store, "s3", Record(claims.KIND, "s3", who, claims.AUTHOR, data))


def test_a_story_added_after_approval_reads_its_draft_state_alike_on_every_machine():
    store = owned()
    other = added(store)
    assert plain(store) == plain(other) == ["ACME-3: it has no draft yet"]
    claimed(store, ME, queue.DRAFT_HAND)
    started(store, "s3", queue.DRAFT_HAND)
    assert plain(store) == plain(other) == ["ACME-3: its draft is being written"]
    ops.ensure_record(store, "s3", Record(queue.DRAFT, "s3", "d1", "agent:draft", {}))
    assert plain(store) == plain(other) == ["ACME-3: its draft is not taken"]
    ops.ensure_record(store, "s3", Record(queue.TAKEN, "s3", "d1", "agent:captain", {}))
    assert plain(store) == plain(other) == []


def test_the_owners_draft_claim_leaves_the_story_open_and_reads_as_written_on_a_crew_machine():
    store = owned()
    other = added(store)
    claims.claim(store, store.issue("s3"), ME, ME, "acme-3-refunds", queue.DRAFT_HAND, 1)
    assert other.issue("s3")["assignee"] is None
    assert plain(other) == ["ACME-3: its draft is being written"]


@pytest.mark.parametrize("builder", [ME, BEA])
def test_a_story_built_on_any_machine_needs_no_draft(builder: str):
    store = owned()
    other = added(store)
    held = store if builder == ME else other
    claimed(held, builder, queue.STORY_HAND)
    started(held, "s3")
    assert [needs(load(s)) for s in (store, other)] == [False, False]
    assert plain(store) == plain(other) == []


def test_a_story_a_hand_has_pushed_needs_no_draft_on_any_machine():
    store = owned()
    other = added(store)
    store.set_issue_state("s3", "In Progress")
    assert [needs(load(s)) for s in (store, other)] == [False, False]
    assert plain(store) == plain(other) == []


def draft_started() -> tuple[FakeStore, str]:
    store = owned()
    added(store)
    claimed(store, ME, queue.DRAFT_HAND)
    started(store, "s3", queue.DRAFT_HAND)
    start = queue.last_start(store.records("s3"), queue.DRAFT_HAND)
    assert start is not None
    return store, start.at


def test_only_a_draft_dropped_by_leaving_its_hand_stopped_is_left_stopped():
    store, at = draft_started()
    assert not drafts.left_stopped(store.records("s3"))
    drafts.left(store, "s3", at)
    assert drafts.left_stopped(store.records("s3"))
    dropped, _ = draft_started()
    ops.ensure_record(dropped, "s3", Record(queue.DROPPED_DRAFT, "s3", "d1", "agent:captain", {}))
    assert not drafts.left_stopped(dropped.records("s3"))
