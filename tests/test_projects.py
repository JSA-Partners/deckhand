from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from deckhand import asks, claims, cuts, features, projects, queue, settings
from deckhand.store.fake import FakeStore
from tests.test_feature_approval import P1, load, setup
from tests.test_step_hand import building

NOW = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("current", "wanted", "moves"),
    [
        ("backlog", projects.PLANNED, True),
        (None, projects.PLANNED, True),
        ("planned", projects.STARTED, True),
        ("started", projects.PLANNED, False),
        ("paused", projects.STARTED, False),
        ("started", projects.COMPLETED, True),
        ("completed", projects.CANCELED, False),
        ("canceled", projects.COMPLETED, False),
        ("planned", projects.PLANNED, False),
    ],
)
def test_a_project_only_moves_forward(current: str | None, wanted: str, moves: bool):
    assert projects.forward(current, wanted) is moves


def test_advance_writes_the_status_once_and_never_back():
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "")
    projects.advance(store, P1, projects.STARTED)
    projects.advance(store, P1, projects.STARTED)
    projects.advance(store, P1, projects.PLANNED)
    assert store.project(P1)["status"] == "started"
    assert [w for w in store.writes if w[0] == "set_project_status"] == [("set_project_status", P1, "started")]


def test_advance_on_a_gone_project_writes_nothing():
    store = FakeStore()
    projects.advance(store, P1, projects.CANCELED)
    assert store.writes == []


def test_an_unapproved_feature_wants_no_status():
    assert projects.wanted(load(setup())) is None


def test_an_approved_feature_wants_planned():
    assert projects.wanted(load(building())) == projects.PLANNED


def test_a_draft_hand_alone_leaves_the_feature_planned():
    store = building()
    story = store.issue("s1")
    store.put_record("s1", asks.hand_start(story, store.records("s1"), queue.DRAFT_HAND))
    assert projects.wanted(load(store)) == projects.PLANNED


def test_the_first_story_hand_wants_started():
    store = building()
    story = store.issue("s1")
    store.put_record("s1", asks.hand_start(story, store.records("s1"), queue.STORY_HAND))
    assert projects.wanted(load(store)) == projects.STARTED


def test_a_teammates_build_claim_wants_started_on_the_owners_machine():
    store = building()
    claims.claim(store, store.issue("s1"), "viewer-2", "Bea", "acme-1-orders", queue.STORY_HAND, 1)
    assert projects.wanted(load(store)) == projects.STARTED


def test_a_draft_claim_alone_leaves_the_feature_planned():
    store = building()
    claims.claim(store, store.issue("s1"), "viewer-2", "Bea", "acme-1-orders", queue.DRAFT_HAND, 1)
    assert projects.wanted(load(store)) == projects.PLANNED


def test_a_reshaped_feature_in_planning_ignores_the_claims_its_stories_carried_over():
    store = building()
    claims.claim(store, store.issue("s1"), "viewer-1", "Ada", "acme-1-orders", queue.STORY_HAND, 1)
    into, _ = cuts.reshape(store, "ACME", features.of_project(store, "ACME", P1), "viewer-1", "n1")
    store.set_project_dates(into, "2026-11-20", "2026-11-27")
    feature = features.load(store, store.project(into))
    assert features.phase(feature) is features.Phase.PLANNING
    assert projects.wanted(feature) is None


def test_a_released_feature_with_a_merge_wants_completed():
    store = building()
    store.set_issue_state("s1", "Done")
    store.set_issue_state("s2", "Canceled")
    feature = features.load(store, store.project(P1))
    assert projects.wanted(feature) == projects.COMPLETED


def test_a_released_feature_with_nothing_done_is_left_to_its_retirement():
    store = building()
    store.set_issue_state("s1", "Canceled")
    store.set_issue_state("s2", "Canceled")
    assert projects.wanted(features.load(store, store.project(P1))) is None


def _project(id: str, priority: int) -> dict:
    return {"id": id, "priority": priority}


def test_features_order_by_priority_with_no_priority_last_and_ties_kept():
    held = [_project("a", 0), _project("b", 3), _project("c", 1), _project("d", 3), _project("e", 4)]
    found = sorted(held, key=features.by_priority)
    assert [p["id"] for p in found] == ["c", "b", "d", "e", "a"]


def test_ordered_features_keep_the_order_they_came_in_when_none_has_a_priority():
    store = building()
    feature = load(store)
    other = replace(feature, project=feature.project | {"id": "p2"})
    assert projects.ordered([feature, other]) == [feature, other]
    urgent = replace(other, project=other.project | {"priority": 1})
    assert projects.ordered([feature, urgent]) == [urgent, feature]


def test_the_priority_pin_names_the_feature_on_the_settings_issue():
    feature = load(setup())
    pin = projects.priority_pin("ACME", feature, NOW)
    assert (pin.subject, pin.stories, pin.key) == (P1, [settings.issue_id("ACME")], "Alpha")


def test_a_priority_answer_sets_the_project_priority_once():
    store = setup()
    assert projects.made(store, "ACME", P1, "High") == {"priority": 2}
    assert projects.made(store, "ACME", P1, "High") == {"priority": 2}
    assert store.project(P1)["priority"] == 2
    assert [w for w in store.writes if w[0] == "set_project_priority"] == [("set_project_priority", P1, 2)]
