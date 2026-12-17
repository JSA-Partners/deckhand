from __future__ import annotations

from pathlib import Path

from deckhand import queue, reassign, wakes
from deckhand.actions import Leave, Resume, Stop
from deckhand.reconcile import reconcile
from deckhand.records import HAND, Record
from deckhand.slots import reserved
from deckhand.steps.after import After
from deckhand.store.state import Message
from tests.shell import row
from tests.test_chores import opened_next, released
from tests.test_feature_approval import TEAM, setup
from tests.test_reconcile import (
    T,
    alone,
    at,
    clone,
    facts,
    hand_row,
    held,
    launch,
    mail,
    resume,
    spike_answered,
    spike_hand,
    started,
    state,
)
from tests.test_step_hand import ME, building, spike_row
from tests.test_step_stories import setup as empty_feature

__all__ = ["clone", "state"]


def test_a_stopped_hand_with_mail_is_resumed_with_the_text(clone: Path):
    store = alone()
    m = mail()
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(m,)), store)
    assert found == [resume(store, [m])]


def test_a_stopped_hand_with_mail_waits_for_a_slot(clone: Path):
    store = alone()
    sessions = (row("ACME-1", "stopped"), row("ACME-9", "working", "busy"))
    assert reconcile(facts(store, *sessions, hands=(held(),), pending=(mail(),)), store) == []


def test_an_alive_hand_with_fresh_mail_is_left_to_its_watcher(clone: Path):
    store = alone()
    idle = row("ACME-1", "idle", "idle")
    assert reconcile(facts(store, idle, hands=(held(),), pending=(mail(),), now=T + 10), store) == []


def test_an_idle_alive_hand_deaf_for_two_minutes_is_stopped(clone: Path):
    store = alone()
    idle = row("ACME-1", "idle", "idle")
    found = reconcile(facts(store, idle, hands=(held(),), pending=(mail(),), now=T + 121), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "unheard", (1,))]
    seen = mail(delivered=at(T + 5))
    assert reconcile(facts(store, idle, hands=(held(),), pending=(seen,), now=T + 121), store) == []


def test_a_working_hand_mid_turn_or_one_at_a_native_prompt_is_never_stopped_as_deaf(clone: Path):
    store = alone()
    for session in (row("ACME-1", "working", "busy"), row("ACME-1", "idle", "idle") | {"waitingFor": "input needed"}):
        assert reconcile(facts(store, session, hands=(held(),), pending=(mail(),), now=T + 600), store) == []


def test_unheard_mail_stops_a_hand_whose_turn_ended_though_the_fleet_says_working(clone: Path):
    store = alone()
    working = row("ACME-1", "working", "busy", at=int((T - 120) * 1000))
    ended = held(turn_started=at(T - 60), turn_ended=at(T - 30))
    found = reconcile(facts(store, working, hands=(ended,), pending=(mail(),), now=T + 601), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "unheard", (1,))]
    busy = held(turn_started=at(T - 10), turn_ended=at(T - 30))
    assert reconcile(facts(store, working, hands=(busy,), pending=(mail(),), now=T + 601), store) == []


def test_a_hand_the_fleet_says_is_working_is_not_stopped_as_deaf_at_two_minutes(clone: Path):
    store = alone()
    working = row("ACME-1", "working", "busy")
    ended = held(turn_started=at(T - 60), turn_ended=at(T - 30))
    assert reconcile(facts(store, working, hands=(ended,), pending=(mail(),), now=T + 121), store) == []


def test_a_due_story_with_unacknowledged_mail_is_not_nudged(clone: Path):
    store = alone()
    started(store)
    seen = mail(delivered=at(T))
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(seen,)), store)
    assert [type(action) for action in found] == [Resume]


def test_a_resume_carries_mail_delivered_but_not_acknowledged(clone: Path):
    store = alone()
    started(store)
    seen, fresh = mail(1, delivered=at(T)), mail(2)
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(seen, fresh)), store)
    assert found == [resume(store, [seen, fresh])]


def test_mail_for_a_stopped_hand_wins_the_last_slot_over_a_new_story(clone: Path):
    store = building()
    m = mail()
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(m,), cap=1), store)
    assert found == [resume(store, [m])]
    found = reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(m,), cap=2), store)
    assert found == [resume(store, [m]), launch(store, clone, "ACME-2")]


def test_a_wake_from_sleep_restarts_the_deaf_clock(clone: Path):
    store = alone()
    idle = row("ACME-1", "idle", "idle")
    woken = facts(store, idle, hands=(held(),), pending=(mail(),), woke=T + 3600, now=T + 3610)
    assert reconcile(woken, store) == []


def test_a_draft_session_is_never_lent_to_a_story_hand_with_mail(clone: Path):
    store = alone()
    started(store, kind=queue.DRAFT_HAND)
    found = reconcile(facts(store, row("ACME-1", "done"), hands=(hand_row(),), pending=(mail(),)), store)
    assert found == [launch(store, clone)]


def test_a_finished_hand_with_mail_is_never_resumed(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    store.set_issue_state("s1", "Done")
    assert reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(mail(),)), store) == []


def test_a_written_draft_with_mail_is_never_resumed(clone: Path):
    store = setup()
    store.assign("s2", "someone-else")
    started(store, kind=queue.DRAFT_HAND)
    store.put_record("s1", Record(queue.DRAFT, "s1", "v1", HAND, {}))
    hand = held(kind=queue.DRAFT_HAND)
    assert reconcile(facts(store, row("ACME-1", "stopped"), hands=(hand,), pending=(mail(),)), store) == []


def test_an_unheard_stop_and_its_resume_are_not_the_stops_restart(clone: Path):
    store = alone()
    started(store)
    sync = Message(1, "sync:s2:hand-ACME-1", "hand-ACME-1", wakes.SYNC, "ACME-2 merged.", at(T), None, None)
    hand, heard = held(restarts=1), frozenset({1})
    idle, stopped = row("ACME-1", "idle", "idle"), row("ACME-1", "stopped")
    found = reconcile(facts(store, idle, hands=(hand,), pending=(sync,), now=T + 121), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "unheard", (1,))]
    found = reconcile(facts(store, stopped, hands=(hand,), pending=(sync,), now=T + 130, unheard=heard), store)
    assert found == [Resume("hand-ACME-1", "sid-ACME-1", "/w/acme-1", wakes.prompt([sync]), (1,))]
    assert reconcile(facts(store, idle, hands=(hand,), pending=(sync,), now=T + 600, unheard=heard), store) == []


def test_the_deaf_clock_runs_from_the_last_turn_end(clone: Path):
    store = alone()
    idle = row("ACME-1", "idle", "idle")
    hand = held(turn_ended=at(T + 100))
    assert reconcile(facts(store, idle, hands=(hand,), pending=(mail(),), now=T + 150), store) == []
    found = reconcile(facts(store, idle, hands=(hand,), pending=(mail(),), now=T + 221), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "unheard", (1,))]


def test_an_unheard_stop_waits_for_a_slot_to_resume_into(clone: Path):
    store = alone()
    started(store)
    sync = Message(1, "sync:s3:hand-ACME-1", "hand-ACME-1", wakes.SYNC, "ACME-3 merged.", at(T), None, None)
    sessions = (row("ACME-1", "idle", "idle"), row("ACME-9", "working", "busy"))
    assert reconcile(facts(store, *sessions, hands=(held(),), pending=(sync,), now=T + 121), store) == []


def test_a_hand_that_left_its_chore_to_the_person_is_not_resumed_in_a_released_feature(clone: Path):
    store = released(["rotate the webhook secret"])
    opened_next(store)
    After(store).apply(["ACME-1", "person", "1", "--why", "the secret lives in the vault", *TEAM])
    assert reconcile(facts(store, row("ACME-1", "stopped"), hands=(held(),), pending=(mail(),)), store) == []


def test_an_unheard_nudge_for_a_done_prompt_stops_a_working_hand_with_no_turn_end(clone: Path):
    store = alone()
    working = row("ACME-1", "working", "busy", at=int((T - 120) * 1000))
    unended = held(turn_started=at(T - 60))
    nudge = Message(1, f"{wakes.PROMPTED}hand-ACME-1:{at(T)}", "hand-ACME-1", wakes.NUDGE, "x", at(T), None, None)
    early = reconcile(facts(store, working, hands=(unended,), pending=(nudge,), now=T + 599), store)
    assert [a for a in early if isinstance(a, Stop)] == []
    found = reconcile(facts(store, working, hands=(unended,), pending=(nudge,), now=T + 601), store)
    assert found == [Stop("hand-ACME-1", "id-ACME-1", "unheard", (1,))]
    asking = working | {"waitingFor": "permission prompt"}
    assert reconcile(facts(store, asking, hands=(unended,), pending=(nudge,), now=T + 601), store) == []


MARKED = Leave("hand-ACME-1", "s1", (reassign.marker("s1"),))


def test_a_reassigned_hand_with_mail_is_never_resumed_nor_holds_a_slot(clone: Path):
    store = alone()
    store.assign("s1", "bob")
    stopped = (row("ACME-1", "stopped"),)
    found = facts(store, *stopped, hands=(held(),), pending=(mail(),), unheard=frozenset({1}))
    assert reconcile(found, store) == [MARKED]
    assert reserved(found) == frozenset()


def test_a_reassigned_hand_is_never_restarted_for_its_mail(clone: Path):
    store = alone()
    store.assign("s1", ME)
    started(store)
    stopped = (row("ACME-1", "stopped"),)
    [restart] = reconcile(facts(store, *stopped, hands=(held(),), pending=(mail(),)), store)
    assert isinstance(restart, Resume) and restart.restart and restart.record is not None
    store.assign("s1", "bob")
    assert reconcile(facts(store, *stopped, hands=(held(),), pending=(mail(),)), store) == [MARKED]


def test_an_answered_spike_with_mail_is_never_resumed_nor_holds_a_slot(clone: Path):
    store, spike = empty_feature(), spike_hand(clone)
    stopped = spike_row(spike.ref, "stopped")
    for pending in (mail(hand=spike.name), mail(hand=spike.name, delivered=at(T + 5))):
        found = reconcile(facts(store, stopped, hands=(spike,), pending=(pending,)), store)
        assert [a.name for a in found if isinstance(a, Resume)] == [spike.name]
    spike_answered(store)
    for pending in (mail(hand=spike.name), mail(hand=spike.name, delivered=at(T + 5))):
        unheard = facts(store, stopped, hands=(spike,), pending=(pending,), unheard=frozenset({1}))
        assert reconcile(facts(store, stopped, hands=(spike,), pending=(pending,)), store) == []
        assert reconcile(unheard, store) == []
        assert reserved(unheard) == frozenset()


def test_a_spike_stopped_at_its_box_with_mail_is_never_resumed_nor_holds_a_slot(clone: Path):
    store, spike = empty_feature(), spike_hand(clone)
    stopped = spike_row(spike.ref, "stopped")
    box = {"minutes": 120, "asked_at": "2026-12-01T09:00:00Z", "boxes": 1, "stopped": True}
    for pending in (mail(hand=spike.name), mail(hand=spike.name, delivered=at(T + 5))):
        unheard = facts(
            store, stopped, hands=(spike,), pending=(pending,), unheard=frozenset({1}), boxes={spike.ref: box}
        )
        assert reconcile(facts(store, stopped, hands=(spike,), pending=(pending,), boxes={spike.ref: box}), store) == []
        assert reconcile(unheard, store) == []
        assert reserved(unheard) == frozenset()
