from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deckhand import answers, approval, crew, feature_items, features, fleet, queue, spikes, timebox
from deckhand.fleet import Fleet, Session
from deckhand.records import iso
from deckhand.step import Refusal
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.test_queue import answer, spiked
from tests.test_sections import saved, spike_fact
from tests.test_spikes import PROJECT, alpha

ASKED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
QUESTION = "Does the queue keep order?"


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def box(minutes: int = 120, boxes: int = 1, stopped: bool = False) -> dict:
    return {"minutes": minutes, "asked_at": stamp(ASKED), "boxes": boxes, "stopped": stopped}


def put(key: str, **changes: object) -> None:
    with LocalState(default_path()) as rows:
        rows.put(timebox.ROW.format(key=key), box() | changes)


def read() -> dict[str, dict]:
    with LocalState(default_path()) as rows:
        return timebox.read(rows)


def due(store, role: str, now: datetime) -> list[queue.Item]:
    feature = features.open_feature(store, "ACME")
    found = feature_items.items(store, "ACME", feature, Fleet([], ""), ({}, {}), frozenset(), frozenset(), role, now)
    return [i for i in found if i.kind == timebox.KIND]


def test_a_spike_past_its_box_is_an_item_for_the_owner_only(tmp_path: Path):
    state = tmp_path / "isolated-state"
    store, _, key = spiked(state)
    put(key)
    spikes.save_name(answers.state_dir(), key, "Queue order")
    end = ASKED + timedelta(minutes=120)
    assert due(store, crew.PLANS, end - timedelta(seconds=1)) == []
    [item] = due(store, crew.PLANS, end)
    assert (item.kind, item.rank, item.ref, item.at) == ("spike-box", 2, key, stamp(end))
    assert item.title == "the Queue order spike"
    assert item.lines == [f"the Queue order spike ran past its 120-minute box: {QUESTION}"]
    assert item.next == [f"decide context spike-box {key}"]
    assert due(store, crew.CREWS, end) == []
    put(key, boxes=2)
    assert due(store, crew.PLANS, end + timedelta(minutes=119)) == []
    assert len(due(store, crew.PLANS, end + timedelta(minutes=120))) == 1
    put(key, stopped=True)
    assert due(store, crew.PLANS, end + timedelta(days=1)) == []


def test_a_spike_answered_at_its_box_raises_no_item(tmp_path: Path):
    state = tmp_path / "isolated-state"
    store, project, key = spiked(state)
    put(key)
    end = ASKED + timedelta(minutes=120)
    assert len(due(store, crew.PLANS, end)) == 1
    answer(store, project, key)
    assert due(store, crew.PLANS, end) == []


def test_a_row_of_another_feature_raises_no_item(tmp_path: Path):
    store, _, _ = spiked(tmp_path / "isolated-state")
    put("0123456789ab")
    assert due(store, crew.PLANS, ASKED + timedelta(days=1)) == []


def test_a_waiting_box_item_suppresses_the_stalled_item_of_its_spike(tmp_path: Path):
    store, project, key = spiked(tmp_path / "isolated-state")
    gone = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "failed", None, None)
    feature = features.open_feature(store, "ACME")

    def kinds(now: datetime) -> list[str]:
        found = feature_items.items(
            store, "ACME", feature, Fleet([gone], ""), ({key: 1}, {}), frozenset(), frozenset(), crew.PLANS, now
        )
        return [i.kind for i in found if i.ref == key]

    put(key)
    assert kinds(ASKED) == ["stalled"]
    assert kinds(ASKED + timedelta(hours=3)) == ["spike-box"]
    put(key, stopped=True)
    assert kinds(ASKED + timedelta(hours=3)) == []


def test_the_box_check_and_row():
    assert [timebox.check(m) for m in (15, 120, 480)] == [15, 120, 480]
    for minutes in (14, 481, 0):
        with pytest.raises(Refusal, match="^--box takes 15 to 480 minutes$"):
            timebox.check(minutes)
    assert timebox.row(90, stamp(ASKED)) == box(90)


def test_a_box_answer_extends_or_stops_the_row():
    put("k1")
    with LocalState(default_path()) as rows:
        timebox.made(rows, "k1", timebox.ANOTHER)
        assert timebox.read(rows)["k1"] == box(boxes=2)
        timebox.made(rows, "k1", timebox.STOP)
        assert timebox.read(rows)["k1"] == box(boxes=2, stopped=True)
        assert timebox.stopped(timebox.read(rows)) == {"k1"}
        with pytest.raises(Refusal, match="^no time box is recorded for spike k2$"):
            timebox.made(rows, "k2", timebox.STOP)


def test_a_fact_resting_on_a_stopped_spike_is_a_gap():
    store, feature = alpha()
    key = spikes.key(PROJECT, QUESTION)
    saved(store, feature, "Facts", spike_fact(key))
    unanswered = f"fact 1 is unverified: spike {key} has no answer yet"
    assert unanswered in approval.plain_gaps(store, "ACME", feature)
    put(key, stopped=True)
    stopped = f"fact 1 rested on spike {key}, which stopped unanswered; verify it another way"
    found = approval.plain_gaps(store, "ACME", feature)
    assert stopped in found and unanswered not in found


def test_a_stop_is_made_once_for_a_live_session():
    live = Session("id-s", fleet.spike_name("k1"), "sid", "/w", iso(1795000000000), "working", "busy", None)
    dead = Session("id-s", fleet.spike_name("k1"), "sid", "/w", iso(1795000000000), "stopped", None, None)
    rows = {"k1": box(stopped=True), "k2": box()}
    line = "spike k1 was stopped at its box; a fact resting on it reads unverified"
    [stop] = timebox.stops(rows, {"k1": live})
    assert (stop.name, stop.short, stop.why, stop.say, stop.seqs) == ("spike-k1", "id-s", line, line, ())
    assert timebox.stops(rows, {"k1": dead}) == []
    assert timebox.stops({"k2": box()}, {"k1": live}) == []
    spikes.save_name(answers.state_dir(), "k1", "Queue order")
    [stop] = timebox.stops(rows, {"k1": live})
    assert stop.say == "the Queue order spike was stopped at its box; a fact resting on it reads unverified"


def test_box_and_stall_items_end_at_the_story_map_but_a_prompt_stays(tmp_path: Path):
    store, project, key = spiked(tmp_path / "isolated-state")
    gone = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "failed", None, None)
    asking = Session("id-s", fleet.spike_name(key), "sid", "/w", iso(1795000000000), "idle", "idle", "input needed")

    def kinds(session: Session, now: datetime) -> list[str]:
        feature = features.open_feature(store, "ACME")
        restarts = ({key: 1}, {})
        found = feature_items.items(
            store, "ACME", feature, Fleet([session], ""), restarts, frozenset(), frozenset(), crew.PLANS, now
        )
        return [i.kind for i in found if i.ref == key]

    put(key)
    late = ASKED + timedelta(hours=3)
    assert (kinds(gone, ASKED), kinds(asking, ASKED), kinds(gone, late)) == (["stalled"], ["prompt"], ["spike-box"])
    store.create_issue("s9", "ACME", "Orders", "Outcome.", project, [])
    assert (kinds(gone, ASKED), kinds(asking, ASKED), kinds(gone, late)) == ([], ["prompt"], [])


def test_the_end_of_a_box_counts_every_box():
    assert timebox.end(box()) == ASKED + timedelta(minutes=120)
    assert timebox.end(box(minutes=30, boxes=3)) == ASKED + timedelta(minutes=90)
    assert timebox.end(box() | {"asked_at": "2026-12-01T09:00:00"}) is None
    assert timebox.end(box() | {"asked_at": "not a time"}) is None
    assert timebox.end({"minutes": "120", "boxes": 1, "asked_at": stamp(ASKED)}) is None
