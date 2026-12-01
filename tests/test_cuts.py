from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import asks, claims, cuts, features, settings, startable, strays
from deckhand.features import FEATURE_LABEL, Phase
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.store.fake import FakeStore
from tests.test_feature_approval import P1
from tests.test_queue import ME, alpha

SETTINGS = settings.issue_id("ACME")
NEW = create_id(f"ACME:reshaped:{P1}:n1", features.PURPOSE)


def building() -> FakeStore:
    store = alpha()
    store.add_repository_label("ACME", "widgets")
    data = {"by": ME, "name": ME, "branch": "acme-2-receipts", "launch": "story"}
    store.put_record("s2", Record(claims.KIND, "s2", ME, claims.AUTHOR, data))
    return store


def feature(store: FakeStore, project: str = P1) -> features.Feature:
    return features.of_project(store, "ACME", project)


def test_drop_moves_the_story_out_of_its_feature():
    store = building()
    store.writes.clear()
    cuts.drop(store, store.issue("s2"))
    assert store.writes == [("set_issue_project", "s2", None)]
    assert [s["id"] for s in feature(store).stories] == ["s1"]


@pytest.mark.xfail(strict=True, reason="Question 1")
def test_drop_cancels_when_the_person_allowed_it():
    store = building()
    store.writes.clear()
    cuts.drop(store, store.issue("s2"))
    assert store.writes == [("cancel_issue", "s2")]


def test_a_cut_records_each_open_story_and_drops_it():
    store = building()
    store.set_issue_state("s1", "Done")
    store.writes.clear()
    dropped = cuts.cut(store, "ACME", feature(store), "deadline", ME, "n1")
    assert [s["id"] for s in dropped] == ["s2"]
    assert store.writes == [("put_record", SETTINGS, cuts.KIND, f"{P1}:s2"), ("set_issue_project", "s2", None)]
    [held] = cuts.of(store.records(SETTINGS), P1)
    assert held.version == "n1"
    assert held.data == {
        "ref": "ACME-2",
        "title": "Receipts",
        "cause": "deadline",
        "missed_by": "",
        "for": "",
        "into": "",
        "branch": "acme-2-receipts",
        "assignee": ME,
        "label": "widgets",
        "plannable": [],
        "by": ME,
    }
    assert features.phase(feature(store)) is Phase.RELEASED


def test_reshape_moves_the_open_stories_to_a_new_parked_feature():
    store = building()
    store.set_issue_state("s1", "Done")
    store.writes.clear()
    into, moved = cuts.reshape(store, "ACME", feature(store), ME, "n1")
    assert (into, [s["id"] for s in moved]) == (NEW, ["s2"])
    assert store.writes == [
        ("create_project", NEW),
        ("put_record", SETTINGS, cuts.KIND, f"{P1}:s2"),
        ("put_record", "s2", cuts.RESHAPED, NEW),
        ("set_issue_project", "s2", NEW),
    ]
    project = store.project(NEW)
    assert project is not None
    assert (project["name"], project["start_date"], project["target_date"]) == ("Alpha (reshaped)", None, None)
    assert project["description"] == f"Reference (not a decision):\n- Alpha ({P1})"
    assert project["labels"] == [FEATURE_LABEL]
    assert [p["id"] for p in features.parked(store, "ACME")] == [NEW]
    [held] = cuts.of(store.records(SETTINGS), P1)
    assert (held.data["cause"], held.data["into"], held.data["branch"]) == ("reshaped", NEW, "acme-2-receipts")
    [reshaped] = [r for r in store.records("s2") if r.kind == cuts.RESHAPED]
    assert (reshaped.subject, reshaped.version, reshaped.data["from"]) == (NEW, "n1", P1)
    assert [s["id"] for s in store.project_issues(NEW)] == ["s2"]
    assert features.phase(feature(store)) is Phase.RELEASED


def test_reshape_with_nothing_done_unlabels_the_old_project():
    store = building()
    store.writes.clear()
    into, moved = cuts.reshape(store, "ACME", feature(store), ME, "n1")
    assert [s["id"] for s in moved] == ["s1", "s2"]
    assert store.writes[-2:] == [("set_project_dates", P1, None, None), ("set_project_labels", P1, [])]
    assert [p["id"] for p in features.team_features(store, "ACME")] == [into]
    assert [p["id"] for p in features.parked(store, "ACME")] == [into]
    assert features.open_features(store, "ACME") == ([], [])


def test_a_cut_of_every_story_with_nothing_done_retires_the_feature():
    store = building()
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1")
    assert features.team_features(store, "ACME") == []
    assert len(cuts.of(store.records(SETTINGS), P1)) == 2


def test_records_before_a_reshape_do_not_count():
    def record(kind: str, at: str, subject: str = "s1") -> Record:
        return Record(kind, subject, "v", "a", {}, at=at)

    old = [record(k, "2026-11-20T00:00:00.000Z") for k in (asks.HAND_START, "discovered", "plannable", "stub")]
    moved = record(cuts.RESHAPED, "2026-11-21T00:00:00.000Z", NEW)
    fresh = record(asks.HAND_START, "2026-11-22T00:00:00.000Z")
    held = [*old, moved, fresh]
    kinds = frozenset({asks.HAND_START, "discovered", "plannable"})
    assert cuts.since_reshape(held, kinds) == [old[3], moved, fresh]
    assert cuts.after_reshape(held) == [*old[1:], moved, fresh]
    assert cuts.since_reshape(old, kinds) == old


def test_cutting_the_anchor_story_keeps_the_approval(tmp_path: Path):
    store = building()
    before = feature(store)
    anchor = features.anchor(store, before)
    assert anchor["id"] == "s1"
    cuts.note(store, "ACME", before, anchor, "discovered", ME, "b", **{"for": "b", "missed_by": "rule"})
    cuts.drop(store, anchor)
    after = feature(store)
    [heal] = strays.heals(store, after, ME)
    assert (heal.left, heal.anchor, heal.record.kind) == ("s1", "s2", features.APPROVAL)
    works = [startable.Work(store.issue("s2"), startable.DRAFT, tmp_path)]
    assert strays.guarded(store, after, works) == []
