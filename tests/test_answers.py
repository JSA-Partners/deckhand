from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from deckhand import answers
from deckhand.step import Refusal

SPIKE_RESPONSE = {
    "questions": [
        {
            "question": "Spike 1, second question: type anything in Other.",
            "header": "Spike 1",
            "options": [
                {"label": "Gamma", "description": "Option Gamma."},
                {"label": "Delta", "description": "Option Delta."},
            ],
            "multiSelect": False,
        }
    ],
    "answers": {"Spike 1, second question: type anything in Other.": "Omicron"},
    "annotations": {},
}


def hook_input(*pairs: tuple[str, str, str], tool_use_id: str = "toolu_1") -> dict:
    return {
        "session_id": "s1",
        "tool_use_id": tool_use_id,
        "tool_response": {
            "questions": [{"question": q, "header": h} for h, q, _ in pairs],
            "answers": {q: a for _, q, a in pairs},
        },
    }


def asked(state: Path, nonce: str, question: str, tool_use_id: str = "toolu_1") -> None:
    folder = state / answers.PENDING
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{nonce}.json").write_text(json.dumps({"nonce": nonce, "question": question}))
    answers.bind(tool_use_id, nonce, state)


def test_record_keeps_only_bound_questions(tmp_path: Path):
    asked(tmp_path, "abcd1234", "Pick?")
    answers.record(hook_input(("Pick", "Pick?", "Alpha"), ("Other", "Free?", "x")), tmp_path)
    lines = (tmp_path / answers.FILE).read_text().splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["nonce"] == "abcd1234"
    assert row["answer"] == "Alpha"
    assert row["session_id"] == "s1" and row["tool_use_id"] == "toolu_1"


@pytest.mark.parametrize(("role", "recorded"), [("captain", "captain"), ("hand", "hand"), (None, "plain")])
def test_hook_answer_records_the_sessions_role(tmp_path: Path, monkeypatch, role: str | None, recorded: str):
    if role is not None:
        monkeypatch.setenv("DECKHAND_ROLE", role)
    asked(tmp_path, "abcd1234", "Pick?")
    answers.record(hook_input(("Pick", "Pick?", "Alpha")), tmp_path)
    assert json.loads((tmp_path / answers.FILE).read_text())["role"] == recorded
    assert answers.find("abcd1234", "Pick?", tmp_path).role == recorded


def test_a_row_without_a_role_reads_as_plain(tmp_path: Path):
    row = {"nonce": "abcd1234", "question": "Pick?", "answer": "Alpha"}
    (tmp_path / answers.FILE).write_text(json.dumps(row) + "\n")
    (tmp_path / answers.FILE).chmod(0o600)
    assert answers.find("abcd1234", "Pick?", tmp_path).role == "plain"


def test_record_creates_owner_only_files(tmp_path: Path):
    state = tmp_path / "state"
    asked(state, "abcd1234", "Pick?")
    answers.record(hook_input(("Pick", "Pick?", "Alpha")), state)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE((state / answers.FILE).stat().st_mode) == 0o600
    assert stat.S_IMODE((state / answers.ASKED).stat().st_mode) == 0o700
    assert stat.S_IMODE((state / answers.ASKED / "toolu_1").stat().st_mode) == 0o600


def test_find_returns_typed_other_answer(tmp_path: Path):
    asked(tmp_path, "abcd1234", "Pick?")
    answers.record(hook_input(("Pick", "Pick?", "Omicron")), tmp_path)
    found = answers.find("abcd1234", "Pick?", tmp_path)
    assert found is not None
    assert found.answer == "Omicron" and found.question == "Pick?"


def test_find_never_matches_a_row_of_another_nonce(tmp_path: Path):
    assert answers.find("abcd1234", "Pick?", tmp_path) is None
    asked(tmp_path, "11111111", "Pick?")
    answers.record(hook_input(("Pick", "Pick?", "A")), tmp_path)
    assert answers.find("abcd1234", "Pick?", tmp_path) is None


def test_find_refuses_world_readable_file(tmp_path: Path):
    asked(tmp_path, "abcd1234", "Pick?")
    answers.record(hook_input(("Pick", "Pick?", "A")), tmp_path)
    path = tmp_path / answers.FILE
    path.chmod(0o644)
    with pytest.raises(Refusal, match=str(path)):
        answers.find("abcd1234", "Pick?", tmp_path)


def test_find_uses_only_the_first_row_for_a_nonce(tmp_path: Path):
    asked(tmp_path, "abcd1234", "Pick?")
    answers.record(hook_input(("Pick", "Pick?", "Alpha")), tmp_path)
    answers.record(hook_input(("Pick", "Pick?", "Beta")), tmp_path)
    assert answers.find("abcd1234", "Pick?", tmp_path).answer == "Alpha"


def test_find_refuses_when_the_recorded_question_differs(tmp_path: Path):
    asked(tmp_path, "abcd1234", "Reworded?")
    answers.record(hook_input(("Pick", "Reworded?", "Alpha")), tmp_path)
    with pytest.raises(Refusal, match="abcd1234"):
        answers.find("abcd1234", "Pick?", tmp_path)


def test_record_skips_a_question_without_an_answer(tmp_path: Path):
    asked(tmp_path, "abcd1234", "Pick?")
    payload = hook_input(("Pick", "Pick?", "x"))
    payload["tool_response"]["answers"] = {}
    answers.record(payload, tmp_path)
    assert answers.find("abcd1234", "Pick?", tmp_path) is None


def test_captured_spike_response_round_trips(tmp_path: Path):
    response = json.loads(json.dumps(SPIKE_RESPONSE))
    question = SPIKE_RESPONSE["questions"][0]["question"]
    asked(tmp_path, "0a1b2c3d", question, "toolu_s")
    answers.record({"session_id": "s", "tool_use_id": "toolu_s", "tool_response": response}, tmp_path)
    assert answers.find("0a1b2c3d", question, tmp_path).answer == "Omicron"


def test_bind_keeps_the_nonce_for_its_tool_call(tmp_path: Path):
    assert answers.bound("toolu_1", tmp_path) is None
    answers.bind("toolu_1", "abcd1234", tmp_path)
    assert answers.bound("toolu_1", tmp_path) == "abcd1234"
    assert answers.bound("toolu_2", tmp_path) is None


@pytest.mark.parametrize("tool_use_id", ["", "../x", "toolu 1", "a/b"])
def test_bind_refuses_a_tool_use_id_that_is_no_file_name(tmp_path: Path, tool_use_id: str):
    with pytest.raises(Refusal, match="tool_use_id"):
        answers.bind(tool_use_id, "abcd1234", tmp_path)
    assert answers.bound(tool_use_id, tmp_path) is None


def test_an_identical_question_asked_again_takes_the_new_answer(tmp_path: Path):
    asked(tmp_path, "aaaa1111", "Finished reviewing ACME-2 in tuicr?", "toolu_1")
    answers.record(
        hook_input(("tuicr", "Finished reviewing ACME-2 in tuicr?", "Later"), tool_use_id="toolu_1"), tmp_path
    )
    asked(tmp_path, "bbbb2222", "Finished reviewing ACME-2 in tuicr?", "toolu_2")
    answers.record(
        hook_input(("tuicr", "Finished reviewing ACME-2 in tuicr?", "Done"), tool_use_id="toolu_2"), tmp_path
    )
    assert answers.find("bbbb2222", "Finished reviewing ACME-2 in tuicr?", tmp_path).answer == "Done"
    assert answers.find("aaaa1111", "Finished reviewing ACME-2 in tuicr?", tmp_path).answer == "Later"


def test_two_deckhand_dialogs_in_one_call_each_bind(tmp_path: Path):
    asked(tmp_path, "aaaa1111", "Sign off ACME-1?")
    asked(tmp_path, "bbbb2222", "Sign off ACME-2?")
    answers.record(
        hook_input(("Sign off", "Sign off ACME-2?", "Not yet"), ("Sign off", "Sign off ACME-1?", "Sign off")), tmp_path
    )
    assert answers.find("aaaa1111", "Sign off ACME-1?", tmp_path).answer == "Sign off"
    assert answers.find("bbbb2222", "Sign off ACME-2?", tmp_path).answer == "Not yet"


def test_an_answer_with_no_binding_is_not_recorded(tmp_path: Path, capsys):
    folder = tmp_path / answers.PENDING
    folder.mkdir()
    (folder / "abcd1234.json").write_text(json.dumps({"nonce": "abcd1234", "question": "SECRET?"}))
    answers.record(hook_input(("Sign off", "SECRET?", "hunter2")), tmp_path)
    assert not (tmp_path / answers.FILE).exists()
    err = capsys.readouterr().err
    assert err.splitlines() == [answers.UNBOUND.format("toolu_1")]
    assert "SECRET" not in err and "hunter2" not in err


def test_a_foreign_dialog_is_not_recorded_and_says_nothing(tmp_path: Path, capsys):
    answers.record(hook_input(("Scope", "Which scope?", "Wide")), tmp_path)
    assert not (tmp_path / answers.FILE).exists()
    assert capsys.readouterr().err == ""


def transcript(tmp_path: Path, texts: list[str]) -> Path:
    path = tmp_path / "t.jsonl"
    lines = [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}, {"type": "tool_use"}]}}
        for text in texts
    ]
    lines.insert(0, {"type": "user", "message": {"content": "hello"}})
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return path


def copied_of(state: Path) -> bool:
    return json.loads((state / answers.FILE).read_text().splitlines()[0])["copied"]


LONG = "a long free text answer that is copied"


def bound_input(state: Path, pair: tuple[str, str, str]) -> dict:
    asked(state, "abcd1234", pair[1])
    return hook_input(pair)


def test_free_text_found_in_recent_assistant_text_is_marked_copied(tmp_path: Path):
    state = tmp_path / "state"
    payload = bound_input(tmp_path / "state", ("Pick", "Pick?", LONG))
    payload["transcript_path"] = str(transcript(tmp_path, ["before " + LONG + " after"]))
    answers.record(payload, state)
    assert copied_of(state) is True
    assert answers.find("abcd1234", "Pick?", state).copied is True


def test_free_text_only_in_an_older_assistant_message_is_not_copied(tmp_path: Path):
    state = tmp_path / "state"
    payload = bound_input(tmp_path / "state", ("Pick", "Pick?", LONG))
    payload["transcript_path"] = str(transcript(tmp_path, [LONG, "a", "b", "c", "d", "e"]))
    answers.record(payload, state)
    assert copied_of(state) is False


def test_short_or_offered_answers_are_not_copied(tmp_path: Path):
    state = tmp_path / "state"
    payload = bound_input(tmp_path / "state", ("Pick", "Pick?", "Approve"))
    payload["tool_response"]["questions"][0]["options"] = [{"label": "Approve"}]
    payload["transcript_path"] = str(transcript(tmp_path, ["Approve Approve Approve Approve"]))
    answers.record(payload, state)
    assert copied_of(state) is False


def test_unreadable_transcript_stores_not_copied_and_one_stderr_line(tmp_path: Path, capsys):
    state = tmp_path / "state"
    payload = bound_input(tmp_path / "state", ("Pick", "Pick?", LONG))
    payload["transcript_path"] = str(tmp_path / "missing.jsonl")
    answers.record(payload, state)
    assert copied_of(state) is False
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_invalid_utf8_in_the_transcript_still_records_the_answer(tmp_path: Path):
    state = tmp_path / "state"
    path = tmp_path / "bad.jsonl"
    path.write_bytes(b"\xff\xfe not json\n")
    payload = bound_input(tmp_path / "state", ("Pick", "Pick?", LONG))
    payload["transcript_path"] = str(path)
    answers.record(payload, state)
    assert answers.find("abcd1234", "Pick?", state).copied is False


def test_deeply_nested_transcript_still_records_the_answer(tmp_path: Path):
    state = tmp_path / "state"
    path = tmp_path / "deep.jsonl"
    path.write_text("[" * 100000 + "]" * 100000 + "\n")
    payload = bound_input(tmp_path / "state", ("Pick", "Pick?", LONG))
    payload["transcript_path"] = str(path)
    answers.record(payload, state)
    assert answers.find("abcd1234", "Pick?", state).copied is False


def test_tool_use_only_rows_do_not_use_up_the_window(tmp_path: Path):
    state = tmp_path / "state"
    path = tmp_path / "t.jsonl"
    rows = [{"type": "assistant", "message": {"content": [{"type": "text", "text": LONG}]}}]
    rows += [{"type": "assistant", "message": {"content": [{"type": "tool_use"}]}}] * 6
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    payload = bound_input(tmp_path / "state", ("Pick", "Pick?", LONG))
    payload["transcript_path"] = str(path)
    answers.record(payload, state)
    assert copied_of(state) is True


def test_find_refuses_a_malformed_nonce(tmp_path: Path):
    with pytest.raises(Refusal, match="not a deckhand nonce"):
        answers.find("../x", "Pick?", tmp_path)
