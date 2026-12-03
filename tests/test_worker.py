from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from deckhand import queue
from deckhand import worker as worker_module
from deckhand.actions import Action, Adopt, Post, Resume
from deckhand.linear.client import default_transport
from deckhand.step import Refusal
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from deckhand.worker import Runs, Worker, opened_acts
from tests.conftest import Wire
from tests.shell import Shell

NAME = "hand-ACME-1"


def drained(worker: Worker, count: int) -> list[tuple[Action, str | None]]:
    found: list[tuple[Action, str | None]] = []
    for _ in range(500):
        found += worker.results()
        if len(found) >= count:
            break
        threading.Event().wait(0.01)
    return found


def test_the_worker_runs_actions_on_its_own_connection_and_closes_it():
    with LocalState(default_path()) as rows:
        rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
    worker = Worker(lambda: opened_acts(Shell()))
    worker.start()
    adopt = Adopt(NAME, "id-ACME-1", "sid-ACME-1")
    worker.submit(adopt)
    assert drained(worker, 1) == [(adopt, None)]
    worker.stop()
    with LocalState(default_path()) as rows:
        assert rows.hands()[NAME].session == "sid-ACME-1"


def test_each_action_forgets_what_the_last_one_read(monkeypatch: pytest.MonkeyPatch):
    forgot: list[int] = []
    monkeypatch.setattr(worker_module.Stores, "forget", lambda self: forgot.append(1))
    with LocalState(default_path()) as rows:
        rows.want(NAME, "ACME-1", "s1", queue.STORY_HAND, "/w/acme-1")
    with opened_acts(Shell()) as runs:
        runs.run(Adopt(NAME, "id-ACME-1", "sid-ACME-1"))
        runs.run(Adopt(NAME, "id-ACME-1", "sid-ACME-1"))
    assert forgot == [1, 1]


def test_two_actions_for_one_name_both_run_in_order_and_hold_it_busy():
    gate, inside = threading.Event(), threading.Event()
    ran: list[Action] = []

    class Slow:
        def run(self, action: Action) -> str | None:
            ran.append(action)
            inside.set()
            gate.wait(5)
            return None

    @contextmanager
    def opened() -> Iterator[Runs]:
        yield Slow()

    worker = Worker(opened)
    worker.start()
    post = Post(NAME, "sync:s2:hand-ACME-1", "sync", "body", "s1", None)
    resume = Resume(NAME, "sid-ACME-1", "/w", "text", (1,))
    worker.submit(post)
    worker.submit(resume)
    assert inside.wait(5)
    assert worker.busy() == frozenset({NAME})
    gate.set()
    assert drained(worker, 2) == [(post, None), (resume, None)]
    worker.stop()
    assert ran == [post, resume] and worker.busy() == frozenset()


def test_a_state_that_cannot_open_answers_every_action_with_a_line(tmp_path: Path):
    @contextmanager
    def opened() -> Iterator[Runs]:
        raise Refusal("deckhand.db cannot be opened")
        yield

    worker = Worker(opened)
    worker.start()
    adopt = Adopt(NAME, "id-ACME-1", "sid-ACME-1")
    worker.submit(adopt)
    assert drained(worker, 1) == [(adopt, "ACME-1: deckhand.db cannot be opened")]
    worker.stop()


def test_a_state_that_opens_on_a_later_try_runs_the_next_action():
    tries = []

    class Ran:
        def run(self, action: Action) -> str | None:
            return None

    @contextmanager
    def opened() -> Iterator[Runs]:
        tries.append(1)
        if len(tries) == 1:
            raise Refusal("deckhand.db cannot be opened")
        yield Ran()

    worker = Worker(opened)
    worker.start()
    adopt = Adopt(NAME, "id-ACME-1", "sid-ACME-1")
    worker.submit(adopt)
    assert drained(worker, 1) == [(adopt, "ACME-1: deckhand.db cannot be opened")]
    worker.submit(adopt)
    assert drained(worker, 1) == [(adopt, None)]
    worker.stop()


def test_a_stopped_worker_drops_what_is_still_queued():
    gate, inside = threading.Event(), threading.Event()
    ran: list[Action] = []

    class Slow:
        def run(self, action: Action) -> str | None:
            ran.append(action)
            inside.set()
            gate.wait(5)
            return None

    @contextmanager
    def opened() -> Iterator[Runs]:
        yield Slow()

    worker = Worker(opened)
    worker.start()
    first, second = Adopt(NAME, "id-1", "sid-1"), Adopt("hand-ACME-2", "id-2", "sid-2")
    worker.submit(first)
    worker.submit(second)
    assert inside.wait(5)
    threading.Timer(0.1, gate.set).start()
    worker.stop()
    assert ran == [first]


def test_queued_mirrors_fail_fast_after_one_linear_timeout(wire: Wire):
    class Sending:
        def run(self, action: Action) -> str | None:
            return None if wire.send() else "asleep"

    @contextmanager
    def opened() -> Iterator[Runs]:
        yield Sending()

    worker = Worker(opened)
    worker.start()
    actions = [Adopt(NAME, "id-ACME-1", "sid-ACME-1")] * 3
    for action in actions:
        worker.submit(action)
    assert drained(worker, 3) == [(action, "asleep") for action in actions]
    worker.stop()
    assert wire.sent == 1


def test_a_worker_action_retries_a_transport_that_went_down_thirty_seconds_ago(
    wire: Wire, monkeypatch: pytest.MonkeyPatch
):
    now = [100.0]
    monkeypatch.setattr(default_transport, "_clock", lambda: now[0], raising=False)

    class Sending:
        def run(self, action: Action) -> str | None:
            return None if wire.send() else "asleep"

    @contextmanager
    def opened() -> Iterator[Runs]:
        yield Sending()

    worker = Worker(opened)
    worker.start()
    adopt = Adopt(NAME, "id-ACME-1", "sid-ACME-1")
    worker.submit(adopt)
    assert drained(worker, 1) == [(adopt, "asleep")]
    wire.up = True
    worker.submit(adopt)
    assert drained(worker, 1) == [(adopt, "asleep")]
    now[0] += 30.0
    worker.submit(adopt)
    assert drained(worker, 1) == [(adopt, None)]
    worker.stop()
    assert wire.sent == 2
