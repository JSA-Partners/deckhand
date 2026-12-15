from __future__ import annotations

from deckhand import review, signoff, talk, wakes
from deckhand.records import Record
from deckhand.store.state import Message
from tests.test_review import done, id_of, person, raw

STORY = {"id": "s1", "identifier": "ACME-1", "title": "Checkout"}
OPEN = raw(path="cart.py", line=12, summary="The total skips tax.", fix="Add the tax line.")
FIXED = raw(path="cart.py", line=30, summary="A stale cache.", fix="Clear it.")


def not_yet(**extra: str) -> Record:
    return Record(signoff.KIND, "s1:n1", "c2", "person:pat", {"answer": "Not yet"} | extra)


def accepted_two_fixed_one() -> list[Record]:
    carried = (id_of(OPEN, "branch"), id_of(FIXED, "branch"))
    records = [done(1, "h1", OPEN, FIXED, stage="branch"), done(2, "h2", OPEN, stage="branch", carried=carried)]
    return [*records, person(id_of(OPEN, "branch")), person(id_of(FIXED, "branch"))]


def test_a_not_yet_body_carries_each_accepted_finding_with_its_fix():
    assert wakes.body(STORY, [not_yet()], accepted_two_fixed_one()).splitlines() == [
        "The person decided sign-off: Not yet",
        "Accepted findings still to fix:",
        "- P2 correctness cart.py:12 The total skips tax. Fix: Add the tax line.",
    ]


def test_a_bare_not_yet_body_still_says_what_to_do():
    assert wakes.body(STORY, [not_yet()], []).splitlines() == [
        "The person decided sign-off: Not yet",
        "Carry on from the first step the contexts show undone.",
    ]


def test_a_sign_off_note_reaches_the_hand_as_items_to_answer_or_change():
    note = not_yet(note="Tax first.")
    [item] = talk.items(note)
    assert wakes.body(STORY, [note], []).splitlines() == [
        "The person decided sign-off: Not yet",
        talk.ITEMS,
        f"- {item['id']}: Tax first.",
        talk.ANSWER_RULE.format(ref="ACME-1"),
    ]


def test_a_finding_body_carries_the_finding_line_and_its_fix():
    records = [done(1, "h1", OPEN, stage="branch")]
    decision = Record(review.DECISION, id_of(OPEN, "branch"), "h1", "person:pat", {"answer": review.DECLINE})
    assert wakes.body(STORY, [decision], records).splitlines() == [
        "The person decided finding: Decline",
        "P2 correctness cart.py:12 The total skips tax.",
        "Fix: Add the tax line.",
    ]


def test_nudge_and_sync_bodies():
    assert wakes.nudge_body() == "Carry on from the first step the contexts show undone."
    assert wakes.sync_body({"identifier": "ACME-2"}) == "ACME-2 merged. Bring main in before your next commit."


def message(seq: int, body: str, hand: str = "hand-ACME-1") -> Message:
    return Message(seq, f"k{seq}", hand, wakes.NUDGE, body, "2026-11-23T10:00:00.000Z", None, None)


def test_prompt_orders_bodies_by_seq_and_ends_with_the_ack_command():
    text = wakes.prompt([message(5, "second"), message(2, "first")])
    assert text == "first\n\nsecond\n\nThen acknowledge with: deckhand mail apply ACME-1 ack 5"


def test_a_spike_prompt_acks_by_the_spike_key():
    text = wakes.prompt([message(3, "answered", "spike-a1b2c3d4e5f6")])
    assert text.splitlines()[-1] == "Then acknowledge with: deckhand mail apply a1b2c3d4e5f6 ack 3"


def test_two_decisions_are_named_in_turn_with_one_closing():
    first, other = not_yet(note="Tax first."), not_yet(note="Then docs.")
    rule = talk.ANSWER_RULE.format(ref="ACME-1")
    [one], [two] = talk.items(first), talk.items(other)
    assert wakes.body(STORY, [first, other], []).splitlines() == [
        "The person decided sign-off: Not yet",
        talk.ITEMS,
        f"- {one['id']}: Tax first.",
        rule,
        "The person decided sign-off: Not yet",
        talk.ITEMS,
        f"- {two['id']}: Then docs.",
        rule,
    ]
