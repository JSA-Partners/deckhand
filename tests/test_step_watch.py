from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import fleet, queue, status, watch
from deckhand.queue import Item
from deckhand.step import Refusal, hand_may_apply
from deckhand.steps.watch import POLL, USAGE, Watch
from deckhand.store.state import LocalState
from tests.test_status import AT, ROW, put_off, question, session, snapshot, write


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    return tmp_path / "deckhand.db"


def passes(actions: dict[int, Callable[[], None]], last: int) -> Callable[[float], None]:
    count = 0

    def sleep(seconds: float) -> None:
        nonlocal count
        assert seconds == POLL
        count += 1
        if count in actions:
            actions[count]()
        if count >= last:
            raise StopIteration

    return sleep


def test_the_watch_command_prints_a_line_when_a_row_appears(db: Path, capsys, monkeypatch):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")

    def post() -> None:
        with LocalState(db) as rows:
            rows.post("k1", "hand-ACME-1", "answer", "Go ahead.")
            rows.post("k2", "hand-ACME-2", "answer", "not yours")

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: post}, 4)).apply(["hand"])
    assert capsys.readouterr().out == watch.MAIL + "\n"


def test_the_captain_watcher_starts_silent_with_an_item_already_on_top(db: Path, capsys):
    write(db.parent, snapshot([question("q1")]))
    with pytest.raises(StopIteration):
        Watch(sleep=passes({}, 3)).apply(["captain"])
    assert capsys.readouterr().out == ""


def test_the_captain_watcher_rings_for_a_new_top_item(db: Path, capsys):
    write(db.parent, snapshot([question("q1")]))

    def newer() -> None:
        write(db.parent, snapshot([question("q2")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: newer}, 4)).apply(["captain"])
    assert capsys.readouterr().out == watch.QUEUE + "\n"


@pytest.mark.parametrize(("ended", "rung"), [(True, watch.QUEUE + "\n"), (False, "")])
def test_an_item_withheld_by_the_hold_rings_once_the_captains_turn_ends(db: Path, capsys, monkeypatch, ended, rung):
    from deckhand.steps.hook import Hook

    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    write(db.parent, snapshot([question("q1")]))
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time()})

    def newer() -> None:
        write(db.parent, snapshot([question("q2")]))

    def stop() -> None:
        if ended:
            Hook().apply(["stop"])

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: newer, 4: stop}, 6)).apply(["captain"])
    assert capsys.readouterr().out == rung


def test_an_item_rings_through_a_hold_older_than_ten_minutes(db: Path, capsys):
    write(db.parent, snapshot([question("q1")]))
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time() - watch.HOLD_FOR - 1})

    def newer() -> None:
        write(db.parent, snapshot([question("q2")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: newer}, 4)).apply(["captain"])
    assert capsys.readouterr().out == watch.QUEUE + "\n"


def planning_item(line: str) -> Item:
    return Item("planning", 3, "Alpha", "Alpha", "2026-11-20T09:30:00.000Z", 0, [line], ["/deckhand:feature"])


def test_the_captain_watcher_rings_once_when_the_top_item_changes_its_state(db: Path, capsys):
    write(db.parent, snapshot([planning_item("ACME-1: its draft is being written")]))

    def taken() -> None:
        write(db.parent, snapshot([planning_item("ACME-1: its draft is not taken")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: taken, 4: taken}, 6)).apply(["captain"])
    assert capsys.readouterr().out == watch.QUEUE + "\n"


def own_planning(line: str) -> Item:
    return replace(planning_item(line), state=queue.PLANNING)


def test_a_planning_line_rings_as_the_captains_planning_work(db: Path, capsys):
    write(db.parent, snapshot([own_planning("the Facts section is not saved")]))

    def saved() -> None:
        write(db.parent, snapshot([own_planning("the Contract section is not saved")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: saved}, 4)).apply(["captain"])
    assert capsys.readouterr().out == watch.PLANNING + "\n"


def test_a_planning_hand_that_stops_rings_the_captain_with_its_line_unchanged(db: Path, capsys):
    draft = fleet.hand_name("ACME-1")
    item = own_planning("the Facts section is not saved")
    write(db.parent, snapshot([item], [session(draft)]))

    def stopped() -> None:
        write(db.parent, snapshot([item], [session(draft, "stopped")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: stopped, 4: stopped}, 6)).apply(["captain"])
    assert capsys.readouterr().out == watch.PLANNING + "\n"


def test_a_planning_hand_that_starts_rings_nothing(db: Path, capsys):
    item = own_planning("the Facts section is not saved")
    write(db.parent, snapshot([item]))

    def started() -> None:
        write(db.parent, snapshot([item], [session(fleet.hand_name("ACME-1"))]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: started}, 4)).apply(["captain"])
    assert capsys.readouterr().out == ""


def test_a_launch_past_its_grace_is_not_read_as_a_stop(db: Path, capsys):
    item, draft = own_planning("the Facts section is not saved"), fleet.hand_name("ACME-1")
    write(db.parent, snapshot([item], [session(draft)]))

    def unanswered() -> None:
        write(db.parent, snapshot([item], [replace(session(draft), status=None)]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: unanswered}, 4)).apply(["captain"])
    assert capsys.readouterr().out == ""


def test_the_captain_watcher_stays_silent_for_a_put_off_item(db: Path, capsys):
    write(db.parent, snapshot([question("q1")]))

    def held() -> None:
        write(db.parent, snapshot([put_off(), question("q1")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: held}, 4)).apply(["captain"])
    assert capsys.readouterr().out == ""


def test_the_captain_watcher_keeps_its_top_across_a_failed_snapshot_read(db: Path, capsys):
    write(db.parent, snapshot([question("q1")]))

    def broken() -> None:
        with LocalState(db) as rows:
            rows.put(status.SNAPSHOT, {"items": "unreadable"})

    def again() -> None:
        write(db.parent, snapshot([question("q1")]))

    def newer() -> None:
        write(db.parent, snapshot([question("q2")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: broken, 3: again, 5: newer}, 6)).apply(["captain"])
    assert capsys.readouterr().out == watch.QUEUE + "\n"


def test_the_captain_watcher_rings_the_same_item_when_linear_reads_clean_again(db: Path, capsys):
    write(db.parent, status.stale(snapshot([question("q1")]), "2026-11-24T09:00:00.000Z", "unreachable"))

    def recovered() -> None:
        write(db.parent, snapshot([question("q1")]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: recovered}, 4)).apply(["captain"])
    assert capsys.readouterr().out == watch.QUEUE + "\n"


def test_an_engine_that_restarts_rings_once_its_snapshot_is_back(db: Path, capsys):
    now = [1795000000.0]
    write(db.parent, snapshot([question("q1")]))
    with LocalState(db) as rows:
        rows.beat(1, now[0])

    def later(then: Callable[[], None] = lambda: None) -> Callable[[], None]:
        def step() -> None:
            now[0] += 20
            then()

        return step

    def restarted() -> None:
        with LocalState(db) as rows:
            rows.drop(status.SNAPSHOT)
            rows.beat(2, now[0])

    def written() -> None:
        write(db.parent, snapshot([question("q1")]))
        with LocalState(db) as rows:
            rows.beat(2, now[0])

    steps = {1: later(), 2: later(), 3: later(restarted), 4: later(), 5: later(written)}
    with pytest.raises(StopIteration):
        Watch(sleep=passes(steps, 6), clock=lambda: now[0]).apply(["captain"])
    assert capsys.readouterr().out.splitlines() == [watch.STOPPED, watch.RUNNING, watch.QUEUE]


def test_the_captain_watcher_beats_its_own_row(db: Path):
    now = [1795000000.0]

    def later() -> None:
        now[0] += watch.BEAT_EVERY

    with pytest.raises(StopIteration):
        Watch(sleep=passes({1: later}, 2), clock=lambda: now[0]).apply(["captain"])
    with LocalState(db) as rows:
        assert watch.heard(rows) == now[0]


def test_a_hand_may_run_only_the_hand_watcher(monkeypatch):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    assert hand_may_apply("watch", ["hand"])
    assert not hand_may_apply("watch", ["captain"])


def test_a_spike_watcher_rings_for_its_own_mail(db: Path, monkeypatch, capsys):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_HAND_KIND", "spike")
    monkeypatch.setenv("DECKHAND_SPIKE", "a1b2c3d4e5f6")

    def post() -> None:
        with LocalState(db) as rows:
            rows.post("k1", "hand-a1b2c3d4e5f6", "answer", "not the spike's")
            rows.post("k2", "spike-a1b2c3d4e5f6", "answer", "Go ahead.")

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: post}, 4)).apply(["hand"])
    assert capsys.readouterr().out == watch.MAIL + "\n"


def test_a_hand_watcher_with_no_ref_parks_without_printing(db: Path, monkeypatch, capsys):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    with LocalState(db) as rows:
        rows.post("k1", "hand-", "answer", "Go ahead.")
    with pytest.raises(StopIteration):
        Watch(sleep=passes({}, 5)).apply(["hand"])
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("args", [[], ["engine"], ["hand", "x"]])
def test_watch_apply_takes_captain_or_hand(args):
    with pytest.raises(Refusal, match="watch apply captain\\|hand"):
        Watch(sleep=passes({}, 1)).apply(args)


def test_a_held_captain_watcher_rings_for_a_spike_answer_and_not_a_question(db: Path, capsys):
    from deckhand.queue import SPIKE, Item

    answer = Item(SPIKE, 3, "0123456789ab", "Spike: does it merge?", "2026-11-20T09:40:00.000Z", 0, [], ["https://x"])
    write(db.parent, snapshot([question("q1")]))
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time()})

    def newer() -> None:
        write(db.parent, snapshot([question("q2")]))

    def answered() -> None:
        write(db.parent, snapshot([question("q2"), answer]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: newer, 4: answered}, 6)).apply(["captain"])
    assert capsys.readouterr().out == watch.SPIKE + "\n"


def test_a_held_captain_watcher_rings_for_a_spike_prompt_with_its_attach_line(db: Path, capsys):
    from deckhand.fleet import spike_name
    from deckhand.queue import Item
    from tests.test_status import session

    key = "0123456789ab"
    spike = session(spike_name(key), "blocked", "permission")
    prompt = Item("prompt", 4, key, spike.name, spike.started_at, 0, [], ["claude attach id-x"])
    story = Item("prompt", 4, "ACME-1", "hand-ACME-1", spike.started_at, 0, [], ["claude attach id-y"])
    write(db.parent, snapshot([question("q1")], [spike]))
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time()})

    def stuck() -> None:
        write(db.parent, snapshot([question("q1"), story, prompt], [spike]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: stuck}, 4)).apply(["captain"])
    assert capsys.readouterr().out == f"{watch.STUCK}: claude attach id-x\n"


def test_a_restarted_held_watcher_does_not_ring_for_a_spike_already_answered(db: Path, capsys):
    from deckhand.queue import SPIKE, Item

    answer = Item(SPIKE, 3, "0123456789ab", "Spike: does it merge?", "2026-11-20T09:40:00.000Z", 0, [], ["https://x"])
    write(db.parent, snapshot([question("q1"), answer]))
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time()})

    def again() -> None:
        write(db.parent, snapshot([question("q1"), answer]))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: again}, 4)).apply(["captain"])
    assert capsys.readouterr().out == ""


def drafting(draft: str | None, name: str = "planning") -> dict:
    found = snapshot([question("q1")])
    rows = [ROW | {"ref": "ACME-2", "stage": {"name": name, "round": None, "since": None}, "draft": draft}]
    return found | {"stories": rows}


def test_a_held_captain_watcher_rings_once_when_a_draft_is_saved(db: Path, capsys):
    write(db.parent, drafting(None, "drafting"))
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time()})

    def saved() -> None:
        write(db.parent, drafting("2026-11-20T09:50:00.000Z"))

    def taken() -> None:
        write(db.parent, drafting(None))

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: saved, 4: saved, 6: taken}, 8)).apply(["captain"])
    assert capsys.readouterr().out == watch.DRAFT + "\n"


def test_a_held_captain_watcher_rings_for_a_draft_hand_waiting_on_the_person(db: Path, capsys):
    from deckhand.queue import Item

    prompt = Item("prompt", 4, "ACME-2", "hand-ACME-2", AT, 0, [], ["claude attach id-y"])
    write(db.parent, drafting(None, "drafting"))
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time()})

    def stuck() -> None:
        write(db.parent, drafting(None, "drafting") | {"items": snapshot([question("q1"), prompt])["items"]})

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: stuck}, 4)).apply(["captain"])
    assert capsys.readouterr().out == f"{watch.DRAFT_STUCK}: claude attach id-y\n"


def test_a_draft_saved_in_the_store_rings_a_held_watcher_through_the_snapshot(db: Path, capsys):
    from deckhand import queue, status
    from deckhand.fleet import Fleet
    from deckhand.records import Record
    from tests.test_queue import alpha
    from tests.test_reading import read

    store = alpha(planning=True)

    def written() -> None:
        found = read(store)
        write(db.parent, status.snapshot(AT, "ACME", found.facts, found.waiting, Fleet([]).sessions))

    written()
    with LocalState(db) as rows:
        rows.put(watch.HOLD, {"at": time.time()})

    def saved() -> None:
        store.put_record("s1", Record(queue.DRAFT, "s1", "d1", "agent:draft", {}))
        written()

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: saved, 4: written}, 6)).apply(["captain"])
    assert capsys.readouterr().out == watch.DRAFT + "\n"


def test_watch_context_json_prints_the_same_facts(capsys):
    Watch().context([])
    text = capsys.readouterr().out
    Watch().context(["--json"])
    assert json.loads(capsys.readouterr().out) == {"usage": USAGE} and text == f"{USAGE}\n"


MONITOR = Path(__file__).parent.parent / "monitors" / "watch.sh"


def monitor(tmp_path: Path, role: str | None) -> tuple[subprocess.Popen, Path]:
    (tmp_path / "monitors").mkdir()
    (tmp_path / "bin").mkdir()
    shutil.copy(MONITOR, tmp_path / "monitors" / "watch.sh")
    marker = tmp_path / "ran"
    stub = tmp_path / "bin" / "deckhand"
    stub.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    stub.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "DECKHAND_ROLE"}
    if role:
        env["DECKHAND_ROLE"] = role
    return subprocess.Popen(["/bin/sh", str(tmp_path / "monitors" / "watch.sh")], env=env), marker


def test_the_watch_monitor_parks_in_a_plain_session(tmp_path: Path) -> None:
    process, marker = monitor(tmp_path, None)
    try:
        time.sleep(1)
        assert process.poll() is None and not marker.exists()
    finally:
        process.kill()
        process.wait()


def test_the_watch_monitor_runs_watch_for_a_hand(tmp_path: Path) -> None:
    process, marker = monitor(tmp_path, "hand")
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists() and process.poll() is None
    finally:
        process.kill()
        process.wait()


def planning(phase: str = "planning", half: bool = True, mine: bool = True) -> dict:
    budget = {"feature": "Alpha", "project": "p1", "days_used": 4, "budget_days": 7}
    budget |= {"half": half, "over": False, "recorded": True}
    row = {"name": "Alpha", "owner": None, "phase": phase, "mine": mine, "waiting_on": None, "budget": budget}
    return snapshot([question("q1")]) | {"features": [row]}


def test_the_half_week_note_rings_once_across_watcher_restarts(db: Path, capsys):
    write(db.parent, planning())
    for _ in range(2):
        with pytest.raises(StopIteration):
            Watch(sleep=passes({}, 3)).apply(["captain"])
    assert capsys.readouterr().out == watch.HALF.format(feature="Alpha") + "\n"


def test_no_note_once_the_feature_is_building(db: Path, capsys):
    write(db.parent, planning("building"))
    with pytest.raises(StopIteration):
        Watch(sleep=passes({}, 3)).apply(["captain"])
    assert capsys.readouterr().out == ""


def test_no_note_for_a_feature_the_person_does_not_crew(db: Path, capsys):
    write(db.parent, planning(mine=False))
    with pytest.raises(StopIteration):
        Watch(sleep=passes({}, 3)).apply(["captain"])
    assert capsys.readouterr().out == ""
