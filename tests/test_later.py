from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import answers, close, decisions, fleet, later, queue, signoff, status, versions
from deckhand.queue import Item
from deckhand.records import Record
from deckhand.steps.captain import Captain
from deckhand.steps.decide import Decide
from deckhand.steps.hook import Hook
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.shell import Shell
from tests.test_decisions import reviewed_in_tuicr, store_with
from tests.test_feature_approval import P1
from tests.test_status import AT, snapshot, write
from tests.test_step_captain import NOW, beat
from tests.test_step_decide import (
    TEAM,
    ask,
    ask_prompt,
    closed_alpha,
    feature_store,
    prompting_spike,
    record_answer,
)
from tests.test_step_hand import clone

__all__ = ["clone"]


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("DECKHAND_ROLE", raising=False)
    return tmp_path / "state"


def item(kind: str, ref: str, next: list[str], rank: int = 0) -> Item:
    return Item(kind, rank, ref, ref, AT, 0, [f"{ref} waits"], next)


OTHER = item("question", "ACME-9", ["decide context question q9 --story ACME-9"], rank=4)
SIGNING = item(signoff.KIND, "ACME-1", ["/deckhand:signoff ACME-1"])


def shown(top: Item) -> None:
    write(answers.state_dir(), snapshot([top, OTHER]))
    beat(NOW)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DECKHAND_ROLE", "captain")
        Captain(Shell(), clock=lambda: NOW).context([])


def facts(capsys: pytest.CaptureFixture[str]) -> dict:
    capsys.readouterr()
    Captain(Shell(), clock=lambda: NOW).context(["--json"])
    return json.loads(capsys.readouterr().out)


def top(capsys: pytest.CaptureFixture[str]) -> list[str]:
    found = facts(capsys)["top"]
    return found["next"] if found else []


def said(monkeypatch: pytest.MonkeyPatch, prompt: str = "Carry on with the release notes.") -> None:
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"prompt": prompt})))
    Hook().apply(["start"])


def assert_held(capsys: pytest.CaptureFixture[str]) -> None:
    found = facts(capsys)
    assert found["top"]["next"] == OTHER.next
    assert found["put_off"] == []
    assert found["end"].startswith("2 need you")


def asked_with(kind: str, pin: decisions.Pin, state: Path) -> decisions.Pending:
    pin = replace(pin, item=later.about(kind, [kind, "ACME-1"], pin))
    question = decisions.make_question(kind, pin)
    decisions.save_pending(question, pin, state)
    return decisions.load_pending(question.nonce, state)


def tuicr_asked(state: Path) -> decisions.Pending:
    pin = decisions.Pin("s1", "r1", ["s1"], label="ACME-1 s1", story_labels=["ACME-1 s1"], key="ACME-1")
    return asked_with(signoff.IN_TUICR, pin, state)


def answered(state: Path, pending: decisions.Pending, choice: str) -> None:
    options = [{"label": o, "description": d} for o, d in zip(pending.options, pending.descriptions, strict=True)]
    record_answer(state, {"question": pending.question, "options": options, "multiSelect": False}, choice)


def test_later_on_tuicr_holds_the_sign_off_until_the_next_message(state, monkeypatch, capsys):
    shown(SIGNING)
    store = store_with("s1")
    reviewed_in_tuicr(store)
    pending = tuicr_asked(state)
    answered(state, pending, signoff.LATER)
    Decide(store).apply([pending.nonce, *TEAM])
    assert_held(capsys)
    assert top(capsys) == OTHER.next
    said(monkeypatch)
    assert top(capsys) == SIGNING.next


def test_back_on_a_sign_off_holds_it_until_the_next_message(state, monkeypatch, capsys):
    shown(SIGNING)
    store = store_with("s1")
    pin = decisions.Pin("s1", "c2:v1", ["s1"], label="ACME-1 s1", key="ACME-1")
    pending = asked_with(signoff.KIND, replace(pin, options=[signoff.NOT_YET, signoff.BACK]), state)
    answered(state, pending, signoff.BACK)
    Decide(store).apply([pending.nonce, *TEAM])
    assert_held(capsys)
    said(monkeypatch)
    assert top(capsys) == SIGNING.next


def test_later_on_the_close_question_holds_it_until_the_next_message(state, monkeypatch, capsys):
    closing = item(close.KIND, "Alpha", [f"decide context {close.KIND} {P1}"], rank=1)
    shown(closing)
    ask(state, closed_alpha(), capsys, [close.KIND, P1], close.LATER)
    assert_held(capsys)
    said(monkeypatch)
    assert top(capsys) == closing.next


def customer_item(store: FakeStore) -> None:
    entry = {"item": "Customer export", "customer_data": True, "ask": "Export customer emails?", "name": "Export"}
    data = {"unknowns": [], "new_here": [], "decisions": [entry]}
    store.put_record("s1", Record("stub", "export", "1", versions.MAP_AUTHOR, data))


def test_later_on_a_customer_data_decision_holds_it_until_the_next_message(state, monkeypatch, capsys):
    planning = item("planning", "Alpha", ["/deckhand:feature"], rank=3)
    shown(planning)
    store = feature_store()
    customer_item(store)
    question = ask(state, store, capsys, ["decision-item", "Customer export", "--story", "ACME-1"], "Later")
    assert [o["label"] for o in question["options"]] == ["Discuss first", "Later"]
    assert_held(capsys)
    said(monkeypatch)
    assert top(capsys) == planning.next


def test_a_dismissed_dialog_holds_its_item_once_until_the_next_message(state, monkeypatch, capsys):
    shown(SIGNING)
    reviewed_in_tuicr(store_with("s1"))
    pending = tuicr_asked(state)
    answers.bind(f"toolu_{pending.nonce}", pending.nonce, state)
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert_held(capsys)
    said(monkeypatch)
    assert top(capsys) == SIGNING.next
    assert top(capsys) == SIGNING.next


def test_a_command_wrapper_is_not_the_persons_next_message(state, monkeypatch, capsys):
    shown(SIGNING)
    store = store_with("s1")
    reviewed_in_tuicr(store)
    pending = tuicr_asked(state)
    answered(state, pending, signoff.LATER)
    Decide(store).apply([pending.nonce, *TEAM])
    said(monkeypatch, "<task-notification>deckhand: something needs the person</task-notification>")
    assert top(capsys) == OTHER.next


def test_a_prompt_answered_later_keeps_its_thirty_minute_rule_past_a_message(state, monkeypatch, capsys):
    prompting_spike()
    asked = ask_prompt(capsys)
    record_answer(state, asked["tool_input"]["questions"][0], signoff.LATER)
    Decide(FakeStore()).apply([asked["nonce"]])
    with LocalState(default_path()) as rows:
        before = rows.keyed(fleet.LATER)
    assert list(before) == ["later:1c8696c0"]
    said(monkeypatch)
    with LocalState(default_path()) as rows:
        assert rows.keyed(fleet.LATER) == before


def test_the_captain_watcher_rings_once_the_next_message_lifts_a_hold(monkeypatch, capsys):
    from deckhand import later, status, watch
    from deckhand.steps.watch import Watch
    from tests.test_step_watch import passes

    shown(SIGNING)
    capsys.readouterr()
    with LocalState(default_path()) as rows:
        rows.put(f"{later.ITEM}{status.item_key(SIGNING)}", {"at": AT})
    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: lambda: said(monkeypatch)}, 4)).apply(["captain"])
    assert capsys.readouterr().out == watch.QUEUE + "\n"


def test_a_message_after_a_dismissed_dialog_leaves_its_item_on_top(state, monkeypatch, capsys):
    shown(SIGNING)
    reviewed_in_tuicr(store_with("s1"))
    pending = tuicr_asked(state)
    answers.bind(f"toolu_{pending.nonce}", pending.nonce, state)
    said(monkeypatch)
    assert top(capsys) == SIGNING.next
    assert top(capsys) == SIGNING.next


def test_the_captain_watcher_rings_for_a_lone_item_once_its_hold_lifts(monkeypatch, capsys):
    from deckhand import later, status, watch
    from deckhand.steps.watch import Watch
    from tests.test_step_watch import passes

    write(answers.state_dir(), snapshot([SIGNING]))
    beat(NOW)

    def hold() -> None:
        with LocalState(default_path()) as rows:
            rows.put(f"{later.ITEM}{status.item_key(SIGNING)}", {"at": AT})

    with pytest.raises(StopIteration):
        Watch(sleep=passes({2: hold, 4: lambda: said(monkeypatch)}, 6)).apply(["captain"])
    assert capsys.readouterr().out == watch.QUEUE + "\n"


def test_a_hold_outlasts_the_engines_next_snapshot(clone, state, monkeypatch, capsys):
    from tests.test_queue import summarized
    from tests.test_step_captain import engine_wrote, owned

    store = owned()
    summarized(store, "s1", "c2")
    engine_wrote(store)
    assert top(capsys) == SIGNING.next
    pending = tuicr_asked(state)
    answered(state, pending, signoff.LATER)
    Decide(store).apply([pending.nonce, *TEAM])
    engine_wrote(store)
    found = facts(capsys)
    assert found["top"] is None and found["brief"].startswith("## ● ACME-1 needs you")
    said(monkeypatch)
    assert top(capsys) == SIGNING.next


CLOSING = item(close.KIND, "Alpha", [f"decide context {close.KIND} {P1}"], rank=1)
PROMPTING = item(queue.PROMPT, "ACME-2", ["decide context prompt 1c8696c0"])


@pytest.mark.parametrize("newer", [SIGNING, PROMPTING])
def test_the_asked_item_is_held_when_another_reaches_the_top_before_the_answer(state, capsys, newer):
    shown(CLOSING)
    write(answers.state_dir(), snapshot([newer, CLOSING, OTHER]))
    ask(state, closed_alpha(), capsys, [close.KIND, P1], close.LATER)
    with LocalState(default_path()) as rows:
        assert later.held(rows) == {status.item_key(CLOSING)}


def test_a_message_that_opens_with_a_paste_lifts_a_hold(state, monkeypatch, capsys):
    shown(SIGNING)
    store = store_with("s1")
    reviewed_in_tuicr(store)
    pending = tuicr_asked(state)
    answered(state, pending, signoff.LATER)
    Decide(store).apply([pending.nonce, *TEAM])
    assert top(capsys) == OTHER.next
    said(monkeypatch, '<pasted_content id="1">Traceback</pasted_content> Why does this fail?')
    assert top(capsys) == SIGNING.next


PLANNING = item("planning", "Alpha", ["/deckhand:feature"], rank=3)


def test_a_decision_asked_in_a_feature_run_holds_its_own_item(state, capsys):
    write(answers.state_dir(), snapshot([SIGNING, PLANNING, OTHER]))
    beat(NOW)
    assert top(capsys) == SIGNING.next
    store = feature_store()
    customer_item(store)
    ask(state, store, capsys, ["decision-item", "Customer export", "--story", "ACME-1"], "Later")
    with LocalState(default_path()) as rows:
        assert later.held(rows) == {status.item_key(PLANNING)}


def test_an_unreadable_pending_is_dropped_and_the_dismissal_after_it_still_holds(state, monkeypatch, capsys):
    shown(SIGNING)
    reviewed_in_tuicr(store_with("s1"))
    pending = tuicr_asked(state)
    old = state / decisions.PENDING / "00000000.json"
    body = json.loads((state / decisions.PENDING / f"{pending.nonce}.json").read_text())
    old.write_text(json.dumps(body | {"nonce": "00000000", "screens": {}}))
    answers.bind("toolu_old", "00000000", state)
    answers.bind(f"toolu_{pending.nonce}", pending.nonce, state)
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert_held(capsys)
    assert not old.exists()


@pytest.mark.parametrize(("ref", "held"), [("ACME-1", False), ("Alpha", True)])
def test_a_finding_falls_back_to_the_planning_item_only_for_its_own_feature(capsys, ref, held):
    shown(PLANNING)
    pin = decisions.Pin("f9", "1", ["s1"], key=ref)
    for kind in ("finding", "review-cap"):
        found = later.about(kind, [kind, ref, "--finding", "f9"], pin)
        assert found == (status.item_key(PLANNING) if held else "")
