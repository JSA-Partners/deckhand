from __future__ import annotations

from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from deckhand import asks, config, features, invariants, order, queue, startable, versions
from deckhand.records import Record
from tests.test_feature_approval import P1, load, mapped, reapprove, reviewed, setup, taken
from tests.test_invariants import Recording
from tests.test_reconcile import started
from tests.test_step_hand import ME, building, clone

__all__ = ["clone"]


def test_a_story_added_mid_build_is_drafted_then_waits_for_the_approval(clone: Path):
    store = building()
    store.assign("s2", "someone-else")
    started(store, "s1")
    store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
    mapped(store, "s3")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert (features.phase(feature), feature.reapproval_due) == (features.Phase.BUILDING, True)
    clones = config.local().clones
    found = [(w.story["identifier"], w.kind) for w in startable.startable(store, feature, ME, clones)]
    assert found == [("ACME-1", startable.BUILD), ("ACME-3", startable.DRAFT)]
    store.put_record("s3", Record(queue.TAKEN, "s3", "d1", "agent:captain", {}))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    edges = order.edges(store, feature)
    added = next(s for s in feature.live if s["identifier"] == "ACME-3")
    assert startable.why_not(store, feature, added, ME, edges, clones) == "ACME-3 waits for the changed plan's approval"


CLONES = {"widgets": Path("/clones/widgets")}


@settings(max_examples=200, deadline=None)
@given(
    approval=st.sampled_from(["missing", "agent", "current", "not current"]),
    before=st.sampled_from([None, queue.DRAFT_HAND, queue.STORY_HAND]),
    owner=st.sampled_from([None, ME, "bob"]),
)
def test_no_story_hand_starts_without_a_current_approval(approval: str, before: str | None, owner: str | None):
    store = setup(Recording())
    reviewed(store)
    for story in ("s1", "s2"):
        mapped(store, story)
        taken(store, story)
    if owner is not None:
        store.assign("s1", owner)
    if approval == "agent":
        version = versions.version_for(store, load(store), features.APPROVAL, P1)
        anchor = features.anchor(store, load(store))["id"]
        store.put_record(anchor, Record(features.APPROVAL, P1, version, "agent:captain", {"answer": "Approve"}))
    elif approval != "missing":
        reapprove(store)
    unapproved = approval in ("missing", "agent")
    if before is not None and (not unapproved or before == queue.DRAFT_HAND):
        started(store, "s1", before)
    if approval == "not current":
        store.create_issue("s3", "ACME", "Refunds", "Outcome: a refund is paid.", P1, ["widgets"])
        mapped(store, "s3")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert (feature.approval is None, feature.reapproval_due) == (unapproved, approval == "not current")
    edges = order.edges(store, feature)
    for story in feature.live:
        launch = startable.launch_of(startable.kind(feature, story))
        if launch != queue.STORY_HAND or startable.why_not(store, feature, story, ME, edges, CLONES) is not None:
            continue
        records = feature.records.get(story["id"], [])
        if queue.last_start(records, queue.STORY_HAND) is None:
            assert feature.approval is not None and not feature.reapproval_due
        store.put_record(story["id"], asks.hand_start(story, records, queue.STORY_HAND))
    assert invariants.approved_before_build(store.history(P1)) == []
