from __future__ import annotations

import pytest

from deckhand import chores, close, decisions, dialogs, questions, review, tiers


def test_built_question_carries_its_header_and_no_recommended_option():
    q = questions.build("scope", "ACME-1", "Which scope?", ["Narrow", "Wide"], None, "Scope")
    assert q.header == "Scope" and len(q.nonce) == 8
    shaped = questions.as_tool_input(q)
    (item,) = shaped["questions"]
    assert item["question"] == "Which scope?"
    assert item["header"] == q.header
    assert item["multiSelect"] is False
    assert [o["label"] for o in item["options"]] == ["Narrow", "Wide"]
    assert [o["description"] for o in item["options"]] == ["", ""]
    described = questions.as_tool_input(questions.build("scope", "ACME-1", "Q?", ["A", "B"], ["one", "two"], "Scope"))
    assert [o["description"] for o in described["questions"][0]["options"]] == ["one", "two"]
    assert "recommended" not in str(shaped).lower()


def test_nonces_differ_between_questions():
    a = questions.build("scope", "ACME-1", "Q?", ["A", "B"], None, "Scope")
    b = questions.build("scope", "ACME-1", "Q?", ["A", "B"], None, "Scope")
    assert a.nonce != b.nonce


@pytest.mark.parametrize("count", [0, 1, 5, 6])
def test_build_refuses_option_counts_the_dialog_cannot_show(count: int):
    with pytest.raises(ValueError, match="2 to 4 options"):
        questions.build("scope", "ACME-1", "Q?", [f"Option {n}" for n in range(count)], None, "Scope")


@pytest.mark.parametrize("kind", dialogs.KINDS)
def test_every_decision_kind_fits_the_question_dialog(kind: str):
    pin = decisions.Pin("Checkout", "v1", ["s1"], label="Checkout", story_labels=["ACME-1"], options=["Yes", "No"])
    shaped = questions.as_tool_input(decisions.make_question(kind, pin))
    assert 1 <= len(shaped["questions"]) <= 4
    for item in shaped["questions"]:
        assert 2 <= len(item["options"]) <= 4
        assert len(item["header"]) <= 12


def test_a_question_has_a_readable_header_and_no_hash():
    shown = decisions.Pin("s1", "v1", ["s1"], "head c2", "ACME-2", ["ACME-2"])
    q = decisions.make_question("tuicr", shown)
    assert q.header == "tuicr" and "[" not in q.text and "dh " not in q.header


@pytest.mark.parametrize("kind", dialogs.KINDS)
def test_every_kind_has_a_readable_header_chip(kind: str):
    assert 1 <= len(dialogs.HEADERS[kind]) <= 12


def test_the_recommended_option_is_first_and_marked():
    q = questions.build(
        "finding",
        "f1",
        "Fix x in api a.go:3?",
        ["Fix it", "Leave it"],
        ["the hand fixes it", "it stays unfixed"],
        "Finding",
        "Leave it",
        "out of scope",
    )
    assert q.options == ["Leave it (Recommended)", "Fix it"]
    assert q.descriptions == ("out of scope", "the hand fixes it")


def test_a_recommended_option_that_is_not_offered_refuses():
    with pytest.raises(ValueError, match="Maybe"):
        questions.build("finding", "f1", "Q?", ["Fix it", "Leave it"], None, "Finding", "Maybe", "why")


def test_recorded_maps_a_shown_label_to_its_value():
    assert dialogs.recorded("finding", "Leave it (Recommended)") == review.DECLINE
    assert dialogs.recorded("finding", "Fix it") == review.ACCEPT
    assert dialogs.recorded("lean", "Prove in Lean") == tiers.LEAN_ANSWER
    assert dialogs.recorded("after-merge", "Make a story") == chores.MAKE_STORY
    assert dialogs.recorded(close.OFFER, "Make a story") == chores.MAKE_STORY


def test_recorded_keeps_any_other_label_as_shown():
    assert dialogs.recorded("tuicr", "Done (Recommended)") == "Done"
    assert dialogs.recorded("finding", "Accept, plannable") == "Accept, plannable"
