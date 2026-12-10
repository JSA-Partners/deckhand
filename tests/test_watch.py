from __future__ import annotations

import pytest

from deckhand import watch
from deckhand.fleet import Fleet, Session
from deckhand.records import iso
from deckhand.store.state import SLEEP_GAP
from deckhand.watch import MAIL, QUEUE, RUNNING, SPIKE, STOPPED, Seen

T = 1795000000.0


def test_a_new_top_item_rings_once():
    seen, lines = watch.captain(Seen("", True, 0, T), "k1", False, T, T + 1)
    assert lines == [QUEUE]
    seen, lines = watch.captain(seen, "k1", False, T + 1, T + 2)
    assert lines == []
    _, lines = watch.captain(seen, "k2", False, T + 2, T + 3)
    assert lines == [QUEUE]


def test_an_unchanged_top_item_never_rings_again():
    seen = Seen("k1", True, 0, T)
    for tick in range(1, 601):
        seen, lines = watch.captain(seen, "k1", False, T + tick, T + tick)
        assert lines == []


def test_a_held_queue_is_silent_and_rings_on_release():
    seen, lines = watch.captain(Seen("", True, 0, T), "k1", True, T, T + 1)
    assert lines == []
    seen, lines = watch.captain(seen, "k1", True, T + 1, T + 2)
    assert lines == []
    seen, lines = watch.captain(seen, "k1", False, T + 2, T + 3)
    assert lines == [QUEUE]
    _, lines = watch.captain(seen, "k1", False, T + 3, T + 4)
    assert lines == []


def test_an_emptied_queue_rings_again_for_the_same_item():
    seen, _ = watch.captain(Seen("k1", True, 0, T), "", False, T, T + 1)
    _, lines = watch.captain(seen, "k1", False, T + 1, T + 2)
    assert lines == [QUEUE]


def test_a_stale_heartbeat_says_stopped_once_and_running_when_it_returns():
    seen = Seen("", True, 0, T)
    seen, lines = watch.captain(seen, "", False, T, T + 31)
    assert lines == []
    seen = Seen(seen.top, seen.engine, seen.seq, T + 31)
    seen, lines = watch.captain(seen, "", False, T, T + 32)
    assert lines == [STOPPED]
    seen, lines = watch.captain(seen, "", False, T, T + 33)
    assert lines == []
    seen, lines = watch.captain(seen, "", False, T + 34, T + 34)
    assert lines == [RUNNING]
    _, lines = watch.captain(seen, "", False, T + 35, T + 35)
    assert lines == []


def test_the_first_look_at_the_engine_is_silent_either_way():
    _, lines = watch.captain(Seen("", None, 0, T), "", False, T, T + 1)
    assert lines == []
    seen, lines = watch.captain(Seen("", None, 0, T), "", False, None, T + 1)
    assert lines == []
    assert seen.engine is False


def test_a_gap_over_thirty_seconds_reports_nothing_that_call():
    seen, lines = watch.captain(Seen("", True, 0, T), "k1", False, T, T + 3600)
    assert lines == []
    assert seen == Seen("", True, 0, T + 3600)
    _, lines = watch.captain(seen, "", False, T + 3601, T + 3601)
    assert lines == []
    assert SLEEP_GAP == 30.0


def test_a_hand_rings_for_a_new_undelivered_seq_only():
    seen, lines = watch.hand(Seen("", None, 0, T), 0, T + 1)
    assert lines == []
    seen, lines = watch.hand(seen, 3, T + 2)
    assert lines == [MAIL]
    seen, lines = watch.hand(seen, 3, T + 3)
    assert lines == []
    seen, lines = watch.hand(seen, 0, T + 4)
    assert lines == []
    _, lines = watch.hand(seen, 4, T + 5)
    assert lines == [MAIL]


def captain_fleet(started: float = T - 600) -> Fleet:
    return Fleet([Session("c1", "captain", "sid-c", "/w", iso(int(started * 1000)), "idle", "busy", None)])


def test_a_live_captain_whose_watcher_is_silent_is_deaf():
    assert watch.deaf(captain_fleet(), None, T, T - 600)
    assert watch.deaf(captain_fleet(), T - 31, T, T - 600)
    assert not watch.deaf(captain_fleet(), T - 5, T, T - 600)


def test_no_captain_a_new_captain_or_a_new_engine_is_never_deaf():
    assert not watch.deaf(Fleet(), None, T, T - 600)
    assert not watch.deaf(Fleet([], "the fleet read failed"), None, T, T - 600)
    assert not watch.deaf(None, None, T, T - 600)
    assert not watch.deaf(captain_fleet(started=T - 10), None, T, T - 600)
    assert not watch.deaf(captain_fleet(), None, T, T - 10)


def test_an_item_already_on_top_rings_when_the_engine_comes_back():
    seen, lines = watch.captain(Seen("k1", None, 0, T), "k1", False, None, T + 1)
    assert lines == []
    seen, lines = watch.captain(seen, "k1", False, T + 2, T + 2)
    assert lines == [QUEUE, RUNNING]
    _, lines = watch.captain(seen, "k1", False, T + 3, T + 3)
    assert lines == []


def test_an_item_held_while_the_engine_comes_back_rings_on_release():
    seen, _ = watch.captain(Seen("k1", False, 0, T), "k1", True, T + 1, T + 1)
    _, lines = watch.captain(seen, "k1", False, T + 2, T + 2)
    assert lines == [QUEUE]


def test_an_unreadable_snapshot_neither_rings_nor_clears_the_top():
    seen, lines = watch.captain(Seen("k1", True, 0, T), None, False, T + 1, T + 1)
    assert (seen.top, lines) == ("k1", [])
    _, lines = watch.captain(seen, "k1", False, T + 2, T + 2)
    assert lines == []


def test_the_same_top_item_rings_again_when_linear_recovers():
    seen, lines = watch.captain(Seen("k1", True, 0, T), "k1", False, T + 1, T + 1, stale=True)
    assert lines == []
    seen, lines = watch.captain(seen, "k1", False, T + 2, T + 2, stale=True)
    assert lines == []
    seen, lines = watch.captain(seen, "k1", False, T + 3, T + 3)
    assert lines == [QUEUE]
    _, lines = watch.captain(seen, "k1", False, T + 4, T + 4)
    assert lines == []


def test_an_unreadable_snapshot_keeps_the_linear_error_until_a_clear_one():
    seen, _ = watch.captain(Seen("k1", True, 0, T), "k1", False, T + 1, T + 1, stale=True)
    seen, lines = watch.captain(seen, None, False, T + 2, T + 2)
    assert lines == []
    _, lines = watch.captain(seen, "k1", False, T + 3, T + 3)
    assert lines == [QUEUE]


def test_a_recovery_while_held_rings_on_release():
    seen, _ = watch.captain(Seen("k1", True, 0, T), "k1", False, T + 1, T + 1, stale=True)
    seen, lines = watch.captain(seen, "k1", True, T + 2, T + 2)
    assert lines == []
    _, lines = watch.captain(seen, "k1", False, T + 3, T + 3)
    assert lines == [QUEUE]


def test_a_flapping_linear_read_rings_once_for_one_top_item():
    seen, rung = Seen("k1", True, 0, T), []
    for n, stale in enumerate((True, False, True, False, True, False), start=1):
        seen, lines = watch.captain(seen, "k1", False, T + n, T + n, stale=stale)
        rung += lines
    assert rung == [QUEUE]
    seen, _ = watch.captain(seen, "k2", False, T + 10, T + 10, stale=True)
    _, lines = watch.captain(seen, "k2", False, T + 11, T + 11)
    assert lines == [QUEUE]


ANSWER = (("s1", SPIKE),)


def test_a_held_queue_rings_only_for_a_new_spike_item():
    seen, lines = watch.captain(Seen("k1", True, 0, T), "k1", True, T, T + 1)
    assert lines == []
    seen, lines = watch.captain(seen, "k2", True, T + 1, T + 2)
    assert lines == []
    seen, lines = watch.captain(seen, "k2", True, T + 2, T + 3, spikes=ANSWER)
    assert lines == [SPIKE]
    seen, lines = watch.captain(seen, "k2", True, T + 3, T + 4, spikes=ANSWER)
    assert lines == []
    seen, lines = watch.captain(seen, "k2", True, T + 4, T + 5, spikes=(*ANSWER, ("s2", "stuck: claude attach x")))
    assert lines == ["stuck: claude attach x"]
    _, lines = watch.captain(seen, "k2", False, T + 5, T + 6, spikes=ANSWER)
    assert lines == [QUEUE]


def test_a_release_with_the_top_unchanged_stays_silent():
    seen, _ = watch.captain(Seen("k1", True, 0, T), "k1", True, T, T + 1, spikes=ANSWER)
    _, lines = watch.captain(seen, "k1", False, T + 1, T + 2, spikes=ANSWER)
    assert lines == []


def test_a_spike_heard_before_the_hold_does_not_ring_on_hold():
    seen, lines = watch.captain(Seen("k1", True, 0, T), "k1", False, T, T + 1, spikes=ANSWER)
    assert lines == []
    _, lines = watch.captain(seen, "k1", True, T + 1, T + 2, spikes=ANSWER)
    assert lines == []


def test_a_held_spike_already_heard_stays_silent_when_the_engine_or_linear_returns():
    seen = Seen("k1", False, 0, T, spikes=("s1",))
    _, lines = watch.captain(seen, "k1", True, T + 1, T + 1, spikes=ANSWER)
    assert lines == [RUNNING]
    seen = Seen("k1", True, 0, T, stale=True, spikes=("s1",))
    _, lines = watch.captain(seen, "k1", True, T + 1, T + 1, spikes=ANSWER)
    assert lines == []


def test_an_unreadable_snapshot_while_held_keeps_the_spikes_heard():
    seen, lines = watch.captain(Seen("k1", True, 0, T, spikes=("s1",)), None, True, T + 1, T + 1)
    assert (seen.spikes, lines) == (("s1",), [])
    _, lines = watch.captain(seen, "k1", True, T + 2, T + 2, spikes=ANSWER)
    assert lines == []


SAVED = (("ACME-1@t1", watch.DRAFT),)


def test_a_held_queue_rings_once_for_each_new_draft():
    seen, lines = watch.captain(Seen("k1", True, 0, T), "k1", True, T, T + 1)
    assert lines == []
    seen, lines = watch.captain(seen, "k1", True, T + 1, T + 2, drafts=SAVED)
    assert lines == [watch.DRAFT]
    seen, lines = watch.captain(seen, "k1", True, T + 2, T + 3, drafts=SAVED)
    assert lines == []
    seen, lines = watch.captain(seen, "k1", True, T + 3, T + 4, drafts=(*SAVED, ("ACME-2@t2", watch.DRAFT)))
    assert lines == [watch.DRAFT]
    _, lines = watch.captain(seen, "k1", True, T + 4, T + 5, drafts=(("ACME-1@t9", watch.DRAFT),))
    assert lines == [watch.DRAFT]


def test_a_draft_saved_before_the_hold_does_not_ring_on_hold():
    seen, lines = watch.captain(Seen("k1", True, 0, T), "k1", False, T, T + 1, drafts=SAVED)
    assert lines == []
    _, lines = watch.captain(seen, "k1", True, T + 1, T + 2, drafts=SAVED)
    assert lines == []


def test_a_note_rings_once_even_while_held():
    note = (("half:p1", watch.HALF.format(feature="Alpha")),)
    seen, lines = watch.captain(Seen("k1", True, 0, T), "k1", True, T, T + 1, notes=note)
    assert lines == [watch.HALF.format(feature="Alpha")]
    assert seen.notes == ("half:p1",)
    seen, lines = watch.captain(seen, "k1", True, T + 1, T + 2, notes=note)
    assert lines == []
    _, lines = watch.captain(seen, "k1", False, T + 2, T + 3, notes=note + (("half:p2", "later"),))
    assert lines == ["later"]


@pytest.mark.parametrize(
    ("body", "held"),
    [
        ({"at": 1000.0}, True),
        ({"at": 1000.0 - watch.HOLD_FOR}, True),
        ({"at": 999.0 - watch.HOLD_FOR}, False),
        ({}, False),
        ({"at": True}, False),
        ({"at": "1000"}, False),
        (None, False),
    ],
)
def test_a_hold_lapses_ten_minutes_after_it_was_taken(body, held):
    assert watch.holding(body, 1000.0) is held


def test_a_claude_code_below_the_floor_rings_once_per_version_found():
    old = "Claude Code 2.1.1 is older than 2.1.333; update Claude Code"
    newer = "Claude Code 2.1.2 is older than 2.1.333; update Claude Code"
    seen, lines = watch.captain(Seen("", True, 0, T), "", False, T, T + 1, notes=watch.notes({"floor": old}))
    assert lines == [f"deckhand: no hand can start: {old}"]
    seen, lines = watch.captain(seen, "", False, T + 1, T + 2, notes=watch.notes({"floor": old}))
    assert lines == []
    _, lines = watch.captain(seen, "", False, T + 2, T + 3, notes=watch.notes({"floor": newer}))
    assert lines == [f"deckhand: no hand can start: {newer}"]
    assert watch.notes({"floor": None}) == ()


def test_an_item_fixed_outside_the_session_rings_once_per_wording():
    def read(lines: list[str]) -> dict:
        return {"items": [{"key": "k-policy", "kind": "policy", "ref": "widgets", "next": [], "lines": lines}]}

    broken = ["hooks are missing", "its stories do not start until it is fixed"]
    seen, lines = watch.captain(Seen("", True, 0, T), "", False, T, T + 1, notes=watch.notes(read(broken)))
    assert lines == ["deckhand: hooks are missing; its stories do not start until it is fixed"]
    seen, lines = watch.captain(seen, "", False, T + 1, T + 2, notes=watch.notes(read(broken)))
    assert lines == []
    _, lines = watch.captain(seen, "", False, T + 2, T + 3, notes=watch.notes(read(["hooks are stale"])))
    assert lines == ["deckhand: hooks are stale"]
    asked = {"items": [{"key": "k1", "kind": "question", "ref": "ACME-1", "next": ["decide"], "lines": ["Q"]}]}
    assert watch.notes(asked) == ()
