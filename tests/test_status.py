from __future__ import annotations

import stat
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import board, brief, fleet, queue, stage, status
from deckhand.fleet import Session
from deckhand.queue import Item
from deckhand.step import Refusal
from deckhand.store.state import LocalState


def write(state: Path, found: dict) -> None:
    with LocalState(state / "deckhand.db") as rows:
        status.put(rows, found)


AT = "2026-11-20T10:00:00.000Z"
BUDGET = {"feature": "Alpha", "project": "p1", "days_used": 4, "budget_days": 7}
BUDGET |= {"half": True, "over": False, "recorded": True}
STAGE = {"name": "plan review", "round": 2, "since": "2026-11-20T09:00:00.000Z"}
ROW = {"ref": "ACME-1", "title": "Orders", "state": "In Progress", "owner": "Pat", "blocked_by": [], "stage": STAGE}
FEATURE = {"name": "Alpha", "owner": None, "phase": "building", "mine": True, "waiting_on": None, "budget": BUDGET}
FACTS = {
    "feature": "Alpha",
    "features": [FEATURE],
    "budget": BUDGET,
    "slots": {"used": 1, "cap": 2},
    "order": [ROW],
    "cycle": ["ACME-1", "ACME-2"],
}


def question(qid: str, at: str = "2026-11-20T09:30:00.000Z") -> Item:
    next = [f"decide context question {qid} --story ACME-1"]
    return Item("question", 2, "ACME-1", "Orders", at, 0, ["ACME-1 Orders"], next)


def put_off(at: str = "2026-11-20T09:00:00.000Z") -> Item:
    lines = ["ACME-1 Orders", "Not yet has no words for the hand; say what it should change"]
    return Item("sign-off", 0, "ACME-1", "Orders", at, 0, lines, ["/deckhand:signoff ACME-1"], "c2", put_off=True)


def session(name: str, state: str = "working", waiting_for: str | None = None) -> Session:
    return Session(f"id-{name}", name, f"sid-{name}", "/w", "2026-11-20T08:00:00.000Z", state, "busy", waiting_for)


def snapshot(waiting: list[Item], sessions: list[Session] = ()) -> dict:
    return status.snapshot(AT, "ACME", FACTS, waiting, list(sessions))


def test_snapshot_shape():
    hand = session(fleet.hand_name("ACME-1"), "blocked", fleet.PERMISSION)
    spike = session(fleet.spike_name("0123456789ab"))
    found = snapshot([question("q1")], [hand, spike])
    assert found == {
        "shape": 3,
        "written_at": AT,
        "team": "ACME",
        "feature": "Alpha",
        "features": [FEATURE],
        "team_stories": [],
        "budget": BUDGET,
        "slots": {"used": 1, "cap": 2},
        "items": [
            {
                "key": status.item_key(question("q1")),
                "kind": "question",
                "ref": "ACME-1",
                "title": "Orders",
                "since": "2026-11-20T09:30:00.000Z",
                "next": ["decide context question q1 --story ACME-1"],
                "head": None,
                "lines": ["ACME-1 Orders"],
                "put_off": False,
                "state": queue.ASKS,
                "talked": False,
            }
        ],
        "stories": [ROW],
        "cycle": ["ACME-1", "ACME-2"],
        "hands": [
            {
                "name": "hand-ACME-1",
                "ref": "ACME-1",
                "state": "blocked",
                "status": "busy",
                "waiting_for": fleet.PERMISSION,
                "started_at": "2026-11-20T08:00:00.000Z",
                "idle": False,
                "resuming": False,
                "alive": True,
                "resting": False,
            },
            {
                "name": "spike-0123456789ab",
                "ref": "0123456789ab",
                "state": "working",
                "status": "busy",
                "waiting_for": None,
                "started_at": "2026-11-20T08:00:00.000Z",
                "idle": False,
                "resuming": False,
                "alive": True,
                "resting": False,
            },
        ],
        "chores": 0,
        "recurring": {},
        "stale_since": None,
        "person_unknown": False,
        "me": None,
    }


def test_an_item_with_no_time_has_no_since():
    assert snapshot([question("q1", at="")])["items"][0]["since"] is None


def test_two_questions_on_one_story_have_two_keys():
    assert status.item_key(question("q1")) != status.item_key(question("q2"))


def test_the_snapshot_round_trips_through_sqlite(tmp_path: Path):
    state = tmp_path / "state"
    found = snapshot([question("q1")])
    write(state, found)
    assert status.read(state) == found
    with LocalState(state / "deckhand.db") as rows:
        assert rows.get(status.SNAPSHOT) == found
    assert not (state / "captain.json").exists()
    assert {p.name: stat.S_IMODE(p.stat().st_mode) for p in state.iterdir()} == {"deckhand.db": 0o600}


def test_a_story_stage_with_a_round_round_trips(tmp_path: Path):
    row = ROW | {"stage": stage.as_data(stage.Stage("branch review", 2, None))}
    found = status.snapshot(AT, "ACME", FACTS | {"order": [row]}, [], [])
    write(tmp_path, found)
    assert status.read(tmp_path)["stories"][0]["stage"] == {"name": "branch review", "round": 2, "since": None}


def test_a_snapshot_item_carries_its_lines():
    assert snapshot([question("q1")])["items"][0]["lines"] == ["ACME-1 Orders"]


def test_a_write_replaces_the_last_one(tmp_path: Path):
    write(tmp_path, snapshot([question("q1")]))
    write(tmp_path, snapshot([]))
    assert status.read(tmp_path)["items"] == []


def put(state: Path, body: object) -> None:
    with LocalState(state / "deckhand.db") as rows:
        rows.put(status.SNAPSHOT, body)


@pytest.mark.parametrize("content", [[], {"shape": 0}, {}])
def test_read_is_none_unless_a_current_shape(tmp_path: Path, content: object):
    put(tmp_path, content)
    assert status.read(tmp_path) is None


def test_a_shape_two_snapshot_reads_as_unknown(tmp_path: Path):
    found = snapshot([question("q1")])
    old = found | {"shape": 2, "items": [{k: v for k, v in i.items() if k != "state"} for i in found["items"]]}
    put(tmp_path, old)
    assert status.read(tmp_path) is None


def test_a_snapshot_item_carries_its_state(tmp_path: Path):
    planning = replace(question("q1"), state=queue.PLANNING)
    write(tmp_path, snapshot([planning]))
    assert status.read(tmp_path)["items"][0]["state"] == queue.PLANNING


@pytest.mark.parametrize("state", ["asks", 3, None])
def test_read_is_none_when_an_item_state_is_unknown(tmp_path: Path, state: object):
    found = snapshot([question("q1")])
    found["items"][0]["state"] = state
    put(tmp_path, found)
    assert status.read(tmp_path) is None


def test_read_is_none_without_a_snapshot(tmp_path: Path):
    assert status.read(tmp_path) is None


def test_read_is_none_when_lines_are_not_strings(tmp_path: Path):
    found = snapshot([question("q1")])
    found["items"][0]["lines"] = [1]
    write(tmp_path, found)
    assert status.read(tmp_path) is None


@pytest.mark.parametrize("content", [b"not a database, just some bytes" * 100, b"\x00"])
def test_read_is_none_when_the_database_is_unreadable(tmp_path: Path, content: bytes):
    (tmp_path / "deckhand.db").write_bytes(content)
    assert status.read(tmp_path) is None


def test_read_is_none_when_the_state_folder_is_a_file(tmp_path: Path):
    (tmp_path / "state").write_text("not a folder")
    assert status.read(tmp_path / "state") is None


def test_a_write_to_a_state_folder_that_is_a_file_refuses(tmp_path: Path):
    (tmp_path / "state").write_text("not a folder")
    with pytest.raises(Refusal):
        write(tmp_path / "state", snapshot([]))


def test_an_idle_hand_is_marked_in_the_snapshot():
    hand = session(fleet.hand_name("ACME-1"), "blocked")
    found = status.snapshot(AT, "ACME", FACTS, [], [hand], idle=frozenset({"hand-ACME-1"}))
    assert [entry["idle"] for entry in found["hands"]] == [True]


def test_the_board_counts_chores_in_other_features(tmp_path: Path):
    write(tmp_path, status.snapshot(AT, "ACME", FACTS | {"chores": 2}, [], []))
    found = status.read(tmp_path)
    assert found is not None and found["chores"] == 2
    shown = board.build(found, None, 1795000000.0, 0.0, brief.glyphs("utf-8"))
    assert shown.facts == ("Alpha", "day 4 of 7", "chores open in other features: 2")
    write(tmp_path, status.snapshot(AT, "ACME", FACTS, [], []))
    assert board.build(status.read(tmp_path), None, 1795000000.0, 0.0, brief.glyphs("utf-8")).facts == (
        "Alpha",
        "day 4 of 7",
    )


def test_stale_keeps_the_first_time_and_the_latest_code():
    first = status.stale({"stale_since": None}, "t1", "unreachable")
    later = status.stale(first, "t2", "unauthorized")
    assert later == {"stale_since": "t1", "stale_why": "unauthorized"}


def test_the_snapshot_keeps_me_and_reads_without_it(tmp_path: Path):
    write(tmp_path, status.snapshot(AT, "ACME", FACTS | {"me": "ann"}, [], []))
    found = status.read(tmp_path)
    assert found is not None and found["me"] == "ann"
    write(tmp_path, {k: v for k, v in status.snapshot(AT, "ACME", FACTS, [], []).items() if k != "me"})
    assert status.read(tmp_path) is not None
    write(tmp_path, status.snapshot(AT, "ACME", FACTS, [], []) | {"me": 3})
    assert status.read(tmp_path) is None


def test_a_snapshot_with_a_malformed_feature_is_not_read(tmp_path: Path):
    bad = snapshot([]) | {"features": [{"name": "Alpha", "phase": "building", "mine": "yes"}]}
    with LocalState(tmp_path / "deckhand.db") as rows:
        status.put(rows, bad)
        assert status.get(rows) is None
        status.put(rows, snapshot([]))
        assert status.get(rows) is not None


@pytest.mark.parametrize(
    "budget",
    [{"feature": "Alpha", "days_used": 4, "budget_days": 7, "planning_note": False}, BUDGET | {"over": "no"}],
)
def test_a_budget_of_another_shape_is_not_read(tmp_path: Path, budget: dict):
    write(tmp_path, snapshot([]) | {"budget": budget})
    assert status.read(tmp_path) is None
    write(tmp_path, snapshot([]) | {"features": [FEATURE | {"budget": budget}]})
    assert status.read(tmp_path) is None


def test_a_feature_row_carries_its_budget(tmp_path: Path):
    row = {key: value for key, value in FEATURE.items() if key != "budget"}
    write(tmp_path, snapshot([]) | {"features": [row]})
    assert status.read(tmp_path) is None
    write(tmp_path, snapshot([]) | {"features": [FEATURE | {"budget": None}]})
    assert status.read(tmp_path) is not None
