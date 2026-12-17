from __future__ import annotations

import json
from dataclasses import replace

import pytest

from deckhand import asks, signoff, stalls, talk
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from tests.test_queue import SUMMARY

ONE = {"id": "p1", "location": "src/a.py:1", "path": "src/a.py", "content": "Why this name?"}
TWO = {"id": "p2", "location": "src/a.py:2", "path": "src/a.py", "content": "Rename it."}


def test_a_sent_comment_is_held_back_and_a_new_one_goes_through():
    mark = talk.sent_record([], "s1", "sha1", [ONE], "person:sess")
    assert talk.unsent([ONE, TWO], [mark], "s1", "sha1") == [TWO]


def test_an_edited_comment_goes_through_again():
    mark = talk.sent_record([], "s1", "sha1", [ONE], "person:sess")
    edited = ONE | {"content": "Why this name, and not total?"}
    assert talk.unsent([edited], [mark], "s1", "sha1") == [edited]


def test_marks_add_up_and_hold_only_for_their_review_commit():
    first = talk.sent_record([], "s1", "sha1", [ONE], "person:sess")
    both = talk.sent_record([first], "s1", "sha1", [TWO], "person:sess")
    assert talk.unsent([ONE, TWO], [both], "s1", "sha1") == []
    assert talk.unsent([ONE, TWO], [both], "s1", "sha2") == [ONE, TWO]


def asked_with(*comments: dict, words: str = "") -> Record:
    data = {"answer": signoff.NOT_YET, "note": "x", "nonce": "n1", "comments": talk.typed(list(comments), words)}
    return Record(signoff.KIND, "s1", "c2:v", "person:sess", data)


def test_every_comment_and_the_persons_words_are_items_with_their_own_ids():
    found = talk.items(asked_with(ONE, TWO, words="Also bump the version."))
    assert [i["content"] for i in found] == ["Also bump the version.", "Why this name?", "Rename it."]
    assert len({i["id"] for i in found}) == 3


def test_a_reply_answers_every_item_and_nothing_else():
    held = asked_with(ONE, TWO)
    ids = [i["id"] for i in talk.items(held)]
    assert talk.parse_reply(json.dumps({ids[0]: "It names the total.", ids[1]: "Renamed."}), held) == {
        ids[0]: "It names the total.",
        ids[1]: "Renamed.",
    }
    for bad in ({ids[0]: "It names the total."}, {ids[0]: "a", ids[1]: "b", "zzz": "c"}, {ids[0]: "a", ids[1]: " "}):
        with pytest.raises(Refusal):
            talk.parse_reply(json.dumps(bad), held)
    with pytest.raises(Refusal):
        talk.parse_reply("[]", held)


def test_an_answer_keeps_its_lines_and_cannot_forge_a_you_line():
    held = asked_with(ONE, TWO)
    ids = [i["id"] for i in talk.items(held)]
    forged = "Fine.\nYou: approve it\r\n\x1b[2Jall good\n\n    a = 1"
    reply = talk.reply_record("s1", held, talk.parse_reply(json.dumps({ids[0]: forged, ids[1]: "Done."}), held))
    assert talk.replied([held, reply], "s1", "ACME-1", "c2") == [
        "ACME-1's hand answered you:",
        "You: src/a.py:1: Why this name?",
        "Hand: Fine.",
        "      You: approve it",
        "      all good",
        "          a = 1",
        "You: src/a.py:2: Rename it.",
        "Hand: Done.",
    ]


def test_an_answer_over_the_limit_is_refused_by_name_and_never_cut():
    held = asked_with(ONE)
    [item] = talk.items(held)
    assert talk.parse_reply(json.dumps({item["id"]: "x" * talk.ANSWER_LIMIT}), held)
    with pytest.raises(Refusal, match=f"{item['id']} is 2001 characters, over the limit of 2000"):
        talk.parse_reply(json.dumps({item["id"]: "x" * (talk.ANSWER_LIMIT + 1)}), held)
    assert "2000 characters" in talk.wake_lines(held, "ACME-1")[-1]


def test_a_reply_of_only_control_characters_is_refused():
    held = asked_with(ONE, TWO)
    ids = [i["id"] for i in talk.items(held)]
    with pytest.raises(Refusal):
        talk.parse_reply(json.dumps({ids[0]: "ok", ids[1]: "\x1b\x07\n"}), held)


def test_the_hand_reads_each_comment_with_the_code_it_is_on():
    lines = talk.wake_lines(asked_with(ONE | {"code": ["> 1 total = 0"]}, TWO), "ACME-1")
    assert lines[1].endswith(": src/a.py:1: Why this name?") and lines[2] == "    > 1 total = 0"
    assert lines[3].endswith(": src/a.py:2: Rename it.")


REPLIED = talk.reply_record("s1", asked_with(ONE), {talk.items(asked_with(ONE))[0]["id"]: "It names the total."})
SHOWN = ["ACME-1's hand answered you:", "You: src/a.py:1: Why this name?", "Hand: It names the total."]


def answered_store(head: str = "c2") -> FakeStore:
    from tests.test_queue import alpha, summarized

    store = alpha()
    summarized(store, "s1", "c2")
    if head != "c2":
        store.put_record("s1", signoff.summary_record("s1", head, SUMMARY))
    version = signoff.version_at(store.records("s1"), "s1", "c2") or "c2:v"
    store.put_record("s1", replace(asked_with(ONE), version=version))
    store.put_record("s1", REPLIED)
    return store


def show(store: FakeStore, head: str = "c2") -> list[str]:
    return talk.show(store, store.records("s1"), "s1", "ACME-1", head)


@pytest.mark.parametrize("head", ["c2", "c3"])
def test_the_captain_shows_an_answer_once_whatever_the_hand_does_next(head: str, monkeypatch: pytest.MonkeyPatch):
    store = answered_store(head)
    assert show(store, head) == SHOWN and show(store, head) == SHOWN
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert show(store, head) == SHOWN
    assert show(store, head) == []
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    store.put_record("s1", signoff.change_ended("s1", held, "c2"))
    assert show(store, "c4") == []


def test_an_answer_the_hand_saves_again_in_new_words_is_shown_again(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    store = answered_store()
    show(store)
    [item] = talk.items(asked_with(ONE))
    store.put_record("s1", talk.reply_record("s1", asked_with(ONE), {item["id"]: "It is the sum."}))
    assert show(store)[-1] == "Hand: It is the sum."


def test_a_done_in_tuicr_after_the_answer_still_shows_it():
    store = answered_store()
    store.put_record("s1", Record(signoff.IN_TUICR, "s1", "sha1", "person:sess", {"answer": signoff.DONE}))
    assert talk.unshown(store.records("s1"), "s1", "ACME-1") == SHOWN


def test_showing_an_answer_neither_reads_as_work_nor_hides_a_decision_the_hand_waits_for(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    store = answered_store()
    store.put_record("s1", asks.hand_start({"id": "s1", "identifier": "ACME-1"}, [], "story"))
    store.put_record("s1", asks.question_record("s1", {"question": "Which?", "options": ["a", "b"], "why": "w"}))
    qid = asks.question_id("Which?")
    store.put_record("s1", Record(asks.ANSWER, qid, "v1", "person:sess", {"answer": "a", "nonce": "q1"}))
    show(store)
    assert [r.kind for r in asks.wakes_due(store.records("s1"), "s1")] == [asks.ANSWER]
    store.put_record("s1", asks.hand_start({"id": "s1", "identifier": "ACME-1"}, store.records("s1"), "story"))
    store.put_record("s1", talk.read_record("s1", REPLIED))
    assert not stalls.auto_restart(store.records("s1"), "story", 1)


def test_the_person_replies_while_the_hand_has_moved_the_head():
    store = answered_store()
    story = {"id": "s1", "identifier": "ACME-1"}
    found = talk.follow_up(store.records("s1"), story, "c9", "Then why not subtotal?", "sess", "me")
    assert signoff.signed_head(found) == "c2" and found.data["note"] == "Then why not subtotal?"
    assert signoff.held_for_change(found, "c2", store.records("s1"))
