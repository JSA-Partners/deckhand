from __future__ import annotations

import json
from pathlib import Path

import pytest

from deckhand import answers, features, inputs, spikes
from deckhand.step import Refusal
from deckhand.steps.spike import SHAPE, Spike
from deckhand.store.fake import FakeStore
from tests.test_step_stories import P1, TEAM, setup

QUESTION = "Does the queue keep order?"
ANSWER = "Found: yes, per partition.\nVerified: ran it twice.\nUnsettled: behavior under restart."


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def asked(question: str = QUESTION) -> str:
    key = spikes.key(P1, question)
    path = spikes.question_path(answers.state_dir(), key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(question)
    return key


def answer_file(tmp_path: Path, text: str = ANSWER) -> str:
    path = tmp_path / "answer.md"
    path.write_text(text)
    return str(path)


def test_spike_answer_is_a_project_document(tmp_path: Path):
    store, key = setup(), asked()
    before = len(store.writes)
    Spike(store).apply([key, "--file", answer_file(tmp_path), *TEAM])
    assert store.writes[before:] == [("put_document", spikes.answer_id(P1, key))]
    document = store.document(spikes.answer_id(P1, key))
    assert document is not None
    assert (document["title"], document["body"]) == (f"Spike: {QUESTION}", ANSWER)
    feature = features.open_feature(store, "ACME")
    assert feature is not None
    assert [d["id"] for d in spikes.answered(store, feature)] == [spikes.answer_id(P1, key)]


def test_spike_answer_rerun_writes_nothing(tmp_path: Path):
    store, key = setup(), asked()
    path = answer_file(tmp_path)
    Spike(store).apply([key, "--file", path, *TEAM])
    written = list(store.writes)
    Spike(store).apply([key, "--file", path, *TEAM])
    assert store.writes == written


def test_spike_answer_refuses_a_key_nobody_asked(tmp_path: Path):
    store = setup()
    written = list(store.writes)
    with pytest.raises(Refusal, match="no spike ffffffffffff"):
        Spike(store).apply(["ffffffffffff", "--file", answer_file(tmp_path), *TEAM])
    assert store.writes == written


def test_spike_answer_refuses_an_empty_answer(tmp_path: Path):
    store, key = setup(), asked()
    written = list(store.writes)
    with pytest.raises(Refusal, match="answer is empty"):
        Spike(store).apply([key, "--file", answer_file(tmp_path, "  \n"), *TEAM])
    assert store.writes == written


def test_spike_context_prints_the_question_and_the_answer_shape(capsys: pytest.CaptureFixture[str]):
    key = asked()
    Spike(FakeStore()).context([key])
    out = capsys.readouterr().out
    assert QUESTION in out
    for part in ("what was found", "how it was verified", "what could not be settled"):
        assert part in out


def test_a_spike_answer_lists_the_permission_gaps_it_hit(tmp_path: Path):
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState

    store, key = setup(), asked()
    gap = {"event": "PermissionDenied", "tool": "Bash", "command": "gh pr list", "reason": "not allowed"}
    with LocalState(default_path()) as rows:
        rows.put(f"spike-gap:{key}", [gap])
    Spike(store).apply([key, "--file", answer_file(tmp_path), *TEAM])
    document = store.document(spikes.answer_id(P1, key))
    assert document is not None
    assert document["body"] == f"{ANSWER}\n\n## Permission gaps\n- Bash: gh pr list (not allowed)"


def test_a_spike_answer_without_gaps_is_the_answer_alone(tmp_path: Path):
    store, key = setup(), asked()
    Spike(store).apply([key, "--file", answer_file(tmp_path), *TEAM])
    document = store.document(spikes.answer_id(P1, key))
    assert document is not None
    assert document["body"] == ANSWER


def test_spike_context_names_the_hands_input_folder(hand_in, capsys: pytest.CaptureFixture[str]):
    key = asked()
    line = hand_in(key, "spike")
    Spike(FakeStore()).context([key])
    assert capsys.readouterr().out.splitlines()[:2] == [line, inputs.COMMANDS]
    Spike(FakeStore()).context([key, "--json"])
    assert json.loads(capsys.readouterr().out)["spike"] == key


def test_spike_context_json_prints_the_same_facts(capsys: pytest.CaptureFixture[str]):
    key = asked()
    Spike(FakeStore()).context([key])
    text = capsys.readouterr().out
    Spike(FakeStore()).context(["--json", key])
    found = json.loads(capsys.readouterr().out)
    assert found == {"spike": key, "question": QUESTION, "answer_holds": list(SHAPE)}
    assert f"question: {QUESTION}" in text


def test_spike_context_json_names_a_missing_question(capsys: pytest.CaptureFixture[str]):
    Spike(FakeStore()).context(["nokey", "--json"])
    assert json.loads(capsys.readouterr().out)["question"] == "no question is saved for this key"


def test_only_the_owner_saves_a_spike_answer(tmp_path: Path):
    store, key = setup(), asked()
    store.set_project_lead(P1, "viewer-2")
    store.writes.clear()
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        Spike(store).apply([key, "--file", answer_file(tmp_path), *TEAM])
    assert store.writes == []


def test_a_spike_answer_finds_its_feature_by_its_key(tmp_path: Path):
    from tests.test_step_stories import P2, second_feature

    store, key = setup(), asked()
    second_feature(store)
    Spike(store).apply([key, "--file", answer_file(tmp_path), *TEAM])
    assert store.document(spikes.answer_id(P1, key)) is not None
    assert store.document(spikes.answer_id(P2, key)) is None
    store.writes.clear()
    with pytest.raises(Refusal, match="^no spike nope was asked in an open feature you plan$"):
        Spike(store).apply(["nope", "--file", answer_file(tmp_path), *TEAM])
    assert store.writes == []
