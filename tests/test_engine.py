from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from deckhand import (
    __version__,
    acts,
    answers,
    asks,
    budget,
    chores,
    clone_items,
    engine,
    features,
    fleet,
    idle,
    implplan,
    linker,
    policy,
    queue,
    signoff,
    spikes,
    stalls,
    starts,
    status,
    upgrade,
    versions,
    wakes,
    watch,
)
from deckhand.actions import (
    Action,
    Adopt,
    Attach,
    CheckFloor,
    ClosePull,
    Flush,
    Launch,
    Leave,
    Post,
    ProjectStatus,
    PutDocument,
    Remove,
    Resume,
    RetireMerge,
    SettleMerge,
    Stop,
)
from deckhand.engine import Engine
from deckhand.features import FEATURE_LABEL
from deckhand.linear.client import LinearError, Unauthorized
from deckhand.lines import Floor
from deckhand.linker import Linked
from deckhand.ops import create_id
from deckhand.reading import Reading
from deckhand.reconcile import Facts
from deckhand.records import Record, iso
from deckhand.retry import RETRY_AFTER
from deckhand.step import Refusal
from deckhand.steps.after import After
from deckhand.steps.decide import Decide
from deckhand.store.cached import CachedStore
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.open import Stores
from deckhand.store.state import LocalState
from deckhand.worker import Worker
from tests.origin import commit, publish
from tests.shell import Shell, row
from tests.test_chores import opened_next, released
from tests.test_clock import started as clocked
from tests.test_feature_approval import P1, TEAM, approved, decided, ready_with_an_algorithm_story
from tests.test_implplan import manifest
from tests.test_mirror import COMMIT, mapped_stub, named
from tests.test_mirror import signed as mirror_signed
from tests.test_queue import asked, started
from tests.test_step_after import CHORES
from tests.test_step_decide import record_answer
from tests.test_step_hand import ME, building, clone, configure, state
from tests.test_step_stories import setup as empty_feature
from tests.test_upgrade import five_x_clone, installed
from tests.test_upgrade import named as upgrade_named

__all__ = ["clone", "state"]

T = 1795000000.0
NAME = "hand-ACME-1"


class Clock:
    def __init__(self) -> None:
        self.t = T

    def __call__(self) -> float:
        return self.t


class FakePoller:
    def __init__(self, value: Any = None) -> None:
        self.value, self.at, self.pokes, self.stopped, self.interrupt = value, None, 0, False, False

    def latest(self) -> Any:
        return self.value

    def began(self) -> float | None:
        return self.at

    def poke(self) -> None:
        self.pokes += 1

    def halt(self) -> None:
        self.stopped = True

    def join(self, until: float) -> None:
        if self.interrupt:
            raise KeyboardInterrupt


class FakeWorker:
    def __init__(self) -> None:
        self.submitted: list[Action] = []
        self.running: set[str] = set()
        self.done: list[tuple[Action, str | None]] = []
        self.stopped = False

    def submit(self, action: Action) -> None:
        self.submitted.append(action)
        self.running.add(action.name)

    def busy(self) -> frozenset[str]:
        return frozenset(self.running)

    def results(self) -> list[tuple[Action, str | None]]:
        found, self.done = self.done, []
        return found

    def finish(self, action: Action, line: str | None = None) -> None:
        self.running.discard(action.name)
        self.done.append((action, line))

    def stop(self) -> None:
        self.stopped = True

    def working(self) -> bool:
        return False


LOCAL = (
    "records",
    "put_record",
    "recorded",
    "waiting",
    "archived_issues",
    "project_records",
    "project_queued",
    "queued_records",
    "attachments_of",
)


class Down:
    def __init__(self, inner: FakeStore) -> None:
        self.inner, self.down, self.calls = inner, False, 0
        self.error: Exception = LinearError("network", "Linear is unreachable")

    def __getattr__(self, name: str) -> Callable[..., Any]:
        method = getattr(self.inner, name)

        def called(*args: Any, **kwargs: Any) -> Any:
            if name not in LOCAL:
                self.calls += 1
                if self.down:
                    raise self.error
            return method(*args, **kwargs)

        return called


class Rig:
    def __init__(self, store: FakeStore, *rows: dict) -> None:
        self.store, self.down = store, Down(store)
        self.clock = Clock()
        self.fleets = FakePoller(fleet.sessions(Shell(*rows)))
        self.linear = FakePoller()
        self.worker = FakeWorker()
        self.state = LocalState(default_path(), now=lambda: iso(int(self.clock() * 1000)))
        self.engine = Engine("ACME", self.state, self.fleets, self.linear, self.worker, self.clock, 42)

    def link(self) -> Linked:
        stores = Stores(app=CachedStore(self.down), person=self.store)
        found = linker.link("ACME", self.fleets.latest, self.clock, lambda: stores)
        self.linear.value, self.linear.at = found, self.clock()
        return found

    def sessions(self, *rows: dict) -> None:
        self.fleets.value = fleet.sessions(Shell(*rows))
        self.landed()

    def landed(self) -> None:
        self.fleets.at = self.clock()

    def step(self, seconds: float = 1.0) -> None:
        self.clock.t += seconds
        self.engine.tick()

    def wait(self, seconds: float) -> None:
        for _ in range(int(seconds // 5)):
            self.landed()
            self.step(5)

    def ready(self) -> None:
        self.link()
        self.clock.t += 0.5
        self.landed()
        self.engine.tick()

    def shown(self) -> dict:
        found = status.read(answers.state_dir())
        assert found is not None
        return found

    def kinds(self) -> list[str]:
        return [item["kind"] for item in self.shown()["items"]]


@pytest.fixture
def rig(clone: Path) -> Rig:
    configure(clone, 1)
    return Rig(building())


# A held hand has taken a turn, so a restart continues its conversation.
def held_hand(rig: Rig, restarts: int = 0) -> None:
    rig.state.want(NAME, "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
    rig.state.adopt(NAME, "id-ACME-1", "sid-ACME-1")
    rig.state.turn_started(NAME)
    for _ in range(restarts):
        rig.state.restarted(NAME)


def test_the_first_tick_writes_a_heartbeat_and_then_every_five_seconds(rig: Rig):
    rig.engine.tick()
    assert rig.state.heartbeat() == (42, T)
    rig.step(1)
    assert rig.state.heartbeat() == (42, T)
    rig.step(4)
    assert rig.state.heartbeat() == (42, T + 5)


def test_a_link_writes_the_snapshot_and_an_unchanged_one_is_not_rewritten(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    writes = []
    real = status.put
    monkeypatch.setattr(status, "put", lambda rows, shown: writes.append(shown) or real(rows, shown))
    rig.ready()
    assert rig.shown()["feature"] == "Alpha" and rig.shown()["written_at"] == iso(int(T * 1000))
    rig.step()
    rig.step()
    written = len(writes)
    rig.step()
    rig.step()
    assert len(writes) == written


def test_a_new_record_recomputes_the_queue_without_a_linear_read(rig: Rig):
    rig.store.assign("s1", "viewer-1")
    rig.ready()
    rig.step()
    rig.step()
    assert "question" not in rig.kinds()
    calls = rig.down.calls
    asked(rig.store, "s1")
    rig.step()
    assert "question" in rig.kinds()
    assert rig.down.calls == calls


def test_reconcile_actions_reach_the_worker_once_while_busy(rig: Rig):
    rig.ready()
    assert [(type(a), a.name) for a in rig.worker.submitted] == [(Launch, NAME)]
    rig.step()
    rig.step()
    assert len(rig.worker.submitted) == 1


def test_a_failed_action_is_counted_and_its_line_is_the_note(rig: Rig):
    rig.ready()
    [launch] = rig.worker.submitted
    rig.worker.finish(launch, "ACME-1: cannot fetch origin")
    rig.step()
    rig.landed()
    rig.step()
    assert rig.engine.note() == "ACME-1: cannot fetch origin"
    assert len(rig.worker.submitted) == 1
    rig.wait(RETRY_AFTER)
    assert len(rig.worker.submitted) == 2


def test_a_turn_end_pokes_the_linear_poller(rig: Rig):
    held_hand(rig)
    rig.ready()
    pokes = rig.linear.pokes
    rig.clock.t += 2
    rig.state.turn_ended(NAME)
    rig.step()
    assert rig.linear.pokes == pokes + 1
    assert rig.engine.note() == engine.READING
    rig.step()
    assert rig.linear.pokes == pokes + 1
    rig.link()
    rig.step()
    assert rig.engine.note() != engine.READING


def test_turn_ends_poke_the_linear_poller_at_most_once_in_thirty_seconds(rig: Rig):
    held_hand(rig)
    rig.ready()
    pokes = rig.linear.pokes
    rig.state.turn_ended(NAME)
    rig.step()
    rig.link()
    rig.step(10)
    rig.state.turn_ended(NAME)
    rig.step()
    assert rig.linear.pokes == pokes + 1
    rig.step(budget.POKE_GAP)
    assert rig.linear.pokes == pokes + 2


def kept_budget(rig: Rig, role: str = "app", **found: float) -> None:
    budget.keep(rig.state, role, {"budget": {"at": rig.clock(), **found}, "costs": {}})


def test_a_low_budget_drops_turn_end_pokes_and_says_so(rig: Rig):
    held_hand(rig)
    rig.ready()
    kept_budget(rig, limit=100, remaining=10, reset=rig.clock() + 3600)
    pokes = rig.linear.pokes
    rig.state.turn_ended(NAME)
    rig.step()
    assert rig.linear.pokes == pokes
    assert rig.engine.note() == "Linear budget low"


def test_a_failed_action_still_wins_over_the_budget_line(rig: Rig):
    rig.ready()
    [launch] = rig.worker.submitted
    kept_budget(rig, until=rig.clock() + 600)
    rig.worker.finish(launch, "ACME-1: cannot fetch origin")
    rig.step()
    assert rig.engine.note() == "ACME-1: cannot fetch origin"


def test_a_limited_budget_names_its_end_even_after_a_refresh(rig: Rig):
    rig.ready()
    kept_budget(rig, until=rig.clock() + 600)
    rig.step()
    rig.engine.refresh()
    assert rig.engine.note() == f"Linear paused until {budget.clock(rig.clock() + 600)}"


def test_a_limited_person_key_pauses_the_engine_and_the_snapshot(rig: Rig):
    rig.ready()
    until = rig.clock() + 600
    kept_budget(rig, "person", until=until)
    rig.step()
    assert rig.engine.note() == f"Linear paused until {budget.clock(until)}"
    assert rig.shown()["limited_until"] == iso(int(until * 1000))


def test_a_gap_over_thirty_seconds_pokes_both_and_reconciles_nothing_that_tick(rig: Rig):
    rig.link()
    rig.engine.tick()
    rig.step(31)
    assert (rig.fleets.pokes, rig.linear.pokes) == (1, 1)
    assert rig.worker.submitted == []
    assert rig.state.heartbeat() == (42, T + 31)


def test_no_reconcile_until_a_fleet_read_and_a_link_land_after_a_wake(rig: Rig):
    rig.link()
    rig.landed()
    rig.engine.tick()
    rig.step(31)
    rig.step()
    assert rig.worker.submitted == []
    rig.landed()
    rig.step()
    assert rig.worker.submitted == []
    rig.link()
    rig.step()
    assert [a.name for a in rig.worker.submitted] == [NAME]


def test_a_clock_stepped_back_is_a_wake_and_the_engine_acts_again_after_fresh_reads(rig: Rig):
    rig.ready()
    [launch] = rig.worker.submitted
    rig.worker.finish(launch)
    rig.step()
    rig.step(-3600)
    assert rig.state.heartbeat() == (42, rig.clock())
    rig.step()
    assert rig.worker.submitted == [launch]
    rig.link()
    rig.landed()
    rig.step()
    assert rig.worker.submitted == [launch, launch]


def test_a_wake_while_linear_is_limited_still_delivers_mail(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "stopped"), row("ACME-2", "working", "busy"))
    held_hand(rig)
    started(rig.store, "s1")
    rig.ready()
    rig.step(31)
    kept_budget(rig, until=rig.clock() + 3600)
    rig.state.post("wake:s1:n1", NAME, asks.ANSWER, "Redis")
    rig.step()
    rig.sessions(row("ACME-1", "stopped"))
    rig.step()
    assert rig.worker.submitted == []
    rig.linear.at = rig.clock()
    rig.step()
    [resume] = rig.worker.submitted
    assert isinstance(resume, Resume) and resume.name == NAME and "Redis" in resume.text


def test_linear_down_marks_the_snapshot_stale_and_still_delivers_mail(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "stopped"))
    held_hand(rig)
    rig.state.post("wake:s1:n1", NAME, asks.ANSWER, "Redis")
    started(rig.store, "s1")
    rig.sessions(row("ACME-1", "stopped"), row("ACME-2", "working", "busy"))
    rig.ready()
    assert rig.worker.submitted == []
    rig.sessions(row("ACME-1", "stopped"))
    rig.down.down = True
    rig.link()
    rig.step()
    assert rig.shown()["stale_since"] == iso(int((T + 1.5) * 1000))
    [resume] = rig.worker.submitted
    assert isinstance(resume, Resume) and resume.name == NAME and "Redis" in resume.text


def test_a_record_written_while_linear_is_down_still_reaches_the_queue(rig: Rig):
    rig.store.assign("s1", "viewer-1")
    rig.ready()
    rig.down.down = True
    rig.clock.t += 0.5
    rig.link()
    asked(rig.store, "s1")
    rig.step()
    assert "question" in rig.kinds()
    assert rig.shown()["stale_since"] is not None


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (Unauthorized("Linear refused the key"), "unauthorized"),
        (LinearError("network", "Linear is unreachable"), "offline"),
        (LinearError("http", "Linear answered HTTP 502"), "unreachable"),
    ],
)
def test_a_failed_link_stores_why_the_snapshot_is_stale(rig: Rig, error: Exception, why: str):
    rig.store.assign("s1", "viewer-1")
    rig.ready()
    rig.down.down, rig.down.error = True, error
    rig.clock.t += 0.5
    rig.link()
    rig.step()
    assert rig.shown()["stale_why"] == why
    asked(rig.store, "s1")
    rig.step()
    assert "question" in rig.kinds() and rig.shown()["stale_why"] == why


def test_no_reconcile_before_the_first_good_link(rig: Rig):
    rig.down.down = True
    rig.link()
    rig.clock.t += 0.5
    rig.landed()
    rig.engine.tick()
    rig.step()
    assert rig.worker.submitted == []


def test_a_missing_personal_key_is_a_note_not_a_failed_link(rig: Rig):
    found = linker.link("ACME", rig.fleets.latest, rig.clock, lambda: Stores(app=CachedStore(rig.down)))
    assert found.error == "" and found.reading is not None and found.reading.me is None
    assert [note.split(":")[0] for note in found.reading.notes] == ["missing credentials file"]


def test_a_broken_repository_policy_is_one_item_per_clone_and_a_note_in_words(rig: Rig, clone: Path):
    rig.store.assign("s1", "viewer-1")
    rig.store.assign("s2", "viewer-1")
    asked(rig.store, "s1")
    publish(clone, {policy.FILE: 'repository_label = ""\n'})
    rig.ready()
    assert rig.worker.submitted == []
    note = "repository_label must be a non-empty string in .claude/deckhand.toml of clone widgets"
    assert rig.engine.note() == f"{note}; its stories do not start"
    [item] = [i for i in rig.shown()["items"] if i["kind"] == clone_items.POLICY]
    assert rig.kinds() == ["question", clone_items.POLICY]
    assert (item["ref"], item["lines"], item["next"]) == ("widgets", [note, clone_items.POLICY_LINE], [])
    commit(clone, {policy.FILE: 'repository_label = "widgets"\n'})
    rig.link()
    rig.step()
    assert rig.engine.note() == ""
    assert clone_items.POLICY not in rig.kinds()


def test_a_missing_repository_policy_says_so_without_a_path(rig: Rig, clone: Path):
    publish(clone, {policy.FILE: None})
    rig.ready()
    missing = ".claude/deckhand.toml is not on origin's default branch of clone widgets; merge the setup pull request"
    assert rig.engine.note() == f"{missing}; its stories do not start"
    assert rig.kinds() == [clone_items.POLICY]


def test_a_live_captain_whose_watcher_is_silent_is_the_note(rig: Rig):
    captain = row("x", "idle", "busy", at=int((T - 600) * 1000)) | {"name": "captain"}
    rig.sessions(captain)
    rig.ready()
    rig.wait(35)
    assert rig.engine.note() == watch.DEAF
    rig.state.put(watch.WATCHER, {"at": rig.clock()})
    assert rig.engine.note() == ""


def test_a_build_order_cycle_is_the_note(rig: Rig):
    rig.store.relate("s1", "s2")
    rig.store.relate("s2", "s1")
    rig.ready()
    assert rig.engine.note() == "build order cycle: ACME-1, ACME-2; break it in Linear"


def test_the_restart_counts_reach_the_read(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    held_hand(rig, restarts=1)
    seen = []
    real = engine.reading.read
    monkeypatch.setattr(engine.reading, "read", lambda *a, **k: seen.append(k.get("restarts")) or real(*a, **k))
    rig.ready()
    assert seen[-1] == {"ACME-1": 1}


def test_close_drops_the_heartbeat(rig: Rig):
    rig.engine.tick()
    rig.engine.close()
    with LocalState(default_path()) as rows:
        assert rows.heartbeat() is None
    assert rig.fleets.stopped and rig.linear.stopped


def test_a_ctrl_c_while_close_waits_on_a_read_still_stops_the_worker_and_the_state(rig: Rig):
    rig.fleets.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        rig.engine.close()
    assert rig.fleets.stopped and rig.linear.stopped and rig.worker.stopped
    with pytest.raises(Refusal, match="cannot be used"):
        rig.state.heartbeat()


def test_a_failed_fleet_read_submits_nothing(rig: Rig):
    rig.fleets.value = fleet.Fleet([], "the fleet read failed: claude vanished")
    rig.ready()
    rig.step()
    assert rig.worker.submitted == []


def test_a_fresh_launch_shows_no_stalled_item_before_the_next_fleet_read(rig: Rig, clone: Path):
    rig.store.assign("s1", "viewer-1")
    held_hand(rig, restarts=1)
    started(rig.store, "s1")
    rig.ready()
    rig.step()
    assert stalls.STALLED in rig.kinds() and NAME not in {a.name for a in rig.worker.submitted}
    rig.worker.finish(Launch(NAME, "ACME-1", queue.STORY_HAND, clone, None, "viewer-1"))
    rig.step()
    assert stalls.STALLED not in rig.kinds()
    rig.step()
    assert stalls.STALLED not in rig.kinds()
    rig.sessions(row("ACME-1", "working", "busy"))
    rig.step()
    assert stalls.STALLED not in rig.kinds()
    rig.sessions()
    rig.step()
    assert stalls.STALLED in rig.kinds()


def test_a_hand_stopped_as_unheard_shows_no_stalled_item_while_its_mail_waits(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "stopped"))
    rig.store.assign("s1", "viewer-1")
    held_hand(rig, restarts=1)
    started(rig.store, "s1")
    rig.state.post("wake:s1:n1", NAME, asks.ANSWER, "Redis")
    [message] = rig.state.pending()
    rig.state.put(acts.UNHEARD, {"seqs": [message.seq]})
    rig.ready()
    assert stalls.STALLED not in rig.kinds()
    assert [(type(a), a.seqs) for a in rig.worker.submitted] == [(Resume, (message.seq,))]


def two_sessions(copy_state: str = "working") -> tuple[dict, dict]:
    copy = row("ACME-1", copy_state, "busy" if copy_state == "working" else None, at=1795000001000)
    return row("ACME-1", "working", "busy"), copy | {"id": "copy", "sessionId": "sid-copy"}


def test_a_completed_remove_is_not_repeated_on_a_stale_fleet_read_and_its_line_clears(clone: Path):
    configure(clone, 1)
    original, copy = two_sessions()
    rig = Rig(building(), original, copy)
    held_hand(rig)
    rig.ready()
    removal = Remove(NAME, "copy")
    assert rig.worker.submitted == [removal]
    rig.worker.finish(removal, "ACME-1: claude stop failed: error: no running session copy")
    rig.step()
    rig.step()
    assert rig.worker.submitted == [removal]
    assert rig.engine.note() == "ACME-1: claude stop failed: error: no running session copy"
    rig.clock.t += 0.5
    rig.sessions(original)
    rig.step()
    assert rig.worker.submitted == [removal] and rig.engine.note() == ""


def test_a_completed_stop_is_not_repeated_on_a_stale_fleet_read(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "idle", "idle"))
    held_hand(rig)
    started(rig.store, "s1")
    rig.store.set_issue_state("s1", "Done")
    rig.ready()
    [stop] = [a for a in rig.worker.submitted if a.name == NAME]
    assert isinstance(stop, Stop) and stop.why == "finished"
    rig.worker.finish(stop)
    rig.step()
    rig.step()
    assert [a.name for a in rig.worker.submitted].count(NAME) == 1


def test_after_a_failed_rm_a_fresh_engine_removes_the_stopped_copy_and_starts_no_second_hand(clone: Path):
    configure(clone, 1)
    original, copy = two_sessions("stopped")
    rig = Rig(building(), original, copy)
    held_hand(rig)
    rig.ready()
    assert rig.worker.submitted == [Remove(NAME, "copy", stop=False)]


def test_an_outage_with_a_done_sibling_still_delivers_mail_as_a_resume(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "stopped"))
    held_hand(rig)
    rig.state.post("wake:s1:n1", NAME, asks.ANSWER, "Redis")
    started(rig.store, "s1")
    rig.store.set_issue_state("s2", "Done")
    rig.link()
    rig.down.down = True
    calls = rig.down.calls
    rig.clock.t += 0.5
    rig.landed()
    rig.engine.tick()
    rig.step()
    assert [type(a) for a in rig.worker.submitted if a.name == NAME] == [Resume]
    assert rig.down.calls == calls


def test_stop_all_stops_every_alive_hand_and_spike(rig: Rig):
    spike = row("ACME-2", "working", "busy") | {"id": "id-spike", "name": "spike-k1"}
    captain = row("ACME-3", "working", "busy") | {"id": "id-captain", "name": "captain"}
    shell = Shell(row("ACME-1", "idle", "idle"), row("ACME-4", "stopped"), spike, captain)
    order = []
    rig.worker.stop = lambda: order.append("worker")
    rig.engine.stop_all(lambda argv, cwd=None, stdin=None: order.append(argv[1]) or shell(argv, cwd, stdin))
    stops = [argv for argv, _ in shell.calls if argv[1] == "stop"]
    assert stops == [["claude", "stop", "id-ACME-1"], ["claude", "stop", "id-spike"]]
    assert order[0] == "worker"


def test_stop_all_stops_a_resumed_hand_under_a_title_of_its_own(rig: Rig):
    held_hand(rig)
    rig.state.launched(NAME, "07fc8010")
    titled = row("ACME-1", "working", "busy") | {"id": "07fc8010", "name": "acme-1 plan", "sessionId": "07fc-uuid"}
    shell = Shell(titled)
    assert rig.engine.stop_all(shell) == []
    assert [argv for argv, _ in shell.calls if argv[1] == "stop"] == [["claude", "stop", "07fc8010"]]


def test_a_launch_in_flight_past_five_seconds_during_stop_all_ends_stopped(rig: Rig):
    began, shell = threading.Event(), Shell(row("ACME-1", "idle", "idle"))

    class Slow:
        def run(self, action: Action) -> str | None:
            began.set()
            time.sleep(5.2)
            shell.rows.append(row("ACME-2", "working", "busy"))
            return None

    @contextmanager
    def opened() -> Iterator[Slow]:
        yield Slow()

    worker = Worker(opened)
    worker.start()
    worker.submit(Launch("hand-ACME-2", "ACME-2", "story", Path("/w"), None, "me"))
    assert began.wait(5)
    said = Engine("ACME", rig.state, rig.fleets, rig.linear, worker, rig.clock, 42, shell).stop_all()
    stops = [argv for argv, _ in shell.calls if argv[1] == "stop"]
    assert stops == [["claude", "stop", "id-ACME-1"], ["claude", "stop", "id-ACME-2"]] and said == []


def test_ctrl_c_during_stop_all_says_which_hands_stopped_and_which_did_not(rig: Rig):
    shell = Shell(row("ACME-1", "idle", "idle"), row("ACME-2", "idle", "idle"), row("ACME-3", "idle", "idle"))

    def runner(argv, cwd=None, stdin=None):
        if argv[:3] == ["claude", "stop", "id-ACME-2"]:
            raise KeyboardInterrupt
        return shell(argv, cwd, stdin)

    assert rig.engine.stop_all(runner) == ["stopped: ACME-1", "not stopped: ACME-2, ACME-3"]


def test_ctrl_c_while_stop_all_waits_for_the_worker_stops_no_hand(rig: Rig):
    def interrupted() -> None:
        raise KeyboardInterrupt

    rig.worker.stop = interrupted
    shell = Shell(row("ACME-1", "idle", "idle"))
    assert rig.engine.stop_all(shell) == ["stopped: none", "not stopped: every hand still running"]
    assert shell.calls == []


def test_finishing_is_true_only_while_an_action_runs():
    began, release = threading.Event(), threading.Event()

    class Held:
        def run(self, action: Action) -> str | None:
            began.set()
            release.wait(5)
            return None

    @contextmanager
    def opened() -> Iterator[Held]:
        yield Held()

    worker = Worker(opened)
    assert worker.working() is False
    worker.start()
    worker.submit(Launch("hand-ACME-2", "ACME-2", "story", Path("/w"), None, "me"))
    assert began.wait(5) and worker.working() is True
    release.set()
    worker.stop()
    assert worker.working() is False


def test_stop_all_runs_through_the_engines_runner_by_default(rig: Rig):
    shell = Shell(row("ACME-1", "idle", "idle"))
    Engine("ACME", rig.state, rig.fleets, rig.linear, rig.worker, rig.clock, 42, shell).stop_all()
    assert [argv[:2] for argv, _ in shell.calls] == [["claude", "agents"], ["claude", "stop"]]


def test_stop_all_says_when_the_fleet_read_failed(rig: Rig):
    said = rig.engine.stop_all(Shell(row("ACME-1", "working", "busy"), fleet_fails=True))
    assert rig.engine.note().startswith("cannot stop the hands: the fleet read failed")
    assert len(said) == 1 and said[0].startswith("cannot stop the hands: the fleet read failed")


def test_stop_all_returns_every_hand_it_could_not_stop(rig: Rig):
    shell = Shell(row("ACME-1", "idle", "idle"), row("ACME-2", "idle", "idle"), fail=(("claude", "stop"),))
    said = rig.engine.stop_all(shell)
    assert [line.split(":")[0] for line in said] == ["ACME-1", "ACME-2"]


def test_a_second_lock_on_one_folder_is_refused_and_a_released_one_is_free(tmp_path: Path):
    first = engine.lock(tmp_path / "state")
    assert first is not None
    assert engine.lock(tmp_path / "state") is None
    first.close()
    again = engine.lock(tmp_path / "state")
    assert again is not None
    again.close()


def test_a_record_reaches_reconcile_when_the_read_fails(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    rig.ready()
    seen = []
    real = engine.reconcile
    monkeypatch.setattr(engine, "reconcile", lambda facts, store: seen.append(facts.reading) or real(facts, store))

    def down(*args: Any, **kwargs: Any) -> Any:
        raise LinearError("network", "Linear is unreachable")

    monkeypatch.setattr(engine.reading, "read", down)
    asked(rig.store, "s1")
    rig.step()
    feature = seen[-1].feature
    assert asks.QUESTION in [r.kind for r in feature.records["s1"]]
    assert rig.engine.note() == "cannot read: network: Linear is unreachable"


def test_a_chore_record_reaches_reconcile_when_the_read_fails(clone: Path, monkeypatch: pytest.MonkeyPatch):
    configure(clone, 1)
    store = released(["rotate the webhook secret"])
    opened_next(store)
    rig = Rig(store)
    rig.ready()
    seen = []
    real = engine.reconcile
    monkeypatch.setattr(engine, "reconcile", lambda facts, store: seen.append(facts.reading) or real(facts, store))

    def down(*args: Any, **kwargs: Any) -> Any:
        raise LinearError("network", "Linear is unreachable")

    monkeypatch.setattr(engine.reading, "read", down)
    After(store).apply(["ACME-1", "done", "1", "--note", "x", *TEAM])
    rig.step()
    [alpha] = seen[-1].chores
    assert chores.AFTER_DONE in [r.kind for r in alpha.records["s1"]]


def test_a_later_post_keeps_a_failed_launch_backing_off(clone: Path):
    configure(clone, 2)
    rig = Rig(building())
    rig.ready()
    [launch] = [a for a in rig.worker.submitted if a.name == NAME]
    rig.worker.finish(launch, "ACME-1: cannot fetch origin")
    rig.worker.finish(Post(NAME, "sync:s2:hand-ACME-1", "sync", "body", "s1", None))
    rig.wait(RETRY_AFTER - 10)
    assert [a.name for a in rig.worker.submitted].count(NAME) == 1
    assert rig.engine.note() == "ACME-1: cannot fetch origin"


def test_a_state_read_that_fails_is_the_note_and_the_tick_survives(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    rig.ready()

    def broken() -> None:
        raise Refusal("deckhand.db is locked")

    monkeypatch.setattr(rig.state, "hands", broken)
    rig.step()
    assert rig.engine.note() == "cannot read the state: deckhand.db is locked"
    monkeypatch.undo()
    rig.step()
    assert rig.engine.note() == ""


def test_a_heartbeat_that_fails_is_the_note_until_one_lands(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    def broken(pid: int, at: float) -> None:
        raise Refusal("deckhand.db is locked")

    monkeypatch.setattr(rig.state, "beat", broken)
    rig.engine.tick()
    assert rig.engine.note() == "cannot write the heartbeat: deckhand.db is locked"
    monkeypatch.undo()
    rig.step(5)
    assert rig.engine.note() == ""


def test_a_link_before_the_first_fleet_read_is_good(rig: Rig):
    rig.fleets.value = None
    found = rig.link()
    assert found.error == "" and found.reading is not None


def test_the_snapshot_goes_through_the_engine_state(rig: Rig, tmp_path: Path):
    rig.state.close()
    rig.state = LocalState(tmp_path / "elsewhere.db")
    rig.engine = Engine("ACME", rig.state, rig.fleets, rig.linear, rig.worker, rig.clock, 42)
    rig.ready()
    found = status.get(rig.state)
    assert found is not None and found["feature"] == "Alpha"
    assert status.read(answers.state_dir()) is None


def test_a_failed_launch_whose_hand_turns_up_running_clears_its_line(rig: Rig):
    rig.ready()
    [launch] = rig.worker.submitted
    rig.worker.finish(launch, "ACME-1: cannot fetch origin")
    rig.step()
    held_hand(rig)
    rig.clock.t += 0.5
    rig.sessions(row("ACME-1", "working", "busy"))
    rig.step()
    rig.step()
    assert rig.engine.note() == "" and len(rig.worker.submitted) == 1


def fail_every_submitted(rig: Rig, seconds: float, line: str, name: str | None = None) -> list[str]:
    notes, answered = [], 0
    for _ in range(int(seconds // 5)):
        for action in rig.worker.submitted[answered:]:
            rig.worker.finish(action, line if name in (None, action.name) else None)
        answered = len(rig.worker.submitted)
        rig.landed()
        rig.step(5)
        notes.append(rig.engine.note())
    return notes


def test_a_dead_network_at_cap_one_keeps_both_launches_backing_off_and_the_line_shown(rig: Rig):
    rig.ready()
    notes = fail_every_submitted(rig, 1800, "cannot fetch origin")
    launches = [a for a in rig.worker.submitted if isinstance(a, Launch)]
    assert len(launches) <= 14
    assert "" not in notes[1:]


def test_one_failed_fleet_read_keeps_a_failed_launch_backing_off(rig: Rig):
    rig.ready()
    [launch] = rig.worker.submitted
    rig.worker.finish(launch, "ACME-1: cannot fetch origin")
    rig.step()
    rig.fleets.value = fleet.Fleet([], "the fleet read failed: claude vanished")
    rig.landed()
    rig.step()
    rig.sessions()
    rig.wait(30)
    assert rig.engine.note() == "ACME-1: cannot fetch origin"
    assert [a.name for a in rig.worker.submitted].count(NAME) == 1


def test_a_failed_launch_clears_when_its_story_is_finished(rig: Rig):
    rig.ready()
    [launch] = rig.worker.submitted
    rig.worker.finish(launch, "ACME-1: cannot fetch origin")
    rig.step()
    rig.store.set_issue_state("s1", "Done")
    rig.clock.t += 0.5
    rig.link()
    rig.sessions()
    rig.step()
    rig.step()
    assert rig.engine.note() == ""


def test_five_minutes_of_a_failing_rm_make_a_bounded_number_of_calls(clone: Path):
    configure(clone, 1)
    original, copy = two_sessions("stopped")
    rig = Rig(building(), original, copy)
    held_hand(rig)
    rig.ready()
    notes = fail_every_submitted(rig, 300, "ACME-1: claude rm failed: busy")
    removals = [a for a in rig.worker.submitted if isinstance(a, Remove)]
    assert 2 <= len(removals) <= 4
    assert notes[-1] == "ACME-1: claude rm failed: busy"


def test_a_stop_that_keeps_failing_for_a_finished_story_backs_off_and_shows(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "idle", "idle"))
    held_hand(rig)
    started(rig.store, "s1")
    rig.store.set_issue_state("s1", "Done")
    rig.ready()
    notes = fail_every_submitted(rig, 120, "ACME-1: claude stop failed: busy")
    stops = [a for a in rig.worker.submitted if isinstance(a, Stop) and a.name == NAME]
    assert 2 <= len(stops) <= 3
    assert notes[-1] == "ACME-1: claude stop failed: busy"


def test_a_failed_launch_clears_once_its_story_belongs_to_someone_else(rig: Rig):
    rig.ready()
    notes = fail_every_submitted(rig, 10, "ACME-1: cannot fetch origin")
    assert notes[-1].endswith("cannot fetch origin")
    rig.store.assign("s1", "someone-else")
    rig.store.assign("s2", "someone-else")
    rig.link()
    rig.landed()
    rig.step()
    rig.step()
    assert rig.engine.note() == ""


def test_a_failed_stop_clears_once_its_story_is_reopened(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "idle", "idle"))
    held_hand(rig)
    started(rig.store, "s1")
    rig.store.set_issue_state("s1", "Done")
    rig.ready()
    notes = fail_every_submitted(rig, 10, "ACME-1: claude stop failed: busy", NAME)
    assert notes[-1] == "ACME-1: claude stop failed: busy"
    rig.store.set_issue_state("s1", "In Progress")
    rig.link()
    rig.landed()
    rig.step()
    rig.step()
    assert rig.engine.note() == ""


def test_a_stopped_hand_of_a_reassigned_story_is_never_resumed_for_its_mail(clone: Path):
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "stopped"))
    held_hand(rig)
    started(rig.store, "s1")
    rig.state.post("wake:s1:n1", NAME, asks.ANSWER, "Redis")
    rig.store.assign("s1", "someone-else")
    rig.ready()
    fail_every_submitted(rig, 300, "ACME-1 starting, retrying", NAME)
    assert [a for a in rig.worker.submitted if isinstance(a, Resume)] == []


def test_the_snapshot_counts_a_slot_reserved_for_a_resume(rig: Rig):
    rig.store.assign("s1", "viewer-1")
    rig.store.assign("s2", "someone-else")
    held_hand(rig)
    rig.sessions(row("ACME-1", "blocked", "busy") | {"waitingFor": "input needed"})
    rig.ready()
    rig.step()
    assert rig.shown()["slots"]["used"] == 0
    rig.state.post("k", NAME, "answer", "x")
    rig.state.put(acts.UNHEARD, {"seqs": [rig.state.pending()[0].seq]})
    rig.sessions(row("ACME-1", "stopped"))
    rig.step()
    rig.step()
    assert rig.shown()["slots"]["used"] == 1


def test_a_hand_resumed_under_a_title_of_its_own_shows_no_stalled_item_and_starts_nothing(rig: Rig):
    rig.store.assign("s1", "viewer-1")
    rig.store.assign("s2", "someone-else")
    held_hand(rig, restarts=1)
    started(rig.store, "s1")
    rig.state.launched(NAME, "07fc8010")
    rig.sessions(row("ACME-1", "working", "busy") | {"id": "07fc8010", "name": "acme-1 plan", "sessionId": "07fc-uuid"})
    rig.ready()
    rig.step()
    assert stalls.STALLED not in rig.kinds()
    assert [type(a) for a in rig.worker.submitted] == [Adopt]


def test_the_snapshot_names_a_rate_limit_until_it_lifts(rig: Rig):
    rig.ready()
    rig.step()
    assert rig.shown().get("limited_until") is None
    kept_budget(rig, until=rig.clock() + 600)
    rig.step()
    assert rig.shown()["limited_until"] == iso(int((rig.clock() + 599) * 1000))
    for _ in range(25):
        rig.step(25)
    assert rig.shown()["limited_until"] is None


def test_a_hand_holding_a_reserved_slot_is_filed_as_resuming(rig: Rig):
    rig.store.assign("s1", "viewer-1")
    rig.store.assign("s2", "someone-else")
    held_hand(rig)
    rig.sessions(row("ACME-1", "blocked", "busy"))
    rig.ready()
    rig.step()
    rig.state.post("k", NAME, "answer", "x")
    rig.state.put(acts.UNHEARD, {"seqs": [rig.state.pending()[0].seq]})
    rig.sessions(row("ACME-1", "stopped"))
    rig.step()
    rig.step()
    assert [(h["ref"], h["resuming"]) for h in rig.shown()["hands"]] == [("ACME-1", True)]


def test_a_sibling_merge_posts_its_sync_once_and_keeps_the_snapshot_still(clone: Path):
    configure(clone, 2)
    store = building()
    store.add_repository_label("ACME", "widgets")
    started(store, "s2")
    rig = Rig(store, row("ACME-2", "idle", "idle"))
    rig.state.want("hand-ACME-2", "ACME-2", "s2", queue.STORY_HAND, "/w/acme-2")
    rig.state.adopt("hand-ACME-2", "id-ACME-2", "sid-ACME-2")
    rig.clock.t += 100
    store.set_issue_state("s1", "Done")
    rig.ready()
    slots = []
    for _ in range(4):
        for action in [a for a in rig.worker.submitted if a.name in rig.worker.running]:
            if isinstance(action, Post):
                rig.state.post(action.key, action.name, action.kind, action.body)
            rig.worker.finish(action)
        rig.landed()
        rig.step(0.5)
        slots.append(rig.shown()["slots"])
    assert slots == [slots[0]] * 4
    assert [a.key for a in rig.worker.submitted if isinstance(a, Post)] == ["sync:s1:hand-ACME-2"]


def test_a_mirror_result_pokes_no_fleet_read_and_a_failing_one_backs_off(clone: Path):
    configure(clone, 1)
    rig = Rig(named(building()))
    rig.ready()
    attaches = [a for a in rig.worker.submitted if isinstance(a, Attach)]
    assert [a.name for a in attaches] == ["mirror:s1", "mirror:s2"]
    pokes = rig.fleets.pokes
    for action in attaches:
        rig.worker.finish(action, f"{action.name}: network: Linear is unreachable")
    rig.step()
    assert rig.fleets.pokes == pokes
    notes = fail_every_submitted(rig, 300, "mirror: network: Linear is unreachable", "mirror:s1")
    tries = [a for a in rig.worker.submitted if a.name == "mirror:s1"]
    assert 2 <= len(tries) <= 4
    assert notes[-1].endswith("network: Linear is unreachable")


def owned_backlog(clone: Path) -> Rig:
    configure(clone, 1)
    store = building()
    store.set_project_lead(P1, store.viewer()["id"])
    store.set_project_status(P1, "backlog")
    return Rig(store)


def test_the_owners_engine_moves_the_project_status_once_and_keeps_its_digest(clone: Path):
    rig = owned_backlog(clone)
    rig.ready()
    [status] = [a for a in rig.worker.submitted if isinstance(a, ProjectStatus)]
    assert (status.project, status.kind) == (P1, "planned")
    rig.store.set_project_status(P1, "planned")
    landed(rig, status)
    rig.link()
    rig.wait(60)
    assert [a for a in rig.worker.submitted if isinstance(a, ProjectStatus)] == [status]


def test_a_refused_project_status_backs_off_and_its_line_clears_once_linear_shows_it(clone: Path):
    rig = owned_backlog(clone)
    rig.ready()
    line = f"mirror:{P1}: the workspace has no planned project status"
    notes = fail_every_submitted(rig, 300, line, f"mirror:{P1}")
    tries = [a for a in rig.worker.submitted if isinstance(a, ProjectStatus)]
    assert 2 <= len(tries) <= 4
    assert notes[-1] == line
    rig.store.set_project_status(P1, "planned")
    rig.link()
    rig.wait(10)
    assert rig.engine.note() == ""


def landed(rig: Rig, action: Attach) -> None:
    rig.state.put(action.key, {"digest": action.digest})
    rig.worker.finish(action)


# A sign-off mirror that failed while Linear was down, then a re-sign at a new head that lands.
def test_a_failed_mirror_of_a_superseded_head_clears_once_the_new_head_lands(clone: Path):
    configure(clone, 1)
    store = named(building())
    sign = mirror_signed(store)
    rig = Rig(store)
    rig.ready()
    for action in [a for a in rig.worker.submitted if isinstance(a, Attach)]:
        if action.url == COMMIT:
            rig.worker.finish(action, f"{action.name}: network: Linear is unreachable")
        else:
            landed(rig, action)
    rig.landed()
    rig.step()
    assert rig.engine.note() == "mirror:s1: network: Linear is unreachable"
    store.put_record("s1", replace(sign, version="c3:digest"))
    rig.landed()
    rig.step()
    [moved] = [a for a in rig.worker.submitted if isinstance(a, Attach) and a.url.endswith("/c3")]
    landed(rig, moved)
    rig.landed()
    rig.step()
    rig.landed()
    rig.step()
    assert rig.engine.note() == ""


def test_a_failed_mirror_stays_while_linear_cannot_be_read_even_once_superseded(clone: Path):
    configure(clone, 1)
    store = named(building())
    sign = mirror_signed(store)
    rig = Rig(store)
    rig.ready()
    for action in [a for a in rig.worker.submitted if isinstance(a, Attach)]:
        if action.url == COMMIT:
            rig.worker.finish(action, f"{action.name}: network: Linear is unreachable")
        else:
            landed(rig, action)
    rig.landed()
    rig.step()
    store.put_record("s1", replace(sign, data=sign.data | {"answer": signoff.NOT_YET, "note": "rename it"}))
    rig.down.down = True
    rig.clock.t += 0.5
    rig.link()
    for _ in range(3):
        rig.landed()
        rig.step()
    assert rig.engine.note() == "mirror:s1: network: Linear is unreachable"


def test_a_deaf_captain_comes_before_a_held_failure_line(rig: Rig):
    captain = row("x", "idle", "busy", at=int((T - 600) * 1000)) | {"name": "captain"}
    rig.sessions(captain)
    rig.ready()
    check = SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-orders", None)
    rig.worker.done.append((check, "merged:ACME-1: gh pr view failed: auth"))
    rig.wait(35)
    assert rig.engine.note() == f"{watch.DEAF}; merged:ACME-1: gh pr view failed: auth"


def test_a_leave_result_pokes_no_fleet_read(clone: Path):
    configure(clone, 1)
    store = released(CHORES[:1])
    started(store, "s1")
    rig = Rig(store, row("ACME-1", "stopped"))
    rig.ready()
    [leave] = [a for a in rig.worker.submitted if isinstance(a, Leave)]
    pokes = rig.fleets.pokes
    rig.worker.finish(leave)
    rig.step()
    assert rig.fleets.pokes == pokes


@pytest.mark.parametrize(
    "action",
    [
        SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-orders", None),
        RetireMerge("retire:ACME-1", "s1", "ACME-1"),
        ClosePull("close:ACME-1", "s1", "ACME-1", "Alpha", Path("/w/widgets"), "acme-1-orders"),
        Flush(),
    ],
)
def test_a_result_that_changes_no_session_pokes_no_fleet_read(rig: Rig, action: Action):
    rig.ready()
    pokes = rig.fleets.pokes
    rig.worker.done.append((action, None))
    rig.step()
    assert rig.fleets.pokes == pokes


def signed_story(rig: Rig) -> None:
    rig.store.assign("s1", "viewer-1")
    sign = {"answer": "Sign off", "by": "viewer-1", "repo": "acme/widgets"}
    rig.store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", sign))
    rig.store.put_record("s1", Record("worktree", "s1", "1", "agent:build", {"branch": "acme-1-orders"}))


def test_a_failed_merge_check_stays_the_note_and_is_not_retried_inside_its_backoff(rig: Rig):
    signed_story(rig)
    rig.ready()
    [check] = [a for a in rig.worker.submitted if isinstance(a, SettleMerge)]
    rig.worker.finish(check, "merged:ACME-1: gh pr view failed: auth")
    for _ in range(5):
        rig.landed()
        rig.step()
    assert rig.engine.note() == "merged:ACME-1: gh pr view failed: auth"
    assert [a for a in rig.worker.submitted if isinstance(a, SettleMerge)] == [check]


@pytest.mark.parametrize("items,next_open", [(CHORES[:1], False), (CHORES[:1], True), ([], False)])
def test_a_failed_retire_stays_the_note_once_every_story_is_done(clone: Path, items: list[str], next_open: bool):
    configure(clone, 1)
    store = released(items)
    if next_open:
        opened_next(store)
    rig = Rig(store)
    rig.ready()
    retire = RetireMerge("retire:ACME-1", "s1", "ACME-1")
    rig.worker.done.append((retire, "retire:ACME-1: network: Linear is unreachable"))
    for _ in range(5):
        rig.landed()
        rig.step()
    assert rig.engine.note() == "retire:ACME-1: network: Linear is unreachable"


def test_a_released_feature_mirrors_with_no_linear_read_between_links(clone: Path):
    configure(clone, 1)
    store = named(building())
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    rig = Rig(store)
    rig.link()
    calls = rig.down.calls
    rig.clock.t += 0.5
    rig.landed()
    rig.engine.tick()
    for _ in range(5):
        rig.landed()
        rig.step()
    assert rig.down.calls == calls
    assert [a.name for a in rig.worker.submitted if isinstance(a, Attach)] == ["mirror:s1", "mirror:s2"]


def test_a_teammates_newer_release_leaves_the_owners_release_mirrored(clone: Path):
    configure(clone, 1)
    store = named(building())
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    omega = create_id("ACME:Omega", "feature")
    store.create_project(omega, "ACME", "Omega", "", [FEATURE_LABEL])
    store.set_project_dates(omega, "2026-11-23", "2026-11-30")
    clocked(store, "2026-11-23T00:00:00Z", omega)
    store.set_project_lead(omega, "viewer-9")
    store.create_issue("omega0", "ACME", "Omega", "Outcome.", omega, [])
    store.set_issue_state("omega0", "Done")
    rig = Rig(store)
    rig.link()
    rig.clock.t += 0.5
    rig.landed()
    rig.engine.tick()
    for _ in range(5):
        rig.landed()
        rig.step()
    assert [a.name for a in rig.worker.submitted if isinstance(a, Attach)] == ["mirror:s1", "mirror:s2"]


def released_link_calls(clone: Path, store: FakeStore) -> int:
    configure(clone, 1)
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    rig = Rig(store)
    rig.link()
    return rig.down.calls


def test_a_link_reads_the_contract_only_for_a_named_approval(clone: Path):
    assert released_link_calls(clone, building()) + 1 == released_link_calls(clone, named(building()))


def test_an_approval_named_between_links_waits_for_the_next_link_without_a_read(clone: Path):
    configure(clone, 1)
    store = building()
    for story in ("s1", "s2"):
        store.set_issue_state(story, "Done")
    rig = Rig(store)
    rig.ready()
    named(store)
    calls = rig.down.calls
    for _ in range(3):
        rig.landed()
        rig.step()
    assert rig.down.calls == calls
    assert not [a for a in rig.worker.submitted if isinstance(a, Attach)]
    rig.clock.t += 0.5
    rig.link()
    rig.landed()
    rig.step()
    assert [a.name for a in rig.worker.submitted if isinstance(a, Attach)] == ["mirror:s1", "mirror:s2"]


def test_reconcile_hears_only_the_spikes_asked_in_this_feature(clone: Path, monkeypatch: pytest.MonkeyPatch):
    configure(clone, 1)
    rig = Rig(empty_feature())
    here, elsewhere = spikes.key(P1, "Does it keep order?"), spikes.key("p-other", "Does it keep order?")
    for key in (here, elsewhere):
        path = spikes.question_path(answers.state_dir(), key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("Does it keep order?")
    seen = []
    real = engine.reconcile
    monkeypatch.setattr(engine, "reconcile", lambda facts, store: seen.append(facts.asked) or real(facts, store))
    rig.ready()
    rig.step()
    assert seen and seen[-1] == frozenset({here})


def test_the_answer_that_settles_an_older_features_last_chore_reaches_its_story_map(clone: Path):
    configure(clone, 1)
    store = released()
    for story in ("s1", "s2"):
        mapped_stub(store, story, [], [])
    store.put_record("s1", chores.after_record(chores.AFTER_DONE, "s1", 1, CHORES[0], {"note": "ran"}))
    left = chores.after_record(chores.AFTER_PERSON, "s1", 2, CHORES[1], {"why": "its hand stopped"})
    store.put_record("s1", left)
    opened_next(store)
    rig = Rig(store)
    rig.ready()
    [shown] = [a for a in rig.worker.submitted if isinstance(a, PutDocument)]
    assert f"{CHORES[1]} (left for the person)" in shown.body
    rig.state.put(shown.key, {"digest": shown.digest})
    rig.worker.finish(shown)
    answer = {"answer": chores.MAKE_STORY, "by": "me"}
    store.put_record("s1", Record(chores.AFTER, "s1:2", left.version, "person:sess", answer))
    assert not rig.link().reading.chores
    rig.wait(30)
    [*_, settled] = [a for a in rig.worker.submitted if isinstance(a, PutDocument)]
    assert f"{CHORES[1]} (made into a story)" in settled.body
    rig.state.put(settled.key, {"digest": settled.digest})
    rig.worker.finish(settled)
    rig.link()
    rig.wait(30)
    store.put_record("s1", Record(chores.AFTER, "s1:2", left.version, "person:sess", {"answer": chores.DROP}))
    rig.wait(30)
    assert [a for a in rig.worker.submitted if isinstance(a, PutDocument)][-1] is settled


def test_a_story_canceled_after_merge_gets_no_chore_hand_while_its_mirror_waits(clone: Path):
    configure(clone, 2)
    store = released()
    for story in ("s1", "s2"):
        mapped_stub(store, story, [], [])
    opened_next(store)
    rig = Rig(store)
    rig.ready()
    assert any(isinstance(a, Launch) for a in rig.worker.submitted)
    rig.worker.submitted.clear()
    rig.worker.running.clear()
    store.set_issue_state("s1", "Canceled")
    rig.link()
    rig.wait(30)
    [document] = [a for a in rig.worker.submitted if isinstance(a, PutDocument)]
    assert document.parent == P1 and "## ACME-1 Orders" in document.body
    assert not [a for a in rig.worker.submitted if isinstance(a, Launch)]


def ticking(start: float) -> Callable[[], str]:
    ms = iter(range(int(start * 1000), int(start * 1000) + 10**9))
    return lambda: iso(next(ms))


def test_the_engine_names_5x_work_only_on_its_first_run(clone: Path):
    five_x_clone(clone, worktrees=("acme-7",))
    rig = Rig(building())
    line = upgrade_named("widgets", "acme-7")
    assert rig.engine.note() == line
    again = Engine("ACME", rig.state, rig.fleets, rig.linear, rig.worker, rig.clock, 42)
    assert line not in again.note()


def test_a_story_merged_before_the_first_run_starts_no_chore_hand(clone: Path):
    store = released(CHORES[:1], FakeStore(now=ticking(T - 86400)))
    rig = Rig(store)
    rig.ready()
    rig.step()
    assert not [a for a in rig.worker.submitted if isinstance(a, Launch)]
    [(n, text, why)] = chores.after_merge_for_person(store.records("s1"), "s1")
    assert (n, text, why) == (1, CHORES[0], upgrade.MERGED_BEFORE)
    assert chores.after_status(store.records("s1"), "s1", 1, CHORES[0])[0] == chores.FOR_PERSON


def test_a_story_merged_after_the_first_run_still_gets_its_chore_hand(clone: Path):
    store = released(CHORES[:1], FakeStore(now=ticking(T + 60)))
    rig = Rig(store)
    rig.ready()
    rig.step()
    assert [a.name for a in rig.worker.submitted if isinstance(a, Launch)] == [NAME]
    assert chores.after_merge_for_person(store.records("s1"), "s1") == []


def test_a_failed_chore_launch_keeps_its_line_and_backs_off(clone: Path):
    rig = Rig(released(CHORES[:1], FakeStore(now=ticking(T + 60))))
    rig.ready()
    rig.step()
    [launch] = [a for a in rig.worker.submitted if isinstance(a, Launch)]
    rig.worker.finish(launch, "ACME-1: cannot fetch origin")
    rig.step()
    rig.sessions()
    rig.wait(3)
    assert rig.engine.note() == "ACME-1: cannot fetch origin"
    assert [a.name for a in rig.worker.submitted if isinstance(a, Launch)] == [NAME]


def test_a_first_run_note_keeps_the_linear_failure_and_adds_the_5x_work(clone: Path):
    five_x_clone(clone, worktrees=("acme-7",))
    rig = Rig(building())
    rig.linear.value = Linked(stores=None, reading=None, at=rig.clock(), error="network: Linear is unreachable")
    rig.step()
    line = upgrade_named("widgets", "acme-7")
    assert rig.engine.note() == f"cannot read Linear: network: Linear is unreachable; {line}"


def newer_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    versions = tmp_path / "cache" / "acme" / "deckhand"
    monkeypatch.setattr(upgrade, "ROOT", installed(versions, __version__))
    installed(versions, "99.0.0")
    return f"deckhand 99.0.0 is installed and this engine runs {__version__}: press q, then start the engine again"


@pytest.mark.parametrize("held", [False, True])
def test_an_outdated_engine_launches_and_resumes_nothing_and_says_so(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
):
    line = newer_installed(tmp_path, monkeypatch)
    configure(clone, 1)
    rig = Rig(building(), *([row("ACME-1", "stopped")] if held else []))
    if held:
        held_hand(rig)
        rig.state.post("wake:s1:n1", NAME, asks.ANSWER, "Redis")
        started(rig.store, "s1")
    rig.ready()
    rig.step()
    assert not [a for a in rig.worker.submitted if isinstance(a, Launch | Resume)]
    assert rig.engine.note() == line


def test_an_outdated_engine_still_stops_a_hand(clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    line = newer_installed(tmp_path, monkeypatch)
    configure(clone, 1)
    rig = Rig(building(), row("ACME-1", "idle", "idle"))
    held_hand(rig)
    started(rig.store, "s1")
    rig.store.set_issue_state("s1", "Done")
    rig.ready()
    [stop] = [a for a in rig.worker.submitted if a.name == NAME]
    assert isinstance(stop, Stop) and stop.why == "finished"
    rig.worker.finish(stop, "ACME-1: claude stop failed")
    rig.step()
    assert rig.engine.note() == f"{line}; ACME-1: claude stop failed"


def test_the_persons_done_on_a_prompt_wakes_the_hand_once_the_prompt_clears(
    clone: Path, capsys: pytest.CaptureFixture[str]
):
    configure(clone, 1)
    store = building()
    started(store, "s1")
    asking = row("ACME-1", "working", "busy") | {"waitingFor": fleet.PERMISSION}
    rig = Rig(store, asking)
    held_hand(rig)
    rig.state.turn_started(NAME)
    capsys.readouterr()
    Decide(FakeStore()).context(["prompt", "id-ACME-1", "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(answers.state_dir(), shown["tool_input"]["questions"][0], "Done")
    Decide(FakeStore()).apply([shown["nonce"]])
    rig.ready()
    assert [a for a in rig.worker.submitted if isinstance(a, Post)] == []
    rig.sessions(row("ACME-1", "working", "busy"))
    rig.linear.at = rig.clock()
    rig.step()
    [nudge] = [a for a in rig.worker.submitted if isinstance(a, Post)]
    assert (nudge.name, nudge.kind, nudge.restart) == (NAME, wakes.NUDGE, False)
    rig.state.post(nudge.key, nudge.name, nudge.kind, nudge.body)
    rig.worker.finish(nudge)
    rig.landed()
    rig.step(2)
    assert [a for a in rig.worker.submitted if isinstance(a, Post)] == [nudge]


def test_the_engine_flushes_only_while_the_store_holds_waiting_records(rig: Rig):
    rig.ready()
    assert not any(isinstance(a, Flush) for a in rig.worker.submitted)
    rig.store.queued = 3
    calls = rig.down.calls
    rig.step()
    [flush] = [a for a in rig.worker.submitted if isinstance(a, Flush)]
    assert flush.name == "outbox" and rig.down.calls == calls
    rig.store.queued = 0
    rig.worker.finish(flush)
    rig.landed()
    rig.step()
    rig.step()
    assert len([a for a in rig.worker.submitted if isinstance(a, Flush)]) == 1


def test_a_flush_line_clears_a_while_after_nothing_waits(rig: Rig):
    rig.ready()
    rig.store.queued = 1
    rig.step()
    [flush] = [a for a in rig.worker.submitted if isinstance(a, Flush)]
    rig.store.queued = 0
    line = "the decision-item records of an issue Linear no longer has are dropped"
    rig.worker.finish(flush, line)
    rig.landed()
    rig.step()
    rig.landed()
    rig.step()
    assert rig.engine.note() == line
    rig.wait(RETRY_AFTER + 5)
    assert rig.engine.note() != line


def stamped(store: FakeStore, version: str) -> Record:
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    found = {implplan.APPROVED: versions.approved_stamp(feature.approval, "s1")}
    plan = Record(implplan.PURPOSE, "s1", version, "agent:implplan", manifest() | {"owner": None} | found)
    store.put_record("s1", plan)
    return plan


def fresh_plan(rig: Rig) -> str | None:
    assert rig.engine._good is not None
    fresh = rig.engine._fresh_records(rig.engine._good)
    assert fresh is not None
    held = [r for r in fresh["s1"] if r.kind == implplan.PURPOSE]
    return held[-1].version if held else None


def test_the_engines_fresh_read_judges_a_plan_by_the_approval_it_reads_with_it(clone: Path):
    configure(clone, 1)
    store = ready_with_an_algorithm_story()
    decided(store, "lean", "s1", "Not needed", ["s1"])
    approved(store)
    rig = Rig(store)
    rig.ready()
    stamped(store, "p1")
    assert fresh_plan(rig) == "p1"
    decided(store, "lean", "s1", "Prove it in Lean", ["s1"])
    approved(store, "n2")
    assert fresh_plan(rig) is None
    stamped(store, "p2")
    assert fresh_plan(rig) == "p2"


def test_a_prompt_that_clears_and_comes_back_on_one_session_is_a_new_item(clone: Path):
    configure(clone, 1)
    store = building()
    store.assign("s1", "viewer-1")
    started(store, "s1")
    asking = row("ACME-1", "working", "busy") | {"waitingFor": fleet.PERMISSION}
    rig = Rig(store, asking)
    held_hand(rig)
    rig.ready()
    keys = []
    for rows in ([asking], [row("ACME-1", "working", "busy")], [asking]):
        rig.fleets.value = replace(fleet.sessions(Shell(*rows)), read_at=rig.clock())
        rig.landed()
        rig.step(5)
        keys.append([item["key"] for item in rig.shown()["items"] if item["kind"] == "prompt"])
    [first], [], [second] = keys
    assert first != second


FLOOR_RULE = "Claude Code 2.1.1 is older than 2.1.345; update Claude Code"


def floored(clone: Path, shell: Shell) -> tuple[Rig, Launch]:
    rig = Rig(released(CHORES[:1], FakeStore(now=ticking(T + 60))))
    rig.engine = Engine("ACME", rig.state, rig.fleets, rig.linear, rig.worker, rig.clock, 42, shell)
    rig.ready()
    rig.step()
    [launch] = [a for a in rig.worker.submitted if isinstance(a, Launch)]
    rig.worker.finish(launch, Floor(f"ACME-1: {FLOOR_RULE}", FLOOR_RULE))
    rig.step()
    return rig, launch


def test_a_launch_refused_for_the_claude_code_floor_is_named_in_the_snapshot(clone: Path):
    rig, launch = floored(clone, Shell(version="2.1.1 (Claude Code)"))
    assert rig.shown()["floor"] == FLOOR_RULE
    assert rig.engine.note() == f"ACME-1: {FLOOR_RULE}"
    rig.worker.finish(launch, None)
    rig.step()
    assert rig.shown()["floor"] is None


def test_the_floor_outlasts_a_linear_read(clone: Path):
    rig, _ = floored(clone, Shell(version="2.1.1 (Claude Code)"))
    rig.link()
    rig.landed()
    rig.step()
    assert rig.shown()["floor"] == FLOOR_RULE


class Hung(Shell):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] == ["claude", "--version"]:
            time.sleep(2)
        return super().__call__(argv, cwd, stdin)


def test_the_floor_check_runs_on_the_worker_and_never_holds_the_tick(clone: Path):
    shell = Hung(version="2.1.1 (Claude Code)")
    rig, _ = floored(clone, shell)
    began = time.monotonic()
    rig.wait(RETRY_AFTER)
    assert time.monotonic() - began < 1.0
    assert ["claude", "--version"] not in [argv for argv, _ in shell.calls]
    checks = [a for a in rig.worker.submitted if isinstance(a, CheckFloor)]
    assert len(checks) == 1 and rig.shown()["floor"] == FLOOR_RULE
    rig.wait(RETRY_AFTER)
    assert len([a for a in rig.worker.submitted if isinstance(a, CheckFloor)]) == 1
    rig.worker.finish(checks[0], None)
    rig.step()
    assert rig.shown()["floor"] is None


def test_a_restarted_engine_drops_the_floor_its_last_run_left(clone: Path):
    rig, _ = floored(clone, Shell(version="2.1.1 (Claude Code)"))
    rig.engine = Engine("ACME", rig.state, rig.fleets, rig.linear, rig.worker, rig.clock, 42, Shell())
    rig.linear.value = Linked(stores=None, reading=None, at=rig.clock(), error="network: Linear is unreachable")
    rig.step()
    assert rig.shown()["stale_since"] is not None and rig.shown()["floor"] is None


def test_the_settled_stories_name_every_spike_hand_answered_or_stopped():
    store = building()
    current = features.current(store, "ACME")
    assert current is not None
    held = Reading("ACME", current, ME, [], {}, [], crewed=[current], answered=frozenset({"k1"}))
    boxes = {"k2": {"stopped": True}, "k3": {"stopped": False}}
    found = engine._stories(Facts(0.0, 0.0, fleet.Fleet([]), {}, [], held, 1, boxes=boxes))
    assert found is not None and found.spikes_done == {fleet.spike_name("k1"), fleet.spike_name("k2")}


def test_an_untrusted_clone_reaches_the_snapshot_and_leaves_once_its_row_is_dropped(rig: Rig, clone: Path):
    rig.ready()
    with LocalState(default_path()) as acted:
        acted.put(f"{clone_items.UNTRUSTED}{clone}", {})
    rig.step()
    [item] = [i for i in rig.shown()["items"] if i["kind"] == clone_items.TRUST]
    assert (item["ref"], item["lines"][0]) == ("widgets", f"Claude Code does not trust {clone} yet")
    with LocalState(default_path()) as acted:
        acted.drop(f"{clone_items.UNTRUSTED}{clone}")
    rig.step()
    assert clone_items.TRUST not in rig.kinds()


def test_a_hand_that_fails_to_start_three_times_reaches_the_snapshot_as_needs_you(rig: Rig):
    rig.ready()
    with LocalState(default_path()) as acted:
        acted.want("hand-ACME-1", "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
        acted.put(f"{starts.FAILED}hand-ACME-1", {"count": 3, "line": "Error: Invalid API key", "label": "ACME-1"})
    rig.step()
    [item] = [i for i in rig.shown()["items"] if i["kind"] == starts.KIND]
    assert (item["ref"], item["state"]) == ("ACME-1", queue.ASKS)
    assert item["lines"][0] == "ACME-1 failed to start 3 times: Error: Invalid API key"


def test_reconcile_reads_a_worktree_head_through_the_engines_runner(rig: Rig, monkeypatch: pytest.MonkeyPatch):
    seen: list[Facts] = []
    real = engine.reconcile
    monkeypatch.setattr(engine, "reconcile", lambda facts, store: seen.append(facts) or real(facts, store))
    shell = Shell()
    rig.engine = Engine("ACME", rig.state, rig.fleets, rig.linear, rig.worker, rig.clock, 42, shell)
    rig.ready()
    assert seen[-1].heads(Path("/w/acme-1")) is None
    assert (["git", "rev-parse", "HEAD"], Path("/w/acme-1")) in shell.calls


def test_a_hand_retrying_through_a_linear_outage_reaches_the_person_past_its_window(rig: Rig):
    def retrying() -> None:
        rig.fleets.value = fleet.sessions(Shell(row("ACME-1", "blocked", "busy")), clock=rig.clock)
        rig.landed()

    rig.store.assign("s1", "viewer-1")
    rig.store.assign("s2", "someone-else")
    held_hand(rig)
    retrying()
    rig.ready()
    rig.step()
    assert "retrying" not in rig.kinds()
    rig.down.down = True
    rig.link()
    for _ in range(int(idle.WORKING_IDLE_AFTER // 5) + 6):
        retrying()
        rig.step(5)
    assert "retrying" in rig.kinds()
    assert rig.shown()["stale_why"] == "offline"
