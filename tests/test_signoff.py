from __future__ import annotations

from dataclasses import replace

from deckhand import features, signoff
from deckhand.records import HAND, Record
from tests.test_mirror import signed
from tests.test_step_hand import ME, building


def sign_off(by: str | None) -> Record:
    data = {"answer": signoff.SIGN, "nonce": "n1"} | ({"by": by} if by is not None else {})
    return Record(signoff.KIND, "s1", "c2:digest", "person:sess", data)


def test_an_old_owners_sign_off_does_not_count():
    store = building()
    held = signed(store)
    store.assign("s1", "bob")
    feature = features.current(store, "ACME")
    assert feature is not None
    assert signoff.signed(feature.records["s1"], "s1") is None
    assert signoff.standing(feature.records["s1"], "s1", "c2") == "the person has not signed off"
    store.assign("s1", ME)
    feature = features.current(store, "ACME")
    assert feature is not None and signoff.signed(feature.records["s1"], "s1") == held


def test_by_owner_keeps_the_owners_and_an_unsigned_by_and_drops_only_sign_offs():
    second = Record(signoff.SECOND, "s1", "c2:digest:n1", "person:sess", {"answer": signoff.SIGN, "by": "bob"})
    records = [sign_off("ann"), sign_off(None), second]
    assert signoff.by_owner(records, "bob") == [sign_off(None), second]
    assert signoff.by_owner(records, "ann") == records


def not_yet(note: str = "Use a matrix job", version: str = "c2:digest1", author: str = "person:s") -> Record:
    return Record(signoff.KIND, "s1", version, author, {"answer": signoff.NOT_YET, "note": note})


def test_a_change_asked_holds_its_head_through_a_new_summary_and_lifts_on_a_new_head():
    assert signoff.held_for_change(not_yet(version="c2:digest1"), "c2")
    assert signoff.held_for_change(not_yet(version="c2:digest2"), "c2")
    assert not signoff.held_for_change(not_yet(), "c3")


def test_only_a_persons_not_yet_with_words_holds_sign_off():
    assert not signoff.held_for_change(not_yet(note=""), "c2")
    assert not signoff.held_for_change(not_yet(author="agent:signoff"), "c2")
    assert not signoff.held_for_change(None, "c2")


def test_a_change_lifts_at_its_head_once_its_hand_stops_there():
    asked = replace(not_yet(), data=not_yet().data | {"nonce": "n1"})
    ended = signoff.change_ended("s1", asked, "c2")
    assert (ended.kind, ended.subject, ended.version) == (signoff.CHANGE_ENDED, "s1", "n1")
    assert signoff.held_for_change(asked, "c2", [asked])
    assert not signoff.held_for_change(asked, "c2", [asked, ended])
    assert signoff.lifted([asked, ended], asked)


def test_the_review_commit_is_found_only_by_its_sha():
    built = Record(signoff.TUICR, "s1", "c2", "agent:signoff", {"head": "c2", "sha": "r1"})
    assert signoff.built_for([built], "s1", "r1") == {"head": "c2", "sha": "r1"}
    assert signoff.built_for([built], "s1", "r2") is None


def test_standing_says_an_answered_hand_still_at_work_holds_the_sign_off():
    asked = replace(not_yet(), data=not_yet().data | {"nonce": "n1"})
    reply = Record(signoff.REPLY, "s1", "n1", HAND, {"answers": {}})
    waits = "the hand has the person's words to answer"
    assert signoff.standing([asked], "s1", "c2") == waits
    assert signoff.standing([asked, reply], "s1", "c2") == signoff.AT_WORK
    assert signoff.standing([asked, reply], "s1", "c3") == signoff.AT_WORK
