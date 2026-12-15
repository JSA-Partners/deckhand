from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import asks, claims, clock, cuts, features, fleet, settings, startable, strays
from deckhand.actions import ClosePull, Stop
from deckhand.features import FEATURE_LABEL, Phase
from deckhand.linear.client import LinearError
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from tests.shell import Shell, row
from tests.test_feature_approval import P1
from tests.test_queue import ME, OTHER, alpha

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
        "feature": "Alpha",
        "cause": "deadline",
        "missed_by": "",
        "for": "",
        "into": "",
        "branch": "acme-2-receipts",
        "assignee": ME,
        "label": "widgets",
        "plannable": [],
        "missed": "",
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
    assert store.writes[-3:] == [
        ("set_project_dates", P1, None, None),
        ("set_project_labels", P1, []),
        ("set_project_status", P1, "canceled"),
    ]
    assert [p["id"] for p in features.team_features(store, "ACME")] == [into]
    assert [p["id"] for p in features.parked(store, "ACME")] == [into]
    assert features.open_features(store, "ACME") == ([], [])


def test_a_cut_of_every_story_with_nothing_done_retires_the_feature():
    store = building()
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1")
    assert features.team_features(store, "ACME") == []
    assert len(cuts.of(store.records(SETTINGS), P1)) == 2


def test_a_retired_feature_leaves_its_clock_stopped():
    store = building()
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1")
    [held] = [r for r in store.records(SETTINGS) if (r.kind, r.subject) == (clock.CLOCK, P1)]
    assert held.data["started"] == ""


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


LATER = 2999000000000


def team(store: FakeStore) -> dict:
    return {(r.kind, r.subject): r for r in store.records(SETTINGS)}


def live(at: int = 1795000000000) -> dict:
    return fleet.hands(fleet.sessions(Shell(row("ACME-2", "working", "busy", at=at))).sessions)


def test_the_owners_engine_stops_a_cut_storys_hand_and_closes_its_pull_request(tmp_path: Path):
    store = building()
    store.set_issue_state("s1", "Done")
    cuts.cut(store, "ACME", feature(store), "deadline", ME, "n1")
    clones = {"widgets": tmp_path}
    line = "ACME-2 was cut from Alpha"
    stop = Stop("hand-ACME-2", "id-ACME-2", line, say=line)
    close = ClosePull("pull:ACME-2", "s2", "ACME-2", "Alpha", tmp_path, "acme-2-receipts")
    assert cuts.actions(team(store), ME, live(), clones, frozenset()) == [stop, close]
    assert cuts.actions(team(store), ME, live(), clones, frozenset({"s2"})) == [stop]
    assert cuts.actions(team(store), ME, live(LATER), clones, frozenset()) == [close]
    assert cuts.actions(team(store), ME, {}, {}, frozenset()) == []


def test_another_operators_engine_closes_nothing(tmp_path: Path):
    store = building()
    store.set_issue_state("s1", "Done")
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1")
    assert cuts.actions(team(store), OTHER, {}, {"widgets": tmp_path}, frozenset()) == []


def test_a_reshaped_storys_hand_stops_and_its_pull_request_stays(tmp_path: Path):
    store = building()
    store.set_issue_state("s1", "Done")
    cuts.reshape(store, "ACME", feature(store), ME, "n1")
    line = "ACME-2 moved to Alpha (reshaped)"
    found = cuts.actions(team(store), ME, live(), {"widgets": tmp_path}, frozenset())
    assert found == [Stop("hand-ACME-2", "id-ACME-2", line, say=line)]
    assert cuts.actions(team(store), ME, live(LATER), {"widgets": tmp_path}, frozenset()) == []


def test_a_cut_story_carries_the_lenses_its_findings_were_marked_plannable_in():
    store = building()
    store.set_issue_state("s1", "Done")
    data = {"by": ME, "lens": "security", "severity": "P2", "path": "a.py", "line": 1, "summary": "x"}
    store.put_record("s2", Record("plannable", "f1", "r1", "person:s", data | {"plannable": True}))
    store.put_record("s2", Record("plannable", "f2", "r1", "person:s", data | {"plannable": False, "lens": "tests"}))
    cuts.cut(store, "ACME", feature(store), "deadline", ME, "n1")
    [held] = cuts.of(store.records(SETTINGS), P1)
    assert held.data["plannable"] == ["security"]


def test_a_cut_keeps_the_storys_own_miss():
    store = building()
    store.set_issue_state("s1", "Done")
    store.put_record("s2", Record("discovered", "receipts", "1", "agent:map", {"missed_by": "example"}))
    cuts.cut(store, "ACME", feature(store), "deadline", ME, "n1")
    [held] = cuts.of(store.records(SETTINGS), P1)
    assert (held.data.get("missed"), held.data["missed_by"]) == ("example", "")


def test_a_miss_from_before_a_reshape_is_not_kept():
    store = building()
    store.set_issue_state("s1", "Done")
    old = Record("discovered", "receipts", "1", "agent:map", {"missed_by": "example"}, at="2026-11-20T00:00:00.000Z")
    moved = Record(cuts.RESHAPED, P1, "n0", cuts.AUTHOR, {"from": P1, "by": ME}, at="2026-11-21T00:00:00.000Z")
    held = features.of_project(store, "ACME", P1)
    held.records["s2"] = [*held.records.get("s2", []), old, moved]
    cuts.note(store, "ACME", held, store.issue("s2"), "deadline", ME, "n1")
    [record] = cuts.of(store.records(SETTINGS), P1)
    assert record.data.get("missed") == ""


def test_a_cut_story_of_another_team_keeps_its_own_label_and_pull_request(tmp_path: Path):
    store = building()
    store.set_issue_state("s1", "Done")
    store.add_repository_label("BETA", "gadgets")
    store.create_issue("s3", "BETA", "Gadgets", "Outcome: a gadget works.", P1, ["gadgets"])
    store.assign("s3", ME)
    data = {"by": ME, "name": ME, "branch": "beta-1-gadgets", "launch": "story"}
    store.put_record("s3", Record(claims.KIND, "s3", ME, claims.AUTHOR, data))
    cuts.cut(store, "ACME", feature(store), "deadline", ME, "n1")
    labels = {r.data["ref"]: r.data["label"] for r in cuts.of(store.records(SETTINGS), P1)}
    assert labels == {"ACME-2": "widgets", "BETA-1": "gadgets"}
    found = cuts.actions(team(store), ME, {}, {"gadgets": tmp_path}, frozenset())
    assert found == [ClosePull("pull:BETA-1", "s3", "BETA-1", "Alpha", tmp_path, "beta-1-gadgets")]


def unstamped() -> dict:
    return fleet.hands(fleet.sessions(Shell(row("ACME-2", "working", "busy") | {"startedAt": None})).sessions)


def test_an_unstamped_hand_is_stopped_for_a_cut_and_left_for_a_reshape(tmp_path: Path):
    store = building()
    store.set_issue_state("s1", "Done")
    cuts.reshape(store, "ACME", feature(store), ME, "n1")
    assert cuts.actions(team(store), ME, unstamped(), {}, frozenset()) == []
    store = building()
    store.set_issue_state("s1", "Done")
    cuts.cut(store, "ACME", feature(store), "deadline", ME, "n1")
    line = "ACME-2 was cut from Alpha"
    stop = Stop("hand-ACME-2", "id-ACME-2", line, say=line)
    assert cuts.actions(team(store), ME, unstamped(), {}, frozenset()) == [stop]


def test_a_retired_feature_is_canceled_in_linear():
    store = building()
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1")
    assert store.project(P1)["status"] == "canceled"


def test_a_retirement_never_cancels_a_project_the_person_completed():
    store = building()
    store.set_project_status(P1, "completed")
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1")
    assert store.project(P1)["status"] == "completed"


def _refusing(store: FakeStore) -> None:
    def refused(project: str, kind: str) -> None:
        raise Refusal("the workspace has no canceled project status")

    store.set_project_status = refused


def test_a_status_linear_refuses_is_noted_and_never_holds_the_retirement():
    store = building()
    _refusing(store)
    notes: list[str] = []
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1", notes)
    assert features.team_features(store, "ACME") == []
    assert notes == ["the project status of Alpha still reads started; set it to canceled in Linear"]


def test_linear_down_on_the_status_is_noted_too_since_a_retired_feature_is_never_read_again():
    store = building()

    def down(project: str, kind: str) -> None:
        raise LinearError("network", "Linear is unreachable")

    store.set_project_status = down
    notes: list[str] = []
    cuts.cut(store, "ACME", feature(store), "withdrawn", ME, "n1", notes)
    assert features.team_features(store, "ACME") == []
    assert len(notes) == 1
