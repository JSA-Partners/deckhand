from __future__ import annotations

from deckhand import review, review_facts

ITEM = {"id": "f1", "severity": "P3", "lens": "style", "path": "a.py", "line": 1, "summary": "A typo."}


def facts(**over: object) -> dict:
    found = {"subject": "ACME-1", "stage": "branch", "target_hash": "t1", "stop": None, "round": 2, "scoped": True}
    found |= {"lenses": [], "target": None, "spec": None, "carried": [], "note": "", "diff": None, "last_round": None}
    return found | over


def test_a_decline_names_who_declined():
    assert review_facts.status(ITEM, {"f1"}, set(), set(), {"f1"}) == "declined by the agent"
    assert review_facts.status(ITEM, {"f1"}, set(), set(), set()) == "declined by the person"
    assert review_facts.status(ITEM, set(), set(), {"f1"}, {"f1"}) == "accepted"


def test_an_accept_left_unfixed_is_left_for_sign_off():
    assert review_facts.status(ITEM, set(), set(), {"f1"}, {"f1"}, {"f1"}) == "accepted, left for sign-off"


def test_a_due_round_prints_the_settle_shape_and_a_stop_does_not():
    due = review_facts.lines(facts())
    assert "confidence adds, on each finding whose same_as is null:" in due
    assert any(line.startswith("- title: at most 40 characters") for line in due)
    stopped = review_facts.lines(facts(stop="settled"))
    assert stopped[0] == f"review ACME-1 branch: stop, settled: {review_facts.STOPS['settled']}"
    assert not any("confidence adds" in line for line in stopped)


def test_the_cap_stop_counts_the_rounds_from_the_cap():
    assert review_facts.STOPS["cap"].startswith(f"{review.CAP} rounds left a P1 open")
