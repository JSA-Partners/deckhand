from __future__ import annotations

from dataclasses import replace

from deckhand import asks, fleet, queue, wakes
from deckhand import idle as idle_module
from deckhand.idle import IDLE_AFTER, WORKING_IDLE_AFTER, idle, nudged, unstarted
from deckhand.records import iso
from deckhand.store.state import HandRow, Message
from tests.shell import Shell, row

T = 1795000000.0
NAME = "hand-ACME-1"


def at(seconds: float) -> str:
    return iso(int(seconds * 1000))


def hand(turn_ended: float | None = T, turn_started: float | None = None) -> HandRow:
    ended = at(turn_ended) if turn_ended is not None else None
    started = at(turn_started) if turn_started is not None else None
    return HandRow(NAME, "ACME-1", "s1", queue.STORY_HAND, "/w", at(0), "id-ACME-1", "sid-ACME-1", ended, 0, started)


def blocked(**changes: object) -> dict:
    return row("ACME-1", "blocked", "idle") | changes


def retrying() -> dict:
    return row("ACME-1", "blocked", "busy")


def found(*sessions: dict, row_: HandRow | None = None, pending: tuple[Message, ...] = (), **when: float):
    read = fleet.sessions(Shell(*sessions))
    now, woke = when.get("now", T + IDLE_AFTER + 1), when.get("woke", 0.0)
    return idle(read, {NAME: row_ or hand()}, list(pending), now, woke)


def message(kind: str) -> Message:
    return Message(1, f"{kind}:1", NAME, kind, "body", at(T), None, None)


def test_a_blocked_hand_with_no_prompt_two_minutes_past_its_turn_end_is_idle() -> None:
    assert found(blocked()) == {NAME}


def test_not_idle_before_two_minutes_or_without_a_turn_end() -> None:
    assert found(blocked(), now=T + IDLE_AFTER) == frozenset()
    assert found(blocked(), row_=hand(None)) == frozenset()


def test_a_working_stopped_or_prompting_hand_is_not_idle() -> None:
    for session in (
        row("ACME-1", "working", "busy"),
        row("ACME-1", "stopped"),
        blocked(waitingFor="permission prompt"),
    ):
        assert found(session) == frozenset()


def test_a_story_hand_reported_working_after_a_turn_end_is_not_idle() -> None:
    assert found(row("ACME-1", "working", "busy", at=int((T - 30) * 1000))) == frozenset()


def test_mail_waiting_ends_idleness_but_its_own_nudge_does_not() -> None:
    assert found(blocked(), pending=(message(asks.ANSWER),)) == frozenset()
    assert found(blocked(), pending=(message(wakes.NUDGE),)) == {NAME}


def test_the_idle_clock_restarts_on_a_wake_from_sleep() -> None:
    assert found(blocked(), woke=T + 100, now=T + 150) == frozenset()


def test_a_failed_fleet_read_finds_no_idle_hand() -> None:
    assert idle(fleet.sessions(Shell(fleet_fails=True)), {NAME: hand()}, [], T + 600, 0.0) == frozenset()


def test_a_hand_is_nudged_while_its_nudge_is_unheard_inside_the_window() -> None:
    nudge = message(wakes.NUDGE)
    assert nudged([nudge], T + IDLE_AFTER, 0.0) == {NAME}
    assert nudged([nudge], T + IDLE_AFTER + 1, 0.0) == frozenset()
    assert nudged([message(asks.ANSWER)], T + 1, 0.0) == frozenset()
    assert nudged([Message(1, "k", NAME, wakes.NUDGE, "b", at(T), at(T + 5), None)], T + 10, 0.0) == frozenset()


def working() -> dict:
    return row("ACME-1", "working", "busy")


def test_a_turn_started_after_it_ended_keeps_the_hand_working() -> None:
    started = hand(turn_ended=T, turn_started=T + 5)
    assert not idle_module.ended(started)
    for now in (T + IDLE_AFTER + 1, T + 601, T + 86400):
        assert found(working(), row_=started, now=now) == frozenset()


def test_a_working_hand_whose_turn_ended_ten_minutes_ago_is_idle() -> None:
    ended = hand(turn_ended=T, turn_started=T - 60)
    assert idle_module.ended(ended)
    assert found(working(), row_=ended, now=T + 601) == {NAME}
    assert found(working(), row_=ended, now=T + 599) == frozenset()
    assert found(working(), row_=hand(turn_started=None), now=T + 601) == {NAME}
    assert found(working(), row_=ended, now=T + 700, woke=T + 200) == frozenset()


def test_a_blocked_hand_keeps_the_two_minute_rule() -> None:
    ended = hand(turn_ended=T, turn_started=T - 60)
    assert found(blocked(), row_=ended, now=T + IDLE_AFTER + 1) == {NAME}
    assert found(blocked(), row_=ended, now=T + IDLE_AFTER) == frozenset()


def test_a_hand_retrying_in_a_turn_with_no_start_stamp_gets_the_working_window() -> None:
    unstamped = hand(turn_ended=T, turn_started=T - 60)
    assert found(retrying(), row_=unstamped, now=T + WORKING_IDLE_AFTER) == frozenset()
    assert found(retrying(), row_=unstamped, now=T + WORKING_IDLE_AFTER + 1) == {NAME}


def test_a_done_session_with_an_ended_turn_is_idle_after_two_minutes() -> None:
    done = row("ACME-1", "done", "idle")
    assert found(done, now=T + IDLE_AFTER + 1) == {NAME}
    assert found(done, now=T + IDLE_AFTER) == frozenset()


def unstarted_of(session: dict, row_: HandRow, now: float, woke: float = 0.0) -> dict[str, str]:
    return unstarted(fleet.sessions(Shell(session), lambda: now).sessions, {NAME: row_}, now, woke)


def test_a_working_hand_with_no_turn_since_its_launch_is_unstarted_after_the_working_window() -> None:
    fresh = hand(turn_ended=None)
    assert unstarted_of(working(), fresh, T + WORKING_IDLE_AFTER + 1) == {NAME: "id-ACME-1"}
    assert unstarted_of(working(), fresh, T + WORKING_IDLE_AFTER) == {}
    assert unstarted_of(working(), fresh, T + 700, woke=T + 200) == {}


def test_only_a_turn_stamp_since_the_launch_says_the_first_turn_started() -> None:
    assert unstarted_of(working(), hand(turn_ended=None, turn_started=T + 5), T + 86400) == {}
    assert unstarted_of(working(), hand(turn_ended=T + 5), T + 86400) == {}
    earlier = hand(turn_ended=T - 60, turn_started=T - 90)
    assert unstarted_of(working(), earlier, T + WORKING_IDLE_AFTER + 1) == {NAME: "id-ACME-1"}


def test_a_resume_restarts_the_first_turn_clock() -> None:
    resumed = replace(hand(turn_ended=T - 60, turn_started=T - 90), resumed=at(T + 300))
    assert unstarted_of(working(), resumed, T + 300 + WORKING_IDLE_AFTER) == {}
    assert unstarted_of(working(), resumed, T + 300 + WORKING_IDLE_AFTER + 1) == {NAME: "id-ACME-1"}


def test_a_session_that_never_attached_is_unstarted_once_its_launch_grace_ends() -> None:
    silent, fresh = row("ACME-1", "working"), hand(turn_ended=None)
    assert unstarted_of(silent, fresh, T + fleet.LAUNCH_GRACE) == {NAME: "id-ACME-1"}
    assert unstarted_of(silent, fresh, T + fleet.LAUNCH_GRACE - 1) == {}


def test_a_stopped_prompting_or_unrecorded_session_is_never_unstarted() -> None:
    fresh, late = hand(turn_ended=None), T + 86400
    other = row("ACME-1", "working", "busy") | {"id": "id-other"}
    unadopted = row("ACME-1", "working", "busy") | {"sessionId": "sid-other"}
    prompting = row("ACME-1", "working", "busy") | {"waitingFor": "permission prompt"}
    for session in (row("ACME-1", "stopped"), prompting, other, unadopted):
        assert unstarted_of(session, fresh, late) == {}


def test_an_unstarted_hand_whose_restart_is_spent_reads_idle_so_the_person_is_asked() -> None:
    spent = replace(hand(turn_ended=None), restarts=1)
    assert found(working(), row_=spent, now=T + WORKING_IDLE_AFTER + 1) == {NAME}
    assert found(working(), row_=hand(turn_ended=None), now=T + WORKING_IDLE_AFTER + 1) == frozenset()
    assert found(working(), row_=spent, now=T + WORKING_IDLE_AFTER) == frozenset()


def test_a_session_with_no_status_after_a_wake_waits_out_the_launch_grace() -> None:
    silent, fresh = row("ACME-1", "working"), hand(turn_ended=None)
    assert unstarted_of(silent, fresh, T + 300, woke=T + 300 - fleet.LAUNCH_GRACE + 1) == {}
    assert unstarted_of(silent, fresh, T + 300, woke=T + 300 - fleet.LAUNCH_GRACE) == {NAME: "id-ACME-1"}


def test_a_hand_retrying_mid_turn_is_not_idle() -> None:
    assert found(retrying(), row_=hand(T - 300, T - 60), now=T + IDLE_AFTER + 1) == frozenset()
    assert found(blocked(), row_=hand(T - 300, T - 60), now=T + IDLE_AFTER + 1) == {NAME}
