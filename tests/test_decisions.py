from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import answers, chores, decisions, dialogs, review, signoff, tiers
from deckhand.features import FEATURE_LABEL
from deckhand.questions import as_tool_input
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from deckhand.summary import parse_summary


def pin(stories: list[str] | None = None, version: str = "v1") -> decisions.Pin:
    stories = stories or ["s1"]
    labels = [f"ACME-{s}" for s in stories]
    return decisions.Pin("Checkout", version, stories, label="Checkout", story_labels=labels, key="Checkout")


def item_pin(draft: str = "'Bonjour'") -> decisions.Pin:
    chat = ["Greeting wording", f"draft: {draft}"]
    return decisions.Pin(
        "abc", "v1", ["s1"], "Greeting wording", "", ["ACME-1"], draft=draft, name="Greeting wording", chat=chat
    )


def ask(tmp_path: Path, kind: str = "feature-approval", stories: list[str] | None = None):
    shown = item_pin() if kind == "decision-item" else pin(stories)
    question = decisions.make_question(kind, shown)
    decisions.save_pending(question, shown, tmp_path)
    return question, decisions.load_pending(question.nonce, tmp_path)


def answered(tmp_path: Path, question, answer: str, session: str = "sess", **changes) -> None:
    shown = {**as_tool_input(question)["questions"][0], **changes}
    answers.bind(f"toolu_{question.nonce}", question.nonce, tmp_path)
    answers.record(
        {
            "session_id": session,
            "tool_use_id": f"toolu_{question.nonce}",
            "tool_response": {"questions": [shown], "answers": {question.text: answer}},
        },
        tmp_path,
    )


def store_with(*ids: str) -> FakeStore:
    store = FakeStore()
    store.create_project("Checkout", "ACME", "Checkout", "", [FEATURE_LABEL])
    for id in ids:
        store.create_issue(id, "ACME", id, "", None, [])
    store.writes.clear()
    return store


def test_decide_without_recorded_answer_refuses_and_writes_nothing(tmp_path: Path):
    _, pending = ask(tmp_path)
    store = store_with("s1")
    with pytest.raises(Refusal, match="no recorded answer"):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_decide_without_an_answers_file_names_the_file(tmp_path: Path):
    _, pending = ask(tmp_path)
    store = store_with("s1")
    with pytest.raises(Refusal, match=str(tmp_path / answers.FILE)):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_decide_with_option_description_refuses(tmp_path: Path):
    question, pending = ask(tmp_path, "decision-item")
    answered(tmp_path, question, as_tool_input(question)["questions"][0]["options"][0]["description"])
    store = store_with("s1")
    with pytest.raises(Refusal, match="option description"):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_a_feature_kind_is_recorded_once_on_the_first_story(tmp_path: Path):
    question, pending = ask(tmp_path, stories=["s2", "s1"])
    answered(tmp_path, question, "Approve", "sess-9")
    store = store_with("s1", "s2")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    assert store.writes == [("put_record", "s2", "feature-approval", "Checkout")]
    [record] = store.records("s2")
    assert (record.kind, record.subject, record.version) == ("feature-approval", "Checkout", "v1")
    assert record.author == "person:sess-9"
    assert record.data == {
        "answer": "Approve",
        "question": question.text,
        "nonce": question.nonce,
        "by": "viewer-1",
        "via": "plain",
        "owner": "viewer-1",
        "owner_name": "",
    }


def test_a_story_kind_is_recorded_on_every_story(tmp_path: Path):
    question, pending = ask(tmp_path, "finding", stories=["s2", "s1"])
    answered(tmp_path, question, review.DECLINE)
    store = store_with("s1", "s2")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    assert store.writes == [("put_record", s, "finding", "Checkout") for s in ("s2", "s1")]


@pytest.mark.parametrize(("answered_in", "deciding", "via"), [("captain", None, "plain"), (None, "captain", "captain")])
def test_a_decision_names_the_kind_of_session_that_made_it(
    tmp_path: Path, monkeypatch, answered_in: str | None, deciding: str | None, via: str
):
    question, pending = ask(tmp_path)
    if answered_in is not None:
        monkeypatch.setenv("DECKHAND_ROLE", answered_in)
    answered(tmp_path, question, "Approve")
    monkeypatch.delenv("DECKHAND_ROLE", raising=False)
    if deciding is not None:
        monkeypatch.setenv("DECKHAND_ROLE", deciding)
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert record.data["via"] == via


def test_an_answer_recorded_in_a_hand_never_decides(tmp_path: Path, monkeypatch):
    question, pending = ask(tmp_path)
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    answered(tmp_path, question, "Approve")
    monkeypatch.delenv("DECKHAND_ROLE")
    store = store_with("s1")
    rule = f"the answer to {question.nonce} was recorded in a hand session; ask the person again"
    with pytest.raises(Refusal, match=rule):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_decide_twice_writes_once(tmp_path: Path):
    question, pending = ask(tmp_path)
    answered(tmp_path, question, "Approve")
    store = store_with("s1")
    decisions.decide(store, pending, tmp_path, "viewer-1")
    decisions.decide(store, pending, tmp_path, "viewer-1")
    assert [w[0] for w in store.writes] == ["put_record"]


@pytest.mark.parametrize("kind,answer", [("feature-approval", "Change"), ("feature-approval", "Later, maybe")])
def test_non_positive_answers_write_no_record(tmp_path: Path, kind: str, answer: str):
    question, pending = ask(tmp_path, kind)
    answered(tmp_path, question, answer)
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is False
    assert store.writes == []


def test_lean_is_a_choice_of_two_with_none_recommended():
    question = decisions.make_question("lean", pin())
    assert question.options == ["Prove in Lean", "Not needed"]
    assert "(Recommended)" not in question.text


def test_both_lean_options_say_what_they_do():
    question = decisions.make_question("lean", pin())
    assert all(description.strip() for description in question.descriptions)


@pytest.mark.parametrize("options", [["Yes", "No"], ["Redis", "SQS", "Kafka"]])
def test_every_option_of_a_hands_question_says_the_pick_goes_to_the_hand(options: list[str]):
    asked = decisions.Pin("q1", "v1", ["s1"], key="ACME-1", name="Which queue", options=options)
    question = decisions.make_question("question", asked)
    assert len(question.descriptions) == len(options)
    assert all("sent to the hand as its answer" in description for description in question.descriptions)


@pytest.mark.parametrize("answer,recorded", [("Prove in Lean", tiers.LEAN_ANSWER), ("Not needed", "Not needed")])
def test_not_needed_is_recorded_too(tmp_path: Path, answer: str, recorded: str):
    question, pending = ask(tmp_path, "lean")
    answered(tmp_path, question, answer)
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    assert [(r.kind, r.data["answer"]) for r in store.records("s1")] == [("lean", recorded)]


def test_a_lean_answer_in_own_words_refuses(tmp_path: Path):
    question, pending = ask(tmp_path, "lean")
    answered(tmp_path, question, "Only the pricing part")
    store = store_with("s1")
    with pytest.raises(Refusal, match="is not one of Prove in Lean, Not needed"):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_question_text_is_ascii_and_names_what_is_asked():
    question = decisions.make_question("feature-approval", pin())
    assert question.text.isascii()
    assert question.text == "Approve Checkout?"
    assert question.options == ["Approve", "Change"]
    [_, change] = as_tool_input(question)["questions"][0]["options"]
    assert "type" in change["description"]


def test_unknown_kind_refuses():
    with pytest.raises(Refusal, match="unknown decision kind"):
        decisions.make_question("whim", pin())


def test_pending_file_is_private(tmp_path: Path):
    question, _ = ask(tmp_path)
    path = decisions.pending_path(question.nonce, tmp_path)
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(path.parent).st_mode & 0o777 == 0o700
    assert json.loads(path.read_text())["question"] == question.text
    assert as_tool_input(question)["questions"][0]["question"] == question.text


def edit_pending(tmp_path: Path, nonce: str, **changes) -> decisions.Pending:
    path = decisions.pending_path(nonce, tmp_path)
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))
    return decisions.load_pending(nonce, tmp_path)


@pytest.mark.parametrize(
    "changes",
    [
        {"detail": "9 stories in web"},
        {"key": "Other"},
    ],
)
def test_pending_edited_after_the_answer_is_refused(tmp_path: Path, changes: dict):
    question, _ = ask(tmp_path)
    answered(tmp_path, question, "Approve")
    pending = edit_pending(tmp_path, question.nonce, **changes)
    store = store_with("s1", "s2")
    with pytest.raises(Refusal, match="differs from the question the person saw"):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_question_text_states_the_feature_name_not_ids():
    labels = ["ACME-1 Orders", "ACME-2 Receipts"]
    shown = decisions.Pin("p1", "v1", ["u1", "u2"], "2 stories in api", "Alpha", labels, key="Alpha")
    question = decisions.make_question("feature-approval", shown)
    assert question.text == "Approve Alpha: 2 stories in api?"
    assert not any(id in question.text for id in ("p1", "u1", "u2"))


def test_question_text_shows_no_hash_or_check_tag():
    label = "ACME-9 Dialog check story"
    shown = decisions.Pin("s9", "v1", ["s9"], "", label, [label], key="ACME-9", chat=["head c2"])
    assert decisions.make_question("sign-off", shown).text == "Sign off ACME-9?"


def test_answer_marked_copied_refuses(tmp_path: Path):
    question, pending = ask(tmp_path, "decision-item")
    row = {
        "session_id": "s",
        "nonce": question.nonce,
        "question": question.text,
        "answer": "x" * 25,
        "copied": True,
        "options": as_tool_input(question)["questions"][0]["options"],
        "multiSelect": False,
    }
    (tmp_path / answers.FILE).write_text(json.dumps(row) + "\n")
    (tmp_path / answers.FILE).chmod(0o600)
    store = store_with("s1")
    with pytest.raises(Refusal, match="copied from recent agent output"):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_a_decision_item_is_asked_with_its_draft(tmp_path: Path):
    question, _ = ask(tmp_path, "decision-item")
    [asked] = as_tool_input(question)["questions"]
    assert asked["question"] == "Greeting wording?"
    assert [o["label"] for o in asked["options"]] == ["Yes", "Change"]
    assert not any("recommended" in o["label"] + o["description"] for o in asked["options"])
    assert "type" in asked["options"][1]["description"]


def test_yes_records_the_draft_as_the_answer(tmp_path: Path):
    question, pending = ask(tmp_path, "decision-item")
    answered(tmp_path, question, "Yes")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert (record.data["answer"], record.data["item"]) == ("'Bonjour'", "Greeting wording")
    assert "note" not in record.data


def test_own_words_are_recorded_as_the_answer(tmp_path: Path):
    question, pending = ask(tmp_path, "decision-item")
    answered(tmp_path, question, "'Salut'")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert record.data["answer"] == "'Salut'"
    assert "note" not in record.data


def customer_pin() -> decisions.Pin:
    options = list(dialogs.CUSTOMER_OPTIONS)
    return decisions.Pin(
        "abc", "v1", ["s1"], "Keep email addresses", "", ["ACME-1"], options, name="Keep email addresses"
    )


def ask_customer(tmp_path: Path):
    shown = customer_pin()
    question = decisions.make_question("decision-item", shown)
    decisions.save_pending(question, shown, tmp_path)
    return question, decisions.load_pending(question.nonce, tmp_path)


def test_a_customer_data_item_is_asked_without_a_draft(tmp_path: Path):
    question, _ = ask_customer(tmp_path)
    [asked] = as_tool_input(question)["questions"]
    assert asked["question"] == "Keep email addresses?"
    assert [o["label"] for o in asked["options"]] == ["Discuss first", "Later"]
    assert [o["description"] for o in asked["options"]] == dialogs.CUSTOMER_DESCRIPTIONS


@pytest.mark.parametrize("label", ["Discuss first", "Later", "Change"])
def test_a_customer_data_item_records_only_own_words(tmp_path: Path, label: str):
    question, pending = ask_customer(tmp_path)
    answered(tmp_path, question, label)
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is False
    assert store.writes == []


def test_typed_words_answer_a_customer_data_item(tmp_path: Path):
    question, pending = ask_customer(tmp_path)
    answered(tmp_path, question, "Keep them for 30 days")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert (record.data["answer"], record.data["item"]) == ("Keep them for 30 days", "Keep email addresses")


def test_a_bare_change_records_nothing(tmp_path: Path):
    question, pending = ask(tmp_path, "decision-item")
    answered(tmp_path, question, "Change")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is False
    assert store.writes == []


def test_load_pending_refuses_a_nonce_outside_the_pending_folder(tmp_path: Path):
    question, _ = ask(tmp_path)
    escaped = tmp_path / "x.json"
    escaped.write_text(decisions.pending_path(question.nonce, tmp_path).read_text())
    with pytest.raises(Refusal, match="not a deckhand nonce"):
        decisions.load_pending("../x", tmp_path)


@pytest.mark.parametrize(
    "changes",
    [
        {"options": [{"label": "Approve", "description": "contract: Checkout"}]},
        {
            "options": [
                {"label": "Not yet", "description": "contract: Checkout"},
                {"label": "Approve", "description": "contract: Checkout"},
            ]
        },
        {
            "options": [
                {"label": "Approve", "description": "Safe"},
                {"label": "Not yet", "description": "contract: Checkout"},
            ]
        },
        {"multiSelect": True},
        {"options": None, "multiSelect": None},
    ],
)
def test_options_the_person_saw_must_match_the_pending_question(tmp_path: Path, changes: dict):
    question, pending = ask(tmp_path)
    answered(tmp_path, question, "Approve", **changes)
    store = store_with("s1")
    with pytest.raises(Refusal, match="options the person saw"):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def test_question_text_ending_in_a_question_mark_gets_no_second_one():
    label = "ACME-9 Dialog check story"
    shown = decisions.Pin("s9", "v1", ["s9"], "item 1 of 1, What happens?", label, [label])
    assert "??" not in decisions.make_question("question", replace(shown, options=["a", "b"])).text


def test_decision_names_who(tmp_path: Path):
    question, pending = ask(tmp_path)
    answered(tmp_path, question, "Approve")
    store = store_with("s1")
    decisions.decide(store, pending, tmp_path, "ann")
    [record] = store.records("s1")
    assert record.data["by"] == "ann"


def test_other_teammate_may_decide(tmp_path: Path):
    question, pending = ask(tmp_path)
    answered(tmp_path, question, "Approve")
    store = store_with("s1")
    store.assign("s1", "ann")
    assert decisions.decide(store, pending, tmp_path, "bob") is True
    [record] = store.records("s1")
    assert record.data["by"] == "bob"


def test_only_owner_signs_off(tmp_path: Path):
    question, pending = ask(tmp_path, signoff.KIND)
    answered(tmp_path, question, signoff.SIGN)
    store = store_with("s1")
    store.assign("s1", "ann")
    store.writes.clear()
    with pytest.raises(Refusal, match="^only ann, who owns ACME-1, signs it off$"):
        decisions.decide(store, pending, tmp_path, "bob")
    assert store.writes == []
    assert decisions.decide(store, pending, tmp_path, "ann") is True
    [record] = store.records("s1")
    assert (record.kind, record.data["by"]) == (signoff.KIND, "ann")


def test_an_unclaimed_story_is_not_signed_off(tmp_path: Path):
    question, pending = ask(tmp_path, signoff.KIND)
    answered(tmp_path, question, signoff.SIGN)
    store = store_with("s1")
    with pytest.raises(Refusal, match="^ACME-1 has no owner in Linear, and only its owner signs it off$"):
        decisions.decide(store, pending, tmp_path, "ann")
    assert store.writes == []


def test_question_takes_the_options_of_its_pin_and_config_edit_has_two():
    shown = decisions.Pin("abc", "v1", ["s9"], "Which queue?", "ACME-9 Orders", ["ACME-9 Orders"], ["Redis", "SQS"])
    assert decisions.make_question("question", shown).options == ["Redis", "SQS"]
    assert decisions.make_question("config-edit", shown).options == ["Done", "Not doing it"]


def test_option_descriptions_say_what_a_choice_does_and_never_repeat_the_subject():
    def shown(kind: str, options: list[str] | None = None) -> list[str]:
        question = decisions.make_question(kind, replace(pin(), options=options or []))
        return [o["description"] for o in as_tool_input(question)["questions"][0]["options"]]

    assert shown("question", ["Redis", "SQS"]) == ["sent to the hand as its answer"] * 2
    assert shown("finding") == ["the hand fixes the finding", "the finding stays unfixed"]
    for kind in dialogs.KINDS:
        if kind != "question":
            assert all("Checkout" not in text for text in shown(kind)), kind


def test_a_retired_kind_is_refused():
    with pytest.raises(Refusal, match="unknown decision kind"):
        decisions.make_question("contract", pin())


def test_yes_settles_a_draft_that_reads_change(tmp_path: Path):
    shown = item_pin("Change")
    question = decisions.make_question("decision-item", shown)
    decisions.save_pending(question, shown, tmp_path)
    answered(tmp_path, question, "Yes")
    store = store_with("s1")
    assert decisions.decide(store, decisions.load_pending(question.nonce, tmp_path), tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert record.data["answer"] == "Change"


@pytest.mark.parametrize("said,recorded", [("yes", "'Bonjour'"), ("YES", "'Bonjour'"), ("change", None)])
def test_an_option_typed_in_another_case_is_that_option(tmp_path: Path, said: str, recorded: str | None):
    question, pending = ask(tmp_path, "decision-item")
    answered(tmp_path, question, said)
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is (recorded is not None)
    assert [r.data["answer"] for r in store.records("s1")] == ([recorded] if recorded else [])


def test_a_feature_question_names_the_captain_in_its_options():
    def shown(kind: str) -> list[str]:
        question = decisions.make_question(kind, replace(pin(), subject="p1:feature:3", stage="feature"))
        return [o["description"] for o in as_tool_input(question)["questions"][0]["options"]]

    assert shown("finding") == ["the captain fixes the finding", "the finding stays unfixed"]
    assert shown(review.CAP_DECISION)[1] == "the captain reworks the feature and the rounds count again"
    for kind in ("finding", review.CAP_DECISION):
        assert not any("hand" in text for text in shown(kind))
    assert shown("feature-approval") == ["the feature moves to the build", "type what to change in your own words"]


def test_the_stage_of_a_pin_survives_the_pending_round_trip(tmp_path: Path):
    shown = replace(pin(), stage="feature")
    question = decisions.make_question("finding", shown)
    decisions.save_pending(question, shown, tmp_path)
    answered(tmp_path, question, dialogs.FIX)
    assert decisions.check(decisions.load_pending(question.nonce, tmp_path), tmp_path).answer == review.ACCEPT


def ask_after(tmp_path: Path):
    chat = ["item 2: rotate the key", "why: the vault"]
    shown = decisions.Pin("s1:2", "v1", ["s1"], "", "ACME-1 One", ["ACME-1 One"], key="ACME-1", chat=chat)
    question = decisions.make_question(chores.AFTER, shown)
    decisions.save_pending(question, shown, tmp_path)
    return question, decisions.load_pending(question.nonce, tmp_path)


def test_typed_words_drop_the_item_with_that_note(tmp_path: Path):
    question, pending = ask_after(tmp_path)
    assert question.text == "Is after-merge item 2 of ACME-1 done?"
    assert question.options == ["Done", "Drop", "Make a story"]
    answered(tmp_path, question, "the vault is gone, nothing to rotate")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert (record.kind, record.subject, record.version) == (chores.AFTER, "s1:2", "v1")
    assert (record.data["answer"], record.data["note"]) == ("Drop", "the vault is gone, nothing to rotate")


def test_a_bare_drop_records_nothing(tmp_path: Path):
    question, pending = ask_after(tmp_path)
    answered(tmp_path, question, "Drop")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is False
    assert store.writes == []


@pytest.mark.parametrize("said,written", [("Done", True), ("Later", False), ("finished in tuicr", False)])
def test_only_done_in_tuicr_is_recorded(tmp_path: Path, said: str, written: bool):
    question, pending = ask(tmp_path, "tuicr")
    assert question.options == ["Done", "Later"]
    answered(tmp_path, question, said)
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "u1") is written
    assert [r.kind for r in store.records("s1")] == (["tuicr"] if written else [])


def test_an_approval_of_a_feature_that_is_gone_is_refused(tmp_path: Path):
    question, pending = ask(tmp_path)
    answered(tmp_path, question, "Approve")
    store = FakeStore()
    store.create_issue("s1", "ACME", "s1", "", None, [])
    store.writes.clear()
    with pytest.raises(Refusal, match="^no feature Checkout is left to approve$"):
        decisions.decide(store, pending, tmp_path, "viewer-1")
    assert store.writes == []


def sign_at(tmp_path: Path, store: FakeStore, head: str, by: str, answer: str = signoff.SIGN) -> None:
    shown = decisions.Pin("s1", f"{head}:digest", ["s1"], label="ACME-1", story_labels=["ACME-1"])
    question = decisions.make_question(signoff.KIND, shown)
    decisions.save_pending(question, shown, tmp_path)
    answered(tmp_path, question, answer)
    assert decisions.decide(store, decisions.load_pending(question.nonce, tmp_path), tmp_path, by, "Ann") is True


def voids(store: FakeStore) -> list[tuple[str, str, str]]:
    return [(r.subject, r.version, r.data["cause"]) for r in store.records("s1") if r.kind == signoff.VOID]


@pytest.mark.parametrize("answer", [signoff.SIGN, signoff.NOT_YET])
def test_an_answer_at_a_moved_head_voids_the_sign_off_it_replaces(tmp_path: Path, answer: str):
    store = store_with("s1")
    store.assign("s1", "ann")
    sign_at(tmp_path, store, "c1", "ann")
    [first] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    sign_at(tmp_path, store, "c2", "ann", answer if answer == signoff.SIGN else "Not yet, rename the file")
    assert voids(store) == [(f"s1:{first.data['nonce']}", "c1", signoff.HEAD_MOVED)]
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    assert signoff.voided(store.records("s1"), "s1", held) is None


def test_a_sign_off_again_at_the_same_head_voids_nothing(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    sign_at(tmp_path, store, "c1", "ann")
    sign_at(tmp_path, store, "c1", "ann")
    assert voids(store) == []


def test_a_sign_off_already_voided_is_not_voided_again(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    sign_at(tmp_path, store, "c1", "ann")
    [first] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    store.put_record("s1", signoff.void_record("s1", first, "checks failed: lint", signoff.CHECKS_FAILED))
    sign_at(tmp_path, store, "c2", "ann")
    assert voids(store) == [(f"s1:{first.data['nonce']}", "c1", signoff.CHECKS_FAILED)]


def test_a_new_owner_signing_at_a_moved_head_voids_the_old_owners_sign_off(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    sign_at(tmp_path, store, "c1", "ann")
    [first] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    store.assign("s1", "bob")
    sign_at(tmp_path, store, "c2", "bob")
    assert voids(store) == [(f"s1:{first.data['nonce']}", "c1", signoff.HEAD_MOVED)]


def test_a_new_owner_not_yet_at_the_same_head_voids_the_old_owners_sign_off(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    sign_at(tmp_path, store, "c1", "ann")
    [first] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    store.assign("s1", "bob")
    sign_at(tmp_path, store, "c1", "bob", "Not yet, rename the file")
    assert voids(store) == [(f"s1:{first.data['nonce']}", "c1", signoff.REPLACED)]


def test_an_answer_that_replaces_a_not_yet_voids_nothing(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    sign_at(tmp_path, store, "c1", "ann", "Not yet, rename the file")
    sign_at(tmp_path, store, "c2", "ann")
    assert voids(store) == []


def shown_as(tmp_path: Path, question, labels: list[str]):
    pending = edit_pending(tmp_path, question.nonce, options=labels, descriptions=[""] * len(labels))
    options = [{"label": label, "description": ""} for label in labels]
    return pending, options


def test_a_marked_label_is_recorded_as_its_value(tmp_path: Path):
    question, pending = ask_after(tmp_path)
    pending, options = shown_as(tmp_path, question, ["Make a story (Recommended)", "Done", "Drop"])
    answered(tmp_path, question, "Make a story (Recommended)", options=options)
    store = store_with("s1")
    assert decisions.check(pending, tmp_path).answer == chores.MAKE_STORY
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert record.data["answer"] == chores.MAKE_STORY and "note" not in record.data


def test_a_shown_lean_label_is_recorded_as_its_value(tmp_path: Path):
    question, pending = ask(tmp_path, "lean")
    pending, options = shown_as(tmp_path, question, ["Prove in Lean", "Not needed"])
    answered(tmp_path, question, "prove in lean", options=options)
    assert decisions.check(pending, tmp_path).answer == tiers.LEAN_ANSWER


@pytest.mark.parametrize("typed", ["Leave it", "leave it", "Decline"])
def test_typed_text_naming_a_marked_option_is_that_option(tmp_path: Path, typed: str):
    shown = replace(pin(), subject="f1", key="ACME-1", name="A hole", recommended=dialogs.LEAVE, reason="out of scope")
    question = decisions.make_question("finding", shown)
    assert question.options == ["Leave it (Recommended)", "Fix it"]
    decisions.save_pending(question, shown, tmp_path)
    answered(tmp_path, question, typed)
    assert decisions.check(decisions.load_pending(question.nonce, tmp_path), tmp_path).answer == review.DECLINE


def ask_with_words(tmp_path: Path, kind: str, words: str):
    shown = replace(item_pin() if kind == "decision-item" else pin(), words=words)
    question = decisions.make_question(kind, shown)
    decisions.save_pending(question, shown, tmp_path)
    return question, decisions.load_pending(question.nonce, tmp_path)


def test_a_bare_not_yet_with_chat_words_sends_them_to_the_hand(tmp_path: Path):
    question, pending = ask_with_words(tmp_path, signoff.SECOND, "Use a CI matrix")
    answered(tmp_path, question, signoff.NOT_YET)
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert (record.data["answer"], record.data["note"]) == (signoff.NOT_YET, "Use a CI matrix")


def test_typed_words_win_over_chat_words(tmp_path: Path):
    question, pending = ask_with_words(tmp_path, signoff.SECOND, "Use a CI matrix")
    answered(tmp_path, question, "Use a matrix job")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert record.data["note"] == "Use a matrix job"


def test_a_bare_change_with_chat_words_answers_a_decision_item_with_them(tmp_path: Path):
    question, pending = ask_with_words(tmp_path, "decision-item", "'Salut'")
    answered(tmp_path, question, "Change")
    store = store_with("s1")
    assert decisions.decide(store, pending, tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert record.data["answer"] == "'Salut'"
    assert "note" not in record.data


def test_a_bare_drop_with_chat_words_drops_the_item_with_them(tmp_path: Path):
    shown = replace(pin(), subject="s1:1", words="Done by hand already")
    question = decisions.make_question(chores.AFTER, shown)
    decisions.save_pending(question, shown, tmp_path)
    answered(tmp_path, question, chores.DROP)
    store = store_with("s1")
    assert decisions.decide(store, decisions.load_pending(question.nonce, tmp_path), tmp_path, "viewer-1") is True
    [record] = store.records("s1")
    assert (record.data["answer"], record.data["note"]) == (chores.DROP, "Done by hand already")


@pytest.mark.parametrize(
    ("kind", "option", "said"),
    [
        (signoff.SECOND, signoff.NOT_YET, dialogs.WORDS_SENT),
        ("feature-approval", "Change", dialogs.WORDS_SENT),
        (signoff.IN_TUICR, signoff.DONE, dialogs.TUICR_SENT),
    ],
)
def test_the_option_that_carries_chat_words_says_so(kind: str, option: str, said: str):
    shown = as_tool_input(decisions.make_question(kind, replace(pin(), words="Use a CI matrix")))
    described = {o["label"]: o["description"] for o in shown["questions"][0]["options"]}
    assert described[option] == said
    plain = as_tool_input(decisions.make_question(kind, pin()))
    assert said not in [o["description"] for o in plain["questions"][0]["options"]]


def test_a_finding_decision_is_written_for_every_member_of_its_group(tmp_path: Path):
    settled = {"answer": "Decline", "plannable": False, "product_choice": True, "title": "Keep", "reason": "scope"}
    head = {"lens": "scope", "severity": "P1", "path": "plan.md", "line": 3, "summary": "Ships later."}
    head |= {"fix": "Ship now.", "evidence": "plan.md:3", "confidence": 0.9, "settle": settled}
    member = head | {"lens": "security", "same_as": 0, "settle": None}
    found = review.parse_findings(json.dumps([head, member]))
    round = review.round_record("s1", "plan", review.RoundPlan(1, False, ""), "h1", found)
    ids = [f["id"] for f in round.data["findings"]]
    store = store_with("s1")
    store.put_record("s1", round)
    shown = decisions.Pin(ids[0], round.version, ["s1"], label="ACME-1", story_labels=["ACME-1"], key="ACME-1")
    question = decisions.make_question("finding", shown)
    decisions.save_pending(question, shown, tmp_path)
    answered(tmp_path, question, review.DECLINE)
    assert decisions.decide(store, decisions.load_pending(question.nonce, tmp_path), tmp_path, "viewer-1") is True
    held = [r for r in store.records("s1") if r.kind == review.DECISION]
    assert sorted(r.subject for r in held) == sorted(ids)
    assert {r.data["nonce"] for r in held} == {question.nonce}


def reviewed_in_tuicr(store: FakeStore, sha: str = "r1") -> str:
    made = {"intents": [], "new_here": [], "screenshots": [], "state_diagram": None, "to_check": []}
    summary = signoff.summary_record("s1", "c2", parse_summary(json.dumps(made)))
    store.put_record("s1", summary)
    built = {"head": "c2", "base": "c1", "sha": sha, "hunks": [], "summary": summary.version}
    store.put_record("s1", Record(signoff.TUICR, "s1", "c2", "agent:signoff", built))
    store.writes.clear()
    return f"c2:{summary.version}"


def tuicr_pending(tmp_path: Path, sha: str = "r1") -> decisions.Pending:
    shown = decisions.Pin("s1", sha, ["s1"], label="ACME-1 s1", story_labels=["ACME-1 s1"], key="ACME-1")
    decisions.save_pending(decisions.make_question(signoff.IN_TUICR, shown), shown, tmp_path)
    return decisions.load_pending(next((tmp_path / decisions.PENDING).glob("*.json")).stem, tmp_path)


def test_a_change_request_is_a_not_yet_at_the_reviewed_head(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    version = reviewed_in_tuicr(store)
    record = decisions.change_request(store, tuicr_pending(tmp_path), "ann", "sess", "Use a matrix job")
    assert (record.kind, record.subject, record.version, record.author) == (signoff.KIND, "s1", version, "person:sess")
    assert record.data["answer"] == signoff.NOT_YET and record.data["note"] == "Use a matrix job"
    assert record.data["by"] == "ann" and store.writes == []


def test_only_the_owner_asks_a_change_through_tuicr(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    reviewed_in_tuicr(store)
    with pytest.raises(Refusal, match="^only ann, who owns ACME-1, signs it off$"):
        decisions.change_request(store, tuicr_pending(tmp_path), "bob", "sess", "Use a matrix job")


def test_a_change_request_on_a_rebuilt_review_is_refused(tmp_path: Path):
    store = store_with("s1")
    store.assign("s1", "ann")
    reviewed_in_tuicr(store, sha="r2")
    with pytest.raises(Refusal, match="^the tuicr review of ACME-1 is no longer current"):
        decisions.change_request(store, tuicr_pending(tmp_path), "ann", "sess", "Use a matrix job")
