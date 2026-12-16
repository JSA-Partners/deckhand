from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import (
    approval,
    asks,
    chores,
    decisions,
    dialogs,
    features,
    implplan,
    pins,
    queue,
    review,
    signoff,
    stalls,
)
from deckhand.questions import as_tool_input
from deckhand.records import Record
from deckhand.step import Refusal
from tests.test_implplan import manifest
from tests.test_step_build import repo, state
from tests.test_step_decide import P1 as ALPHA
from tests.test_step_decide import approved_ready, feature_store

__all__ = ["repo", "state"]


def asked():
    store = feature_store()
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    story = features.story(store, feature, "ACME-1")
    store.put_record(story["id"], asks.question_record(story["id"], asks.parse_question(_QUESTION)))
    store.put_record(story["id"], asks.edit_record(story["id"], asks.parse_edit(_EDIT)))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    return store, feature


_QUESTION = '{"question": "Which queue?", "options": ["Redis", "SQS"], "why": "Both fit."}'
_EDIT = '{"path": ".claude/settings.json", "change": "allow gh pr list", "why": "the hand lists pull requests"}'
QID = asks.question_id("Which queue?")
P1 = {
    "lens": "correctness",
    "severity": "P1",
    "path": "a.py",
    "line": 1,
    "summary": "A hole.",
    "fix": "Fill it.",
    "evidence": "a.py:1",
    "confidence": 0.9,
}
SETTLED = {"answer": "Accept", "plannable": False, "product_choice": True, "title": "A hole", "reason": "cheap"}
P2 = P1 | {"severity": "P2", "settle": SETTLED}


def test_question_pin_holds_the_records_options_in_order():
    store, feature = asked()
    held = pins.pin(store, "ACME", feature, "question", QID, ["ACME-1"])
    assert (held.subject, held.options, held.stories) == (QID, ["Redis", "SQS"], ["s1"])
    assert (held.key, held.name, held.chat) == ("ACME-1", "Which queue?", ["Both fit."])
    assert decisions.make_question("question", held).text == "ACME-1 asks: Which queue?"


@pytest.mark.parametrize(
    "stories,match",
    [
        ([], "question needs exactly one --story"),
        (["ACME-1", "ACME-2"], "question needs exactly one --story"),
        (["ACME-2"], "no question QID on ACME-2"),
    ],
)
def test_question_pin_refuses(stories: list[str], match: str):
    store, feature = asked()
    with pytest.raises(Refusal, match=match.replace("QID", QID)):
        pins.pin(store, "ACME", feature, "question", QID, stories)


def test_config_edit_pin_takes_an_item_id_and_names_the_edit():
    store, feature = asked()
    [record] = [r for r in store.records("s1") if r.kind == "config-edit-request"]
    item = record.subject.rpartition(":")[2]
    held = pins.pin(store, "ACME", feature, "config-edit", "ACME-1", [], item=item)
    assert held.subject == item
    assert held.chat == [".claude/settings.json: allow gh pr list", "why: the hand lists pull requests"]
    with pytest.raises(Refusal, match="config-edit needs --item ID"):
        pins.pin(store, "ACME", feature, "config-edit", "ACME-1", [])
    with pytest.raises(Refusal, match="no config edit 000000000000"):
        pins.pin(store, "ACME", feature, "config-edit", "ACME-1", [], item="000000000000")


def test_guards_still_hold_for_the_other_kinds():
    store, feature = asked()
    with pytest.raises(Refusal, match="--story applies only to decision-item and question"):
        pins.pin(store, "ACME", feature, "feature-approval", "p", ["ACME-1"])
    with pytest.raises(Refusal, match="--item applies only to after-merge, config-edit"):
        pins.pin(store, "ACME", feature, "feature-approval", "p", [], item="1")
    with pytest.raises(Refusal, match="after-merge needs --item N"):
        pins.pin(store, "ACME", feature, "after-merge", "ACME-1", [])
    with pytest.raises(Refusal, match="--item takes an item number from 1"):
        pins.pin(store, "ACME", feature, "after-merge", "ACME-1", [], item="x")


def test_the_approval_pin_puts_the_anchor_first():
    store = approved_ready()
    store.relate("s2", "s1")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    held = pins.pin(store, "ACME", feature, "feature-approval", ALPHA, [])
    assert (held.stories, held.story_labels) == (["s2", "s1"], ["ACME-2 Receipts", "ACME-1 Orders"])


def capped(store, *items: dict) -> Record:
    found = review.parse_findings(json.dumps(list(items)))
    for n in (1, 2, 3):
        plan = review.RoundPlan(n, scoped=n > 1, base_hash="")
        store.put_record("s1", review.round_record("s1", "branch", plan, f"hash{n}", found, f"c{n}"))
    return review.last(review.rounds_of(store.records("s1"), "s1:branch"))


def test_cap_pin_is_pinned_to_the_round_whatever_head_is_passed():
    store, _ = asked()
    latest = capped(store, P1)
    feature = features.open_feature(store, "ACME")
    for head in ("", "c3", "c9"):
        held = pins.pin(store, "ACME", feature, review.CAP_DECISION, "ACME-1", [], stage="branch", head=head)
        assert (held.subject, held.version) == (latest.subject, review.cap_version(latest))
    assert held.chat == ["3 rounds left a P1 open; 1 P1 open at c3"]
    question = decisions.make_question(review.CAP_DECISION, held)
    assert question.text == "3 review rounds left a P1 open on ACME-1: go on to sign-off?"


def test_cap_pin_refuses_off_the_cap_and_after_proceed():
    store, _ = asked()
    capped(store, P2)
    feature = features.open_feature(store, "ACME")
    with pytest.raises(Refusal, match="has not reached its cap"):
        pins.pin(store, "ACME", feature, review.CAP_DECISION, "ACME-1", [], stage="branch")
    store, _ = asked()
    latest = capped(store, P1)
    proceed = Record(
        review.CAP_DECISION, latest.subject, review.cap_version(latest), "person:pat", {"answer": "Proceed"}
    )
    store.put_record("s1", proceed)
    feature = features.open_feature(store, "ACME")
    with pytest.raises(Refusal, match="has not reached its cap"):
        pins.pin(store, "ACME", feature, review.CAP_DECISION, "ACME-1", [], stage="branch")


def test_finding_pin_shows_what_the_finding_touches_and_the_proposal():
    store, _ = asked()
    delivery = P2 | {"changes_delivery": True, "touches": "Contract: ships the same day"}
    found = review.parse_findings(json.dumps([delivery]))
    round = review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "hash1", found, "c1")
    store.put_record("s1", round)
    [finding] = round.data["findings"]
    store.put_record("s1", asks.proposal_record(finding["id"], round.version, "the spec allows it", review.ACCEPT))
    feature = features.open_feature(store, "ACME")
    held = pins.pin(store, "ACME", feature, review.DECISION, "ACME-1", [], finding=finding["id"])
    assert held.chat == [
        "A hole.",
        "a.py:1",
        "touches: Contract: ships the same day",
        "the hand proposes to fix it: the spec allows it",
    ]
    question = decisions.make_question(review.DECISION, held)
    assert question.text == "Fix a hole in a.py:1?"
    assert question.options == ["Fix it (Recommended)", "Leave it"]
    assert question.descriptions == ("the spec allows it", "the finding stays unfixed")


@pytest.mark.parametrize("stage", ["plan", "branch"])
def test_a_finding_offers_fix_or_leave_with_none_recommended_without_a_proposal(stage: str):
    store, _ = asked()
    found = review.parse_findings(json.dumps([P2]))
    round = review.round_record("s1", stage, review.RoundPlan(1, False, ""), "hash1", found, "c1")
    store.put_record("s1", round)
    [finding] = round.data["findings"]
    feature = features.open_feature(store, "ACME")
    held = pins.pin(store, "ACME", feature, review.DECISION, "ACME-1", [], finding=finding["id"])
    assert (held.options, held.recommended) == ([], "")
    question = decisions.make_question(review.DECISION, held)
    assert [o["label"] for o in as_tool_input(question)["questions"][0]["options"]] == [dialogs.FIX, dialogs.LEAVE]


def test_feature_cap_pin_holds_every_live_story_and_takes_only_the_project():
    store, _ = asked()
    feature = features.open_feature(store, "ACME")
    project = feature.project["id"]
    found = review.parse_findings(json.dumps([P1]))
    for n in (1, 2, 3):
        plan = review.RoundPlan(n, scoped=n > 1, base_hash="")
        for story in feature.live:
            store.put_record(story["id"], review.round_record(project, "feature", plan, f"hash{n}", found))
    feature = features.open_feature(store, "ACME")
    held = pins.pin(store, "ACME", feature, review.CAP_DECISION, project, [], stage="feature")
    latest = review.last(review.rounds_of(store.records("s1"), f"{project}:feature"))
    assert (held.subject, held.version) == (latest.subject, review.cap_version(latest))
    assert held.stories == [s["id"] for s in feature.live] and held.label == "Alpha"
    with pytest.raises(Refusal, match="not the open feature"):
        pins.pin(store, "ACME", feature, review.CAP_DECISION, "ACME-1", [], stage="feature")


def test_a_feature_finding_names_the_feature_and_its_plan_section():
    store, _ = asked()
    feature = features.open_feature(store, "ACME")
    project = feature.project["id"]
    found = review.parse_findings(json.dumps([P2 | {"path": "Contract", "evidence": "Contract"}]))
    round = review.round_record(project, "feature", review.RoundPlan(1, False, ""), "hash1", found)
    for story in feature.live:
        store.put_record(story["id"], round)
    [finding] = round.data["findings"]
    feature = features.open_feature(store, "ACME")
    held = pins.pin(store, "ACME", feature, review.DECISION, project, [], finding=finding["id"])
    assert held.chat[:2] == ["A hole.", "the Contract section of the plan for Alpha, line 1"]
    assert decisions.make_question(review.DECISION, held).text == "Fix a hole in the Contract section?"


def test_finding_pin_takes_the_project_for_a_feature_finding():
    store, _ = asked()
    feature = features.open_feature(store, "ACME")
    project = feature.project["id"]
    found = review.parse_findings(json.dumps([P2]))
    round = review.round_record(project, "feature", review.RoundPlan(1, False, ""), "hash1", found)
    for story in feature.live:
        store.put_record(story["id"], round)
    [finding] = round.data["findings"]
    feature = features.open_feature(store, "ACME")
    held = pins.pin(store, "ACME", feature, review.DECISION, project, [], finding=finding["id"])
    assert (held.subject, held.stories, held.label) == (finding["id"], [s["id"] for s in feature.live], "Alpha")
    assert held.stage == "feature"


def test_a_feature_finding_proposal_is_the_captains():
    store, _ = asked()
    feature = features.open_feature(store, "ACME")
    project = feature.project["id"]
    found = review.parse_findings(json.dumps([P2]))
    round = review.round_record(project, "feature", review.RoundPlan(1, False, ""), "hash1", found)
    [finding] = round.data["findings"]
    for story in feature.live:
        store.put_record(story["id"], round)
        store.put_record(story["id"], asks.proposal_record(finding["id"], round.version, "noise"))
    feature = features.open_feature(store, "ACME")
    held = pins.pin(store, "ACME", feature, review.DECISION, project, [], finding=finding["id"])
    assert held.chat[-1] == "the captain proposes to leave it: noise"
    assert (held.recommended, held.reason) == (dialogs.LEAVE, "noise")
    assert decisions.make_question(review.DECISION, held).options == ["Leave it (Recommended)", "Fix it"]


def test_an_item_the_engine_handed_over_is_asked_with_three_choices():
    store = feature_store()
    plan = manifest(after_merge=["rotate the key"])
    store.put_record("s1", Record(implplan.PURPOSE, "s1", "p1", "agent:implplan", plan))
    store.set_issue_state("s1", "Done")
    why = {"why": "its hand stopped after the merge", "session": "sid-1"}
    left = chores.after_record(chores.AFTER_PERSON, "s1", 1, "rotate the key", why)
    store.put_record("s1", replace(left, author="agent:engine"))
    feature = features.owning(store, "ACME", "ACME-1")
    shown = pins.pin(store, "ACME", feature, chores.AFTER, "ACME-1", [], item="1")
    assert shown.chat == ["item 1: rotate the key", "why: its hand stopped after the merge"]
    question = decisions.make_question(chores.AFTER, shown)
    assert question.text == "Is after-merge item 1 of ACME-1 done?"
    assert question.options == ["Done", "Drop", "Make a story"]


def test_tuicr_pin_holds_the_review_commit_the_person_was_shown():
    store = feature_store()
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    with pytest.raises(Refusal, match="no tuicr review is built at c2"):
        pins.pin(store, "ACME", feature, "tuicr", "ACME-1", [], head="c2")
    data = {"head": "c2", "base": "c1", "sha": "r1", "hunks": [], "summary": None}
    store.put_record("s1", Record("tuicr-review", "s1", "c2", "agent:signoff", data))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    held = pins.pin(store, "ACME", feature, "tuicr", "ACME-1", [], head="c2")
    assert (held.subject, held.version, held.stories) == ("s1", "r1", ["s1"])
    with pytest.raises(Refusal, match="no tuicr review is built at c3"):
        pins.pin(store, "ACME", feature, "tuicr", "ACME-1", [], head="c3")


def test_tuicr_pin_with_no_hunk_selected_says_so():
    store = feature_store()
    data = {"head": "c2", "base": "c1", "sha": None, "hunks": [], "summary": None}
    store.put_record("s1", Record("tuicr-review", "s1", "c2", "agent:signoff", data))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    with pytest.raises(Refusal, match="^no hunk of ACME-1 is selected for review at c2, so tuicr has nothing to show$"):
        pins.pin(store, "ACME", feature, "tuicr", "ACME-1", [], head="c2")


def revised_after_sign_off(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    from tests.test_stalls import revised
    from tests.test_step_signoff import ready, sign

    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    revised(store)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    return store, feature


def test_a_sign_off_pin_after_a_model_revision_is_not_ready(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, feature = revised_after_sign_off(tmp_path, repo, state, capsys)
    held = pins.pin(store, "ACME", feature, signoff.KIND, "ACME-1", [], head="c2")
    assert held.options == [signoff.NOT_YET, signoff.BACK]
    assert held.chat[0].startswith("ACME-1 is not ready for sign-off: ")
    assert decisions.make_question(signoff.KIND, held).text == "Hold ACME-1 for a change from its hand?"


def test_a_second_pin_after_a_model_revision_refuses(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, feature = revised_after_sign_off(tmp_path, repo, state, capsys)
    with pytest.raises(Refusal) as refused:
        pins.pin(store, "ACME", feature, signoff.SECOND, "ACME-1", [])
    reason = "checks at c2 ran another version of the model of ACME-1"
    assert refused.value.rule == f"ACME-1 has no current sign-off to second: {reason}"


def test_a_finding_question_names_the_proposal_title():
    store, _ = asked()
    found = review.parse_findings(json.dumps([P1]))
    round = review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "hash1", found, "c1")
    store.put_record("s1", round)
    [finding] = round.data["findings"]
    proposal = asks.proposal_record(finding["id"], round.version, "out of scope", title="Empty cart check")
    store.put_record("s1", proposal)
    feature = features.open_feature(store, "ACME")
    held = pins.pin(store, "ACME", feature, review.DECISION, "ACME-1", [], finding=finding["id"])
    assert decisions.make_question(review.DECISION, held).text == "Fix empty cart check in a.py:1?"


HEIGHT = {
    "item": "Height range",
    "draft": "-10 m to 9000 m",
    "ask": "Accept heights from -10 m to 9000 m?",
    "name": "Height range",
    "why": "It covers the Dead Sea shore and every airliner ceiling.",
}
EMAILS = {"item": "Keep email addresses", "customer_data": True, "ask": "Keep customer emails?", "name": "Emails"}


def mapped(*items: dict) -> tuple:
    store, feature = asked()
    story = features.story(store, feature, "ACME-1")
    store.put_record(story["id"], Record("stub", "api", "1", "map", {"decisions": list(items)}))
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    return store, feature


def test_the_decision_item_dialog_recommends_the_draft():
    store, feature = mapped(HEIGHT)
    held = pins.pin(store, "ACME", feature, "decision-item", "Height range", ["ACME-1"])
    q = decisions.make_question("decision-item", held)
    assert (q.text, q.options[0]) == ("Accept heights from -10 m to 9000 m?", "Yes (Recommended)")
    assert q.options == ["Yes (Recommended)", "Change"]
    assert q.descriptions[0] == HEIGHT["why"]
    assert held.chat == ["Height range", "draft: -10 m to 9000 m"]
    assert (held.detail, held.draft) == ("Height range", "-10 m to 9000 m")


def test_a_customer_data_item_asks_its_line_with_no_recommendation():
    store, feature = mapped(EMAILS, {**HEIGHT, "item": "Greeting", "draft": "Hi"})
    held = pins.pin(store, "ACME", feature, "decision-item", "Keep email addresses", ["ACME-1"])
    q = decisions.make_question("decision-item", held)
    assert (held.draft, q.text, q.options) == ("", "Keep customer emails?", ["Discuss first", "Later"])
    other = pins.pin(store, "ACME", feature, "decision-item", "Greeting", ["ACME-1"])
    assert (other.draft, other.options) == ("Hi", [])


def test_an_item_mapped_before_its_ask_reads_its_text_once():
    store, feature = mapped({"item": "Keep orders in one table?", "draft": "Yes, one table?"})
    held = pins.pin(store, "ACME", feature, "decision-item", "Keep orders in one table?", ["ACME-1"])
    q = decisions.make_question("decision-item", held)
    assert (q.text, q.options) == ("Keep orders in one table?", ["Yes", "Change"])


def test_the_approval_dialog_carries_the_summary_in_chat():
    store = approved_ready()
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    held = pins.pin(store, "ACME", feature, "feature-approval", ALPHA, [])
    assert held.chat == approval.chat(store, feature)
    assert held.chat[0] == "2 stories in widgets"


def test_a_stall_left_stopped_asks_again_and_a_restart_stays_settled():
    from tests.test_queue import alpha, started

    store = alpha()
    started(store, "s1")
    start = queue.last_start(store.records("s1"), "story")
    assert start is not None

    def answered(answer: str) -> None:
        store.put_record("s1", Record(stalls.STALLED, "s1", start.at, "person:session-1", {"answer": answer}))

    answered(stalls.LEAVE)
    held = pins.pin(store, "ACME", features.current(store, "ACME"), stalls.STALLED, "ACME-1", [])
    assert (held.subject, held.version) == ("s1", start.at)
    answered(stalls.RESTART)
    with pytest.raises(Refusal, match="already settled"):
        pins.pin(store, "ACME", features.current(store, "ACME"), stalls.STALLED, "ACME-1", [])
