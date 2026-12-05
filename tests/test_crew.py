from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import crew, features, ops, startable
from deckhand.features import FEATURE_LABEL
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from tests.test_clock import started
from tests.test_feature_approval import P1, approve_everything, load, reapprove, setup
from tests.test_queue import ME, Clock

BEA = "viewer-2"
CY = "viewer-3"
CLONE = Path("/w/widgets")


def owned(lead: str | None = ME) -> FakeStore:
    store = setup(FakeStore(now=Clock()))
    approve_everything(store)
    if lead is not None:
        store.set_project_lead(P1, lead)
    return store


def joined(store: FakeStore, user: str, answer: str = crew.YES) -> None:
    feature = load(store)
    assert feature.approval is not None
    data = {"answer": answer, "by": user}
    record = Record(crew.JOIN, f"{P1}:{user}", feature.approval.version, "person:s", data)
    ops.ensure_record(store.operator(user, user), features.anchor(store, feature)["id"], record)


def joined_in_planning(store: FakeStore, user: str) -> None:
    record = Record(crew.JOIN, f"{P1}:{user}", "v1", "person:s", {"answer": crew.YES, "by": user})
    ops.ensure_record(store.operator(user, user), features.anchor(store, load(store))["id"], record)


def work(store: FakeStore, story: str, kind: str) -> startable.Work:
    return startable.Work(store.issue(story), kind, CLONE)


def test_the_crew_is_the_owner_and_who_joined():
    store = owned()
    assert crew.members(load(store)) == frozenset({ME})
    joined(store, BEA)
    joined(store, CY, crew.NOT_NOW)
    feature = load(store)
    assert crew.members(feature) == frozenset({ME, BEA})
    assert [crew.crews(feature, who) for who in (ME, BEA, CY, None)] == [True, True, False, False]
    assert [crew.plans(feature, who) for who in (ME, BEA, CY)] == [True, False, False]


def test_joined_crew_stay_crew_while_a_feature_reads_planning():
    store = setup(FakeStore(now=Clock()))
    store.set_project_lead(P1, ME)
    joined_in_planning(store, BEA)
    feature = load(store)
    assert features.phase(feature) is features.Phase.PLANNING
    assert crew.members(feature) == frozenset({ME, BEA})
    assert (crew.crews(feature, BEA), crew.plans(feature, BEA), crew.role(feature, BEA)) == (True, False, crew.CREWS)


def test_a_feature_with_no_owner_is_crewed_and_planned_by_everyone():
    feature = load(owned(lead=None))
    assert features.owner(feature) == (None, None)
    assert (crew.crews(feature, CY), crew.plans(feature, CY)) == (True, True)


def test_only_the_owner_starts_draft_hands():
    store = owned()
    joined(store, BEA)
    store.set_issue_state("s2", "Done")
    store.assign("s2", CY)
    feature = load(store)
    works = [work(store, "s1", startable.DRAFT), work(store, "s1", startable.BUILD), work(store, "s2", startable.AFTER)]
    assert crew.reach(feature, ME, works) == works[:2]
    assert crew.reach(feature, BEA, works) == works[1:2]
    assert crew.reach(feature, CY, works) == works[2:]


def test_the_join_item_appears_once_and_not_now_quiets_it_until_reapproval():
    store = owned()
    [item] = crew.join_items(store, [load(store)], BEA)
    assert (item.kind, item.ref, item.title, item.next) == (
        crew.JOIN,
        "Alpha",
        "Join Alpha?",
        [f"decide context crew-join {P1}"],
    )
    assert item.lines == ["Join Alpha?", f"owned by {ME}"]
    joined(store, BEA, crew.NOT_NOW)
    assert crew.join_items(store, [load(store)], BEA) == []
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    assert crew.join_items(store, [load(store)], BEA) == []
    approve_everything(store)
    reapprove(store)
    assert [i.kind for i in crew.join_items(store, [load(store)], BEA)] == [crew.JOIN]
    joined(store, BEA)
    assert crew.join_items(store, [load(store)], BEA) == []


def test_no_join_item_without_an_unassigned_unblocked_story():
    store = owned()
    store.assign("s1", ME)
    store.relate("s1", "s2")
    approve_everything(store)
    reapprove(store)
    assert crew.join_items(store, [load(store)], BEA) == []


def test_waiting_on_names_the_owner_to_an_operator_outside_the_crew():
    store = owned()
    joined(store, BEA)
    assert crew.waiting_on(load(store), CY) is None
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    feature = load(store)
    assert [crew.waiting_on(feature, who) for who in (CY, BEA, ME)] == [ME, None, None]


def test_a_story_assigned_to_me_reaches_me_whoever_crews_the_feature():
    store = owned()
    store.assign("s1", CY)
    feature = load(store)
    works = [work(store, "s1", startable.BUILD), work(store, "s1", startable.DRAFT), work(store, "s2", startable.BUILD)]
    assert crew.reach(feature, CY, works) == works[:1]
    assert crew.reach(feature, ME, works) == works


def test_a_lead_with_no_name_reads_as_a_teammate_wherever_the_owner_is_named():
    store = owned()
    store._projects[P1]["lead_name"] = None
    [item] = crew.join_items(store, [load(store)], BEA)
    assert item.lines == ["Join Alpha?", "owned by a teammate"]
    joined(store, BEA)
    store.set_issue_text("s2", "Receipts by email", "Outcome: a receipt is sent.")
    assert crew.waiting_on(load(store), CY) == "a teammate"
    with pytest.raises(Refusal) as refusal:
        crew.planned(store, "ACME", BEA)
    assert refusal.value.rule == "only a teammate, who owns Alpha, plans it"


def test_a_map_goes_to_the_one_open_feature_the_person_plans():
    store = owned(BEA)
    mine = create_id("ACME:Beta", "feature")
    store.create_project(mine, "ACME", "Beta", "", [FEATURE_LABEL])
    store.set_project_dates(mine, "2026-11-30", "2026-12-07")
    started(store, "2026-11-30T00:00:00Z", mine)
    assert crew.planned(store, "ACME", ME).project["id"] == mine
    store.set_project_lead(mine, CY)
    with pytest.raises(Refusal, match=f"^you plan none of the open features: Beta \\({mine}\\), Alpha \\({P1}\\)$"):
        crew.planned(store, "ACME", ME)
