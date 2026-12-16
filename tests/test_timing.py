from __future__ import annotations

from deckhand import learning, timing
from deckhand.answers import Answer
from deckhand.decisions import Pending
from deckhand.store.fake import FakeStore


def pending(kind: str = "cut", options: list[str] | None = None) -> Pending:
    shown = options or ["Cut", "Reshape"]
    return Pending(
        "n1",
        kind,
        "p1",
        "v1",
        [],
        "Cut or reshape Orders?",
        shown,
        ["", ""],
        shown_at="t0",
    )


def test_a_project_answer_is_timed_under_its_project_with_the_answer_shown():
    store = FakeStore()
    timing.record(store, pending(), Answer("n1", "q", "Reshape", 1.5, "sess"), True, "viewer-1", "ACME")
    [held] = store.records(learning.QUEUE_TIME)
    assert (held.subject, held.version, held.author) == ("n1", "v1", "person:sess")
    assert held.data["project"] == "p1" and held.data["answer"] == "Reshape" and held.data["recorded"]


def test_an_answer_off_the_options_is_timed_as_own_words():
    store = FakeStore()
    timing.record(store, pending(), Answer("n1", "q", "make it ten days", 1.5), False, "viewer-1", "ACME")
    [held] = store.records(learning.QUEUE_TIME)
    assert held.data["answer"] == learning.OWN_WORDS and not held.data["recorded"]
