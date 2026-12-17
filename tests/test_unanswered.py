from __future__ import annotations

import json
from pathlib import Path

import pytest

from deckhand import answers, unanswered
from tests.test_chat import answer, dialog, said_by_captain, typed, write
from tests.test_hook import asked, pending_for, reason, run

QUESTION = typed("is it the same for an empty file?", "u1")
CALL = dialog("toolu_1", "a9")


@pytest.fixture(autouse=True)
def captain(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    monkeypatch.setattr(unanswered, "WAIT", 0.0)
    pending_for(tmp_path, "abcd1234", "Q?", ["Done", "Later"])
    path = tmp_path / "pending" / "abcd1234.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"kind": "crew-join"}))


def ask(monkeypatch, path: object) -> None:
    payload = asked("tuicr", ["Done", "Later"]) | {"transcript_path": str(path), "session_id": "s"}
    assert run(monkeypatch, ["ask"], payload) == 0


def thought(text: str, uuid: str) -> dict:
    content = [{"type": "thinking", "thinking": text}]
    return {"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": content}}


def test_a_dialog_over_an_unanswered_message_is_refused_once(monkeypatch, tmp_path: Path, capsys):
    path = write(tmp_path, [said_by_captain("Hello.", "a1"), QUESTION, thought("Yes, it is.", "a2"), CALL])
    ask(monkeypatch, path)
    assert reason(capsys) == unanswered.REASON
    assert answers.bound("toolu_1", tmp_path) is None
    ask(monkeypatch, path)
    assert capsys.readouterr().out == ""
    assert answers.bound("toolu_1", tmp_path) == "abcd1234"


def test_the_next_unanswered_message_is_refused_again(monkeypatch, tmp_path: Path, capsys):
    ask(monkeypatch, write(tmp_path, [QUESTION, CALL]))
    reason(capsys)
    ask(monkeypatch, write(tmp_path, [QUESTION, typed("and a missing one?", "u2"), CALL]))
    assert reason(capsys) == unanswered.REASON


SIDE = said_by_captain("From a reviewer.", "a3") | {"isSidechain": True}


@pytest.mark.parametrize(
    ("rows", "refused"),
    [
        ([QUESTION, said_by_captain("Yes.", "a2"), CALL], False),
        ([QUESTION, said_by_captain("  ", "a2"), CALL], True),
        ([QUESTION, SIDE, CALL], True),
        ([typed("<command-name>/deckhand:captain</command-name>", "u1"), CALL], False),
        ([typed("deckhand: something needs the person", "u1", "system"), CALL], False),
        ([said_by_captain("Hi.", "a1"), dialog("toolu_0", "a2"), answer("toolu_0", "u1"), CALL], False),
        ([QUESTION], False),
    ],
    ids=["text", "blank text", "a reviewer's text", "a command", "a wake", "a dialog's answer", "no dialog row"],
)
def test_only_a_typed_message_without_text_after_it_is_refused(
    monkeypatch, tmp_path: Path, capsys, rows: list[dict], refused: bool
):
    ask(monkeypatch, write(tmp_path, rows))
    assert (capsys.readouterr().out != "") is refused


def test_the_hook_reads_again_until_the_dialogs_own_row_is_written(monkeypatch, tmp_path: Path, capsys):
    path = write(tmp_path, [QUESTION])
    waits = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            with path.open("a") as handle:
                handle.writelines(json.dumps(row) + "\n" for row in (said_by_captain("Yes.", "a2"), CALL))

    monkeypatch.setattr(unanswered, "WAIT", 2.0)
    monkeypatch.setattr(unanswered.time, "sleep", sleep)
    ask(monkeypatch, path)
    assert capsys.readouterr().out == "" and len(waits) == 2


def test_an_unreadable_transcript_or_state_allows_the_dialog(monkeypatch, tmp_path: Path, capsys):
    ask(monkeypatch, tmp_path / "gone.jsonl")
    assert capsys.readouterr().out == ""
    path = write(tmp_path, [QUESTION, CALL])
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(unanswered, "default_path", lambda: tmp_path / "file" / "state.db")
    ask(monkeypatch, path)
    assert capsys.readouterr().out == ""


def test_a_session_that_is_not_the_captain_is_never_refused(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.delenv("DECKHAND_ROLE")
    ask(monkeypatch, write(tmp_path, [QUESTION, CALL]))
    assert capsys.readouterr().out == ""
