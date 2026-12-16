from __future__ import annotations

import json
from pathlib import Path

import pytest

from deckhand import asks, queue, settings, watch
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.ask import Ask
from deckhand.steps.decide import Decide
from deckhand.store.fake import FakeStore
from tests.test_step_decide import TEAM, feature_store, record_answer, released, state

__all__ = ["state"]

QUESTION = {"question": "Which queue?", "options": ["Redis", "SQS"], "why": "Both fit."}
EDIT = {"path": ".claude/settings.json", "change": "allow gh pr list", "why": "the hand lists pull requests"}
QID = asks.question_id("Which queue?")


def filed(tmp_path: Path, body: object, name: str = "in.json") -> str:
    path = tmp_path / name
    path.write_text(body if isinstance(body, str) else json.dumps(body))
    return str(path)


def puts(store: FakeStore) -> list:
    return [w for w in store.writes if w[0] == "put_record" and w[1] != settings.issue_id("ACME")]


def decided(state: Path, store: FakeStore, capsys: pytest.CaptureFixture[str], args: list[str], answer: str) -> dict:
    capsys.readouterr()
    Decide(store).context([*args, *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    record_answer(state, shown["tool_input"]["questions"][0], answer)
    Decide(store).apply([shown["nonce"], *TEAM])
    return shown["tool_input"]["questions"][0]


def listing(store: FakeStore, capsys: pytest.CaptureFixture[str]) -> dict:
    capsys.readouterr()
    Ask(store).context(["ACME-1", *TEAM, "--json"])
    return json.loads(capsys.readouterr().out)


def test_hand_question_recorded_once(tmp_path: Path):
    store = feature_store()
    path = filed(tmp_path, QUESTION)
    Ask(store).apply(["ACME-1", "--file", path, *TEAM])
    Ask(store).apply(["ACME-1", "--file", path, *TEAM])
    assert len(puts(store)) == 1
    [record] = store.records("s1")
    assert (record.kind, record.subject) == ("hand-question", f"s1:{QID}")
    assert record.data == QUESTION


@pytest.mark.parametrize(
    "over,match",
    [
        ({"options": ["Redis", "SQS (Recommended)"]}, "recommended"),
        ({"question": "Is SQS the recommended queue?"}, "recommended"),
    ],
)
def test_recommended_option_refused(tmp_path: Path, over: dict, match: str):
    store = feature_store()
    with pytest.raises(Refusal, match=match):
        Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION | over), *TEAM])
    assert puts(store) == []


def test_five_options_refused(tmp_path: Path):
    store = feature_store()
    with pytest.raises(Refusal, match="2 to 4 options"):
        Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION | {"options": list("abcde")}), *TEAM])
    assert puts(store) == []


def test_person_answer_reaches_ask_context(tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION), *TEAM])
    [held] = listing(store, capsys)["questions"]
    assert (held["id"], held["answer"]) == (QID, None)
    Ask(store).context(["ACME-1", *TEAM])
    assert f"{QID} Which queue? open" in capsys.readouterr().out
    asked = decided(state, store, capsys, ["question", QID, "--story", "ACME-1"], "SQS")
    assert [o["label"] for o in asked["options"]] == ["Redis", "SQS"]
    assert asked["question"] == "ACME-1 asks: Which queue?"
    [held] = listing(store, capsys)["questions"]
    assert held["answer"] == "SQS"
    [decision] = [r for r in store.records("s1") if r.kind == "question"]
    assert (decision.subject, decision.data["by"]) == (QID, "viewer-1")
    Ask(store).context(["ACME-1", *TEAM])
    assert f"{QID} Which queue? SQS" in capsys.readouterr().out


def test_ask_context_names_the_hands_input_folder(hand_in, capsys: pytest.CaptureFixture[str]):
    line = hand_in("ACME-1", "story")
    Ask(feature_store()).context(["ACME-1", *TEAM])
    assert capsys.readouterr().out.splitlines()[0] == line


def test_free_text_answer_kept(tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION), *TEAM])
    decided(state, store, capsys, ["question", QID, "--story", "ACME-1"], "Neither, use a cron job")
    assert listing(store, capsys)["questions"][0]["answer"] == "Neither, use a cron job"


def test_config_edit_request_awaits_person(tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_store()
    Ask(store).apply(["ACME-1", "--edit", "--file", filed(tmp_path, EDIT), *TEAM])
    [request] = store.records("s1")
    item = request.subject.rpartition(":")[2]
    assert (request.kind, request.author, request.data["path"]) == ("config-edit-request", "agent:hand", EDIT["path"])
    assert len(item) == 12
    [held] = listing(store, capsys)["edits"]
    assert (held["id"], held["answer"]) == (item, None)
    asked = decided(state, store, capsys, ["config-edit", "ACME-1", "--item", item], "Done")
    assert [o["label"] for o in asked["options"]] == ["Done", "Not doing it"]
    assert asked["question"] == "Made the Claude Code config change ACME-1 asks for?"
    [settled] = listing(store, capsys)["edits"]
    assert (settled["id"], settled["answer"], settled["path"]) == (item, "Done", EDIT["path"])
    assert len(store.records("s1")) == 3
    Ask(store).context(["ACME-1", *TEAM])
    assert f"{item} {EDIT['path']} Done" in capsys.readouterr().out


@pytest.mark.parametrize(
    "path",
    [
        ".claude/deckhand.toml",
        ".claude/deckhand/lenses/x.md",
        "./.claude/deckhand/",
        "sub/../.claude/deckhand.toml",
        "/work/repo/.claude/deckhand/lenses/x.md",
    ],
)
def test_config_edit_refused_for_deckhand_files(tmp_path: Path, path: str):
    store = feature_store()
    with pytest.raises(Refusal, match="edits those files itself"):
        Ask(store).apply(["ACME-1", "--edit", "--file", filed(tmp_path, EDIT | {"path": path}), *TEAM])
    assert puts(store) == []


def test_ask_refuses_a_story_that_belongs_to_another_person(tmp_path: Path):
    store = feature_store()
    store.assign("s1", "someone-else")
    with pytest.raises(Refusal, match="belongs to someone-else"):
        Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION), *TEAM])
    assert puts(store) == []


def test_ask_refuses_an_unreadable_file(tmp_path: Path):
    with pytest.raises(Refusal, match="cannot be read"):
        Ask(feature_store()).apply(["ACME-1", "--file", str(tmp_path / "none.json"), *TEAM])


def test_an_after_merge_hand_asks_once_the_next_feature_opens(tmp_path: Path):
    store = released(feature_store())
    Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION), *TEAM])
    assert [r.kind for r in store.records("s1")] == [asks.QUESTION]


def test_a_hand_question_over_64_characters_is_refused_with_no_write(tmp_path: Path):
    store = feature_store()
    long = "Should the order queue drop a message after five failed retries now?"
    with pytest.raises(Refusal) as refusal:
        Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION | {"question": long}), *TEAM])
    assert str(refusal.value) == "the question is 68 characters; at most 64"
    assert puts(store) == []


def test_ask_context_prints_the_question_limit(capsys: pytest.CaptureFixture[str]):
    Ask(feature_store()).context(["ACME-1", *TEAM])
    assert "question: one sentence ending in ?, at most 64 characters" in capsys.readouterr().out.splitlines()


def test_ask_context_json_names_the_question_limit(capsys: pytest.CaptureFixture[str]):
    assert listing(feature_store(), capsys)["limits"] == {"question": 64}


def test_an_option_naming_a_story_off_the_board_is_refused_with_no_write(tmp_path: Path):
    store = feature_store()
    held = QUESTION | {"options": ["Hold until ACME-3 lands", "Hold until ACME-9 lands", "Go on"]}
    with pytest.raises(Refusal) as refusal:
        Ask(store).apply(["ACME-1", "--file", filed(tmp_path, held), *TEAM])
    assert str(refusal.value) == (
        "an option names ACME-3, ACME-9, which no story of this feature is; offer only what deckhand can carry out"
    )
    assert puts(store) == []


def test_an_option_naming_a_story_of_the_feature_is_recorded(tmp_path: Path):
    store = feature_store()
    held = QUESTION | {"options": ["Hold until ACME-2 merges", "Go on"]}
    Ask(store).apply(["ACME-1", "--file", filed(tmp_path, held), *TEAM])
    assert [r.kind for r in store.records("s1")] == [asks.QUESTION]


def test_ask_context_names_what_an_option_may_offer(capsys: pytest.CaptureFixture[str]):
    Ask(feature_store()).context(["ACME-1", *TEAM])
    assert f"options: {asks.OPTIONS_RULE}" in capsys.readouterr().out.splitlines()
    assert listing(feature_store(), capsys)["options"] == asks.OPTIONS_RULE


@pytest.mark.parametrize("option", ["Waive it; lint and test are the checks", "Record the waiver so checks run lint"])
def test_an_option_offering_a_waiver_is_refused_with_no_write(tmp_path: Path, option: str):
    store = feature_store()
    with pytest.raises(Refusal) as refusal:
        Ask(store).apply(["ACME-1", "--file", filed(tmp_path, QUESTION | {"options": [option, "Go on"]}), *TEAM])
    assert str(refusal.value) == "a question offers no waiver; deckhand has none a hand can ask for"
    assert puts(store) == []


def test_an_option_waiving_something_other_than_checks_is_recorded(tmp_path: Path):
    store = feature_store()
    asked = QUESTION | {"options": ["Waive the line-length rule here", "Wrap the line"]}
    Ask(store).apply(["ACME-1", "--file", filed(tmp_path, asked), *TEAM])
    assert [r.kind for r in store.records("s1")] == [asks.QUESTION]


def test_a_hands_plain_message_is_told_to_the_captain_and_asks_the_person_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    store = feature_store()
    path = filed(tmp_path, "The import needs\na queue table first.", "note.md")
    Ask(store).apply(["ACME-1", "--say", "--file", path, *TEAM])
    records = store.records("s1")
    assert asks.said(records) == ["The import needs a queue table first."]
    for rows in ("stories", "team_stories"):
        [(_, line)] = watch.notes({rows: [{"ref": "ACME-1", "said": asks.said(records)}]})
        assert line == "deckhand: ACME-1's hand says: The import needs a queue table first."
    assert queue.for_person({"id": "s1", "identifier": "ACME-1", "title": "One", "state": "Todo"}, records, 2) == []


def test_an_empty_message_is_refused_with_no_write(tmp_path: Path):
    store = feature_store()
    store.writes.clear()
    with pytest.raises(Refusal, match="^the message is empty$"):
        Ask(store).apply(["ACME-1", "--say", "--file", filed(tmp_path, " \n", "note.md"), *TEAM])
    assert puts(store) == []


def test_a_message_over_the_limit_is_refused_with_no_write(tmp_path: Path):
    store = feature_store()
    store.writes.clear()
    long = filed(tmp_path, "x" * (asks.SAY_LIMIT + 1), "note.md")
    with pytest.raises(Refusal, match="^the message is 2001 characters; at most 2000$"):
        Ask(store).apply(["ACME-1", "--say", "--file", long, *TEAM])
    assert puts(store) == []


def test_a_message_keeps_an_answer_not_yet_delivered():
    store = feature_store()
    store.put_record("s1", asks.hand_start({"id": "s1", "identifier": "ACME-1"}, [], queue.STORY_HAND))
    store.put_record("s1", asks.question_record("s1", QUESTION))
    store.put_record("s1", Record(asks.ANSWER, QID, "1", "person:s", {"answer": "Redis"}))
    store.put_record("s1", asks.said_record("s1", "Also, a table is missing.", store.records("s1")))
    assert [r.kind for r in asks.wakes_due(store.records("s1"), "s1")] == [asks.ANSWER]


def test_a_hand_keeps_telling_the_captain_through_its_own_later_records():
    store = feature_store()
    store.put_record("s1", asks.hand_start({"id": "s1", "identifier": "ACME-1"}, [], queue.STORY_HAND))
    store.put_record("s1", asks.said_record("s1", "It needs a table.", store.records("s1")))
    store.put_record("s1", Record("checks", "s1", "c1", "hand", {"passed": True}))
    assert asks.telling(store.records("s1")) is not None
    store.put_record("s1", asks.said_record("s1", "Build it here.", store.records("s1"), asks.REPLIED))
    assert asks.telling(store.records("s1")) is None
