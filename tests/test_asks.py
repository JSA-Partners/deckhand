from __future__ import annotations

import json
from dataclasses import replace

import pytest

from deckhand import asks, review
from deckhand.records import Record, content_hash
from deckhand.step import Refusal


def question(**over: object) -> str:
    return json.dumps({"question": "Which queue?", "options": ["Redis", "SQS"], "why": "Both fit."} | over)


def stamped(kind: str, at: str, author: str, subject: str = "x") -> Record:
    return Record(kind, subject, "v1", author, {}, at=at)


def test_question_id_is_the_first_twelve_hex_of_the_question_hash():
    found = asks.parse_question(question())
    assert asks.question_id(found["question"]) == asks.question_id("Which queue?")
    assert len(asks.question_id("Which queue?")) == 12
    assert asks.question_id("Which queue?") == content_hash("Which queue?")[:12]
    assert asks.question_id("Which queue?") != asks.question_id("Which store?")


@pytest.mark.parametrize(
    "over,match",
    [
        ({"options": ["a", "b", "c", "d", "e"]}, "2 to 4 options"),
        ({"options": ["a"]}, "2 to 4 options"),
        ({"options": ["a", " "]}, "empty option"),
        ({"options": ["a", "A "]}, "duplicate option"),
        ({"question": " "}, "question must be"),
        ({"why": 3}, "why must be"),
    ],
)
def test_parse_question_refuses(over: dict, match: str):
    with pytest.raises(Refusal, match=match):
        asks.parse_question(question(**over))


def test_parse_question_refuses_what_is_not_the_shape():
    for text in ("not json", "[]", json.dumps({"question": "q", "options": ["a", "b"], "why": "w", "extra": 1})):
        with pytest.raises(Refusal):
            asks.parse_question(text)


def test_wake_due_after_decision_until_hand_writes():
    start = stamped("hand-start", "2026-11-19T10:00:00.000Z", "agent:hand")
    ask = stamped("hand-question", "2026-11-19T10:05:00.000Z", "agent:hand", "s1:abc")
    assert asks.wake_due([start, ask], "s1") is None
    answer = stamped("question", "2026-11-19T10:10:00.000Z", "person:s1", "abc")
    assert asks.wake_due([start, ask, answer], "s1") == answer
    round = Record("review-round", "s1:branch:1", "r1", "agent:review", {"findings": [{"id": "f1"}]})
    proposed = asks.proposal_record("f1", "r1", "noise")
    later = stamped("finding", "2026-11-19T10:20:00.000Z", "person:s1", "f1")
    held = [start, round, proposed, ask, answer, later]
    assert asks.wake_due(held, "s1") == later
    woke = stamped("wake", "2026-11-19T10:30:00.000Z", "agent:captain")
    assert asks.wake_due([*held, woke], "s1") is None
    wrote = stamped("review-round", "2026-11-19T10:40:00.000Z", "agent:review")
    newer = stamped("sign-off", "2026-11-19T10:50:00.000Z", "person:s1", "s1")
    assert asks.wake_due([*held, woke, wrote, newer], "s1") == newer


def test_a_wake_after_the_last_sign_off_leaves_nothing_due():
    start = stamped("hand-start", "2026-11-19T18:00:00.000Z", "agent:hand")
    answer = stamped("question", "2026-11-19T18:05:00.000Z", "person:s1", "abc")
    wake1 = stamped("wake", "2026-11-19T18:06:00.000Z", "agent:captain")
    cap = stamped("review-cap", "2026-11-19T18:10:00.000Z", "person:s1", "s1:plan:3")
    wake2 = stamped("wake", "2026-11-19T18:11:00.000Z", "agent:captain")
    finding = stamped("finding", "2026-11-19T18:15:00.000Z", "person:s1", "f1")
    cap2 = stamped("review-cap", "2026-11-19T18:16:00.000Z", "person:s1", "s1:branch:3")
    wake3 = stamped("wake", "2026-11-19T18:17:00.000Z", "agent:captain")
    sign = stamped("sign-off", "2026-11-19T18:20:00.000Z", "person:s1", "s1")
    wake4 = stamped("wake", "2026-11-19T18:21:00.000Z", "agent:captain")
    held = [start, answer, wake1, cap, wake2, finding, cap2, wake3, sign]
    assert asks.wake_due(held, "s1") == sign
    assert asks.wake_due([*held, wake4], "s1") is None


def test_a_cap_answer_at_any_round_wakes_the_hand():
    start = stamped("hand-start", "2026-11-19T18:00:00.000Z", "agent:hand")
    for subject in ("s1:plan:3", "s1:branch:6"):
        cap = stamped("review-cap", "2026-11-19T18:10:00.000Z", "person:s1", subject)
        assert asks.wake_due([start, cap], "s1") == cap
    other = stamped("review-cap", "2026-11-19T18:10:00.000Z", "person:s1", "s2:plan:3")
    assert asks.wake_due([start, other], "s1") is None


def test_wake_due_ignores_stories_without_a_hand_and_decisions_a_hand_does_not_wait_on():
    lean = stamped("lean", "2026-11-19T10:10:00.000Z", "person:s1", "s1")
    assert asks.wake_due([lean], "s1") is None
    assert asks.wake_due([stamped("question", "2026-11-19T10:10:00.000Z", "person:s1")], "s1") is None
    start = stamped("hand-start", "2026-11-19T10:00:00.000Z", "agent:hand")
    contract = stamped("feature-approval", "2026-11-19T10:11:00.000Z", "person:s1", "s1")
    assert asks.wake_due([start, lean, contract], "s1") is None
    edit = stamped("config-edit-request", "2026-11-19T10:12:00.000Z", "agent:hand")
    assert asks.wake_due([start, lean, edit], "s1") is None


def test_wake_due_only_for_a_decision_this_story_s_hand_waits_on():
    start = stamped("hand-start", "2026-11-19T10:00:00.000Z", "agent:hand", "s1")
    feature_round = Record("review-round", "p1:feature:1", "r1", "agent:review", {"findings": [{"id": "f1"}]})
    story_round = Record("review-round", "s1:plan:1", "r2", "agent:review", {"findings": [{"id": "f2"}]})
    rounds = [start, feature_round, story_round]
    on_feature = stamped("finding", "2026-11-19T10:10:00.000Z", "person:s1", "f1")
    assert asks.wake_due([*rounds, on_feature], "s1") is None
    on_story = stamped("finding", "2026-11-19T10:10:00.000Z", "person:s1", "f2")
    assert asks.wake_due([*rounds, on_story], "s1") is None
    proposed = asks.proposal_record("f2", "r2", "noise")
    assert asks.wake_due([*rounds, proposed, on_story], "s1") == on_story
    unasked = stamped("question", "2026-11-19T10:10:00.000Z", "person:s1", "abc")
    assert asks.wake_due([start, unasked], "s1") is None
    elsewhere = stamped("sign-off", "2026-11-19T10:10:00.000Z", "person:s1", "s2")
    assert asks.wake_due([start, elsewhere], "s1") is None


def test_a_proposal_on_a_p1_waived_at_the_cap_is_no_longer_open():
    p1 = review.parse_findings(
        json.dumps(
            [
                {
                    "lens": "correctness",
                    "severity": "P1",
                    "path": "a.py",
                    "line": 1,
                    "summary": "Late.",
                    "fix": "f",
                    "evidence": "e",
                    "confidence": 0.9,
                    "changes_delivery": True,
                }
            ]
        )
    )
    rounds = [
        review.round_record("s1", "branch", review.RoundPlan(n, n > 1, ""), f"h{n}", p1, f"c{n}") for n in (1, 2, 3)
    ]
    finding = rounds[0].data["findings"][0]["id"]
    proposal = asks.proposal_record(finding, "h1", "out of scope")
    proceed = Record(
        review.CAP_DECISION,
        review.cap_subject(rounds[-1]),
        review.cap_version(rounds[-1]),
        "person:pat",
        {"answer": review.PROCEED},
    )
    assert asks.open_proposals([*rounds, proposal]) == [proposal]
    assert asks.open_proposals([*rounds, proposal, proceed]) == []


def test_open_proposals_are_those_without_a_person_decision():
    proposals = [asks.proposal_record("f1", "v1", "noise"), asks.proposal_record("f2", "v1", "noise")]
    decision = Record("finding", "f1", "v1", "person:s1", {"answer": "Accept"})
    assert [r.subject for r in asks.open_proposals([*proposals, decision])] == ["f2"]


def test_a_proposal_holds_its_answer_and_defaults_to_decline():
    accept = asks.proposal_record("f1", "v1", "in scope", "Accept")
    assert (accept.kind, accept.data) == ("decline-proposal", {"reason": "in scope", "answer": "Accept"})
    assert asks.proposal_record("f1", "v1", "noise").data["answer"] == "Decline"
    legacy = Record(asks.PROPOSAL, "f2", "v1", "agent:review", {"reason": "old"})
    assert asks.proposed_answer(legacy) == "Decline"


def test_proposed_is_the_newest_open_proposal_for_a_finding():
    first = asks.proposal_record("f1", "v1", "noise")
    second = asks.proposal_record("f1", "v1", "in scope", "Accept")
    other = asks.proposal_record("f2", "v1", "noise")
    assert asks.proposed([first, second, other], "f1") == second
    assert asks.proposed([first, second, other], "f3") is None
    decision = Record("finding", "f1", "v1", "person:s1", {"answer": "Accept"})
    assert asks.proposed([first, second, decision], "f1") is None
    assert asks.open_proposals([first, second, other]) == [second, other]


def test_wakes_due_lists_every_decision_oldest_first_and_wake_due_is_the_newest():
    start = stamped("hand-start", "2026-11-19T10:00:00.000Z", "agent:hand")
    first = stamped("sign-off", "2026-11-19T10:10:00.000Z", "person:s1", "s1")
    second = stamped("second-sign-off", "2026-11-19T10:20:00.000Z", "person:s1", "s1")
    assert asks.wakes_due([start, second, first], "s1") == [first, second]
    assert asks.wake_due([start, first, second], "s1") == second
    woke = stamped("wake", "2026-11-19T10:30:00.000Z", "agent:captain")
    assert asks.wakes_due([start, first, second, woke], "s1") == []


def test_a_not_yet_the_person_decided_over_never_wakes_a_hand():
    start = stamped("hand-start", "2026-11-19T10:00:00.000Z", "agent:hand")
    asked = stamped("sign-off", "2026-11-19T10:10:00.000Z", "person:s1", "s1")
    asked = replace(asked, data={"answer": "Not yet", "note": "Why?"})
    signed = replace(stamped("sign-off", "2026-11-19T10:20:00.000Z", "person:s1", "s1"), data={"answer": "Sign off"})
    merge = stamped("merge", "2026-11-19T10:30:00.000Z", "agent:merge", "s1")
    assert asks.wakes_due([start, asked, signed], "s1") == [signed]
    assert asks.wakes_due([start, asked, signed, merge], "s1") == []


@pytest.mark.parametrize("kind", ["sign-off", "second-sign-off"])
def test_a_not_yet_still_wakes_a_hand_that_wrote_another_record_after_it(kind: str):
    start = stamped("hand-start", "2026-11-19T10:00:00.000Z", "agent:hand")
    asked = stamped(kind, "2026-11-19T10:10:00.000Z", "person:s1", "s1")
    asked = replace(asked, data={"answer": "Not yet", "note": "Why?"})
    checks = stamped("checks", "2026-11-19T10:20:00.000Z", "agent:checks", "s1")
    assert asks.wakes_due([start, asked, checks], "s1") == [asked]
    woke = stamped("wake", "2026-11-19T10:30:00.000Z", "agent:hand")
    assert asks.wakes_due([start, asked, checks, woke], "s1") == []


@pytest.mark.parametrize("kind", sorted(asks.TALK))
@pytest.mark.parametrize(("decided", "data"), [("sign-off", {"answer": "Not yet", "note": "Why?"}), ("review-cap", {})])
def test_talk_between_a_hand_and_the_captain_never_swallows_the_persons_answer(kind: str, decided: str, data: dict):
    start = stamped("hand-start", "2026-11-19T10:00:00.000Z", "agent:hand")
    subject = "s1" if decided == "sign-off" else "s1:branch:3"
    answer = replace(stamped(decided, "2026-11-19T10:10:00.000Z", "person:s1", subject), data=data)
    said = stamped(kind, "2026-11-19T10:20:00.000Z", "agent:hand", "s1:x")
    assert asks.wakes_due([start, answer, said], "s1") == [answer]


@pytest.mark.parametrize("kind", ["sign-off", "second-sign-off"])
def test_a_not_yet_wakes_the_hand_only_with_the_persons_words(kind: str):
    start = stamped("hand-start", "2026-11-19T18:00:00.000Z", "agent:hand")
    bare = Record(kind, "s1", "v1", "person:s1", {"answer": "Not yet"}, at="2026-11-19T18:10:00.000Z")
    assert asks.wake_due([start, bare], "s1") is None
    worded = Record(kind, "s1", "v1", "person:s1", {"answer": "Not yet", "note": "Add a test."}, at=bare.at)
    assert asks.wake_due([start, worded], "s1") == worded


def test_a_hand_question_over_64_characters_is_refused_naming_its_length():
    long = "Should the order queue drop a message after five failed retries now?"
    assert len(long) == 68
    with pytest.raises(Refusal) as refusal:
        asks.parse_question(question(question=long))
    assert str(refusal.value) == f"the question is 68 characters; at most {asks.QUESTION_LIMIT}"


@pytest.mark.parametrize("text", ["Use Redis.", "Redis? Or SQS?", "Which queue?\nThe order one?"])
def test_a_hand_question_that_is_not_one_sentence_ending_in_a_question_mark_is_refused(text: str):
    with pytest.raises(Refusal) as refusal:
        asks.parse_question(question(question=text))
    assert str(refusal.value) == "the question is not one sentence ending in ?"


def test_a_hand_question_of_64_characters_fits_the_dialog_line():
    asked = "Should the order queue drop a message after five failed retries?"
    assert len(asked) == asks.QUESTION_LIMIT == 64
    assert asks.parse_question(question(question=asked))["question"] == asked


def settled_round(severity: str) -> Record:
    item = {"lens": "correctness", "severity": severity, "path": "a.py", "line": 1, "summary": "Late."}
    item |= {"fix": "f", "evidence": "e", "confidence": 0.9}
    item["settle"] = {"answer": "Accept", "plannable": False, "product_choice": False, "title": "t", "reason": "r"}
    found = review.parse_findings(json.dumps([item]))
    return review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "h1", found, "c1")


def test_a_resolution_on_a_p2_is_refused_toward_settle():
    round = settled_round("P2")
    finding = round.data["findings"][0]["id"]
    with pytest.raises(Refusal) as refusal:
        asks.resolutions([round], "s1:branch", [finding], [], "", "ACME-1 branch", "ACME-1")
    assert str(refusal.value) == (
        f"{finding}: the agent settles P2 and P3 at round save; run settle apply ACME-1 --stage branch"
    )


def test_only_the_persons_decision_closes_a_p1():
    round = settled_round("P1")
    finding = round.data["findings"][0]["id"]
    settled = Record(review.DECISION, finding, "h1", "agent:settler", {"answer": "Accept"})
    found = asks.resolutions([round, settled], "s1:branch", [finding], [], "", "ACME-1 branch", "ACME-1")
    assert [r.kind for r in found] == [review.HAND_ACCEPT]
    person = Record(review.DECISION, finding, "h1", "person:pat", {"answer": "Decline"})
    with pytest.raises(Refusal, match="already decided: the person decided Decline"):
        asks.resolutions([round, person], "s1:branch", [finding], [], "", "ACME-1 branch", "ACME-1")


def test_an_agent_decision_closes_its_proposal():
    proposal = asks.proposal_record("f1", "v1", "noise")
    settled = Record(review.DECISION, "f1", "v1", "agent:settler", {"answer": "Decline"})
    assert asks.open_proposals([proposal, settled]) == []


def test_a_resolution_on_a_grouped_member_names_its_head():
    item = {"lens": "correctness", "severity": "P1", "path": "a.py", "line": 1, "summary": "Late."}
    item |= {"fix": "f", "evidence": "e", "confidence": 0.9}
    found = review.parse_findings(json.dumps([item, item | {"lens": "security", "same_as": 0}]))
    round = review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "h1", found, "c1")
    head, member = (f["id"] for f in round.data["findings"])
    with pytest.raises(Refusal) as refusal:
        asks.resolutions([round], "s1:branch", [], [(member, "Decline")], "r", "ACME-1 branch", "ACME-1", "T")
    assert str(refusal.value) == f"{member} is grouped under {head}; resolve {head}, which decides the group"


def test_an_option_naming_a_story_off_the_board_is_refused_whatever_its_case():
    found = {"question": "Hold?", "options": ["hold on acme-4", "Hold on ACME-2", "Go on"], "why": "ACME-7 waits."}
    with pytest.raises(Refusal, match="an option names ACME-4, which no story"):
        asks.on_the_board(found, "ACME", {"ACME-1", "ACME-2"})
    asks.on_the_board(found | {"options": ["Hold on ACME-2", "Go on"]}, "ACME", {"ACME-2"})
