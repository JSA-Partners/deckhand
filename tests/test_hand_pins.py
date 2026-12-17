from __future__ import annotations

from pathlib import Path

from deckhand import answers, decisions, features, hand_pins, screen, spikes, timebox, wording
from deckhand.steps.decide import USAGE
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests.test_step_decide import box_row, feature_store, prompting_spike


def test_a_box_question_names_the_spike():
    store = feature_store()
    with LocalState(default_path()) as rows:
        rows.put(timebox.ROW.format(key="k1"), box_row("k1"))
    spikes.save_name(answers.state_dir(), "k1", "Queue order")
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    held = hand_pins.box_pin(store, feature, "k1")
    assert wording.chat(timebox.KIND, held)[0] == "Queue order spike"
    assert decisions.make_question(timebox.KIND, held).text == "Give the Queue order spike another box?"


def test_a_prompt_question_names_the_spike():
    prompting_spike()
    spikes.save_name(answers.state_dir(), "k1", "Queue order")
    held = hand_pins.prompt_pin("1c8696c0", USAGE, lambda ref: None)
    question = decisions.make_question("prompt", held)
    assert question.text == "Answered the permission prompt of the Queue order spike?"


def test_a_stalled_spikes_chat_names_the_spike():
    prompting_spike()
    spikes.save_name(answers.state_dir(), "k1", "Queue order")
    held = hand_pins.stalled_spike("k1")
    assert wording.chat("stalled", held)[0] == "Queue order spike"


def test_a_prompt_with_no_tool_names_the_prompts_own_words():
    prompting_spike()
    note = {"event": "Notification", "tool": "", "command": "", "reason": "Claude needs network access"}
    with LocalState(default_path()) as rows:
        rows.put("spike-gap:k1", [note])
    held = hand_pins.prompt_pin("1c8696c0", USAGE, lambda ref: None)
    assert held.chat == ["Claude needs network access", "claude attach 1c8696c0"]


def test_the_attach_line_stays_under_a_command_too_long_for_the_dialog():
    prompting_spike()
    note = {"event": "Notification", "tool": "Bash", "command": "x" * 3000, "reason": ""}
    with LocalState(default_path()) as rows:
        rows.put("spike-gap:k1", [note])
    held = hand_pins.prompt_pin("1c8696c0", USAGE, lambda ref: None)
    found = screen.fit("Answered?", held.chat, screen.ranks(held.chat), Path("/s/a.txt"))
    assert found.lines[0].startswith("Bash: xxx") and found.lines[-1] == "claude attach 1c8696c0"
    assert found.cut == [0]
