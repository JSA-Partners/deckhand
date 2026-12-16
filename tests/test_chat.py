from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from deckhand import chat
from deckhand.store.local import default_path
from deckhand.store.state import LocalState


def typed(text: str, uuid: str, source: str = "typed") -> dict:
    return {
        "type": "user",
        "uuid": uuid,
        "isSidechain": False,
        "message": {"role": "user", "content": text},
        "origin": {"kind": "human"},
        "promptSource": source,
        "permissionMode": "default",
    }


def said_by_captain(text: str, uuid: str) -> dict:
    content = [{"type": "text", "text": text}]
    return {"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": content}}


def dialog(tool_use_id: str, uuid: str) -> dict:
    tool_use = {"type": "tool_use", "id": tool_use_id, "name": "AskUserQuestion", "input": {"questions": []}}
    return {"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": [tool_use]}}


def answer(tool_use_id: str, uuid: str, error: bool = False) -> dict:
    block = {"tool_use_id": tool_use_id, "type": "tool_result", "content": "answered"}
    row = {"type": "user", "uuid": uuid, "message": {"role": "user", "content": [block]}}
    if error:
        block["is_error"] = True
        row["toolUseResult"] = "Error: denied"
    else:
        row["toolUseResult"] = {"questions": [], "answers": {"Q?": "Not yet"}, "annotations": {}}
    return row


def write(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_said_returns_only_the_persons_typed_words_since_the_last_dialog(tmp_path: Path):
    path = write(
        tmp_path,
        [
            said_by_captain("Sign off ACME-2?", "a1"),
            dialog("toolu_1", "a2"),
            answer("toolu_1", "u1"),
            typed("Use a CI matrix", "u2"),
            said_by_captain("A matrix runs each version as its own job.", "a3"),
            typed("for both", "u3"),
        ],
    )
    assert chat.said(str(path)) == "Use a CI matrix\nfor both"


def test_said_skips_tool_results_meta_rows_and_command_wrappers(tmp_path: Path):
    wrapper = typed("<command-message>deckhand:captain</command-message>", "u1") | {"promptSource": None}
    meta = {"type": "user", "uuid": "u2", "isMeta": True, "message": {"role": "user", "content": "(skill text)"}}
    reminder = meta | {"uuid": "u3", "message": {"role": "user", "content": "<system-reminder>x</system-reminder>"}}
    notice = typed("<task-notification>done</task-notification>", "u4", "system")
    notice["origin"] = {"kind": "task-notification", "producer": "session-task"}
    bash = {"type": "user", "uuid": "u5", "message": {"role": "user", "content": [{"type": "tool_result"}]}}
    hook = {"type": "user", "uuid": "u6", "message": {"role": "user", "content": "Stop hook feedback: x"}}
    suggested = typed("Sign it off", "u7", "suggestion_accepted")
    rows = [wrapper, meta, reminder, notice, bash, hook, suggested, typed("Use a CI matrix", "u8")]
    assert chat.said(str(write(tmp_path, rows))) == "Use a CI matrix"


def test_words_before_the_last_answered_dialog_are_never_offered_again(tmp_path: Path):
    rows = [typed("old words", "u1"), dialog("toolu_1", "a1"), answer("toolu_1", "u2")]
    assert chat.said(str(write(tmp_path, rows))) == ""


def test_a_denied_dialog_keeps_the_words_for_the_retry(tmp_path: Path):
    rows = [typed("Use a CI matrix", "u1"), dialog("toolu_1", "a1"), answer("toolu_1", "u2", error=True)]
    assert chat.said(str(write(tmp_path, rows))) == "Use a CI matrix"


def test_a_row_recorded_twice_counts_once(tmp_path: Path):
    rows = [typed("Use a CI matrix", "u1"), typed("Use a CI matrix", "u1")]
    assert chat.said(str(write(tmp_path, rows))) == "Use a CI matrix"


def test_an_unreadable_transcript_gives_no_words(tmp_path: Path):
    assert chat.said(str(tmp_path / "missing.jsonl")) == ""
    (tmp_path / "bad.jsonl").write_text("not json\n[1]\n")
    assert chat.said(str(tmp_path / "bad.jsonl")) == ""


def test_malformed_rows_are_skipped_and_the_rest_still_read(tmp_path: Path):
    odd = [
        {"type": "user", "uuid": ["u"], "message": "text"},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "AskUserQuestion", "id": [1]}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": {"a": 1}}]}},
        typed("Use a CI matrix", "u1") | {"message": None},
    ]
    path = write(tmp_path, [*odd, typed("for both", "u2")])
    path.write_bytes(path.read_bytes() + b"\xff\xfe{\n" + b"[" * 100000 + b"\n")
    assert chat.said(str(path)) == "for both"


@pytest.mark.parametrize(("role", "kind", "want"), [("captain", "sign-off", "for both"), ("captain", "finding", "")])
def test_offered_reads_the_kept_captain_transcript(monkeypatch, tmp_path: Path, role: str, kind: str, want: str):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", role)
    chat.keep("s", str(write(tmp_path, [typed("for both", "u1")])))
    assert chat.offered(kind) == want


def test_a_plain_session_is_offered_no_words(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("DECKHAND_ROLE", raising=False)
    chat.keep("s", str(write(tmp_path, [typed("for both", "u1")])))
    assert chat.offered("sign-off") == ""
    with LocalState(default_path()) as rows:
        assert rows.get(chat.TRANSCRIPT) == {"session_id": "s", "path": str(tmp_path / "s.jsonl")}


def relay(tool_use_id: str, uuid: str) -> dict:
    command = {"command": "deckhand signoff apply ACME-1 reply"}
    tool_use = {"type": "tool_use", "id": tool_use_id, "name": "Bash", "input": command}
    return {"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": [tool_use]}}


def skill(ref: str, uuid: str) -> dict:
    content = [{"type": "text", "text": f"# Sign-off {ref}\n\nAbove: where the sign-off stands."}]
    return {"type": "user", "uuid": uuid, "isMeta": True, "message": {"role": "user", "content": content}}


def shown(ref: str, uuid: str) -> dict:
    tool_use = {"type": "tool_use", "id": uuid, "name": "Bash", "input": {"command": f"deckhand signoff context {ref}"}}
    return {"type": "assistant", "uuid": uuid, "message": {"role": "assistant", "content": [tool_use]}}


@pytest.fixture
def captain_chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")

    def sent(ref: str, *rows: dict) -> str:
        chat.keep("sess", str(write(tmp_path, list(rows))))
        words, session = chat.typed_since(ref)
        assert session == "sess"
        return words

    return sent


@pytest.mark.parametrize("show", [skill, shown])
def test_a_reply_is_every_message_typed_since_the_story_was_shown(captain_chat, show):
    before, after = typed("What is next?", "u1"), [typed("Why this name?", "u2"), typed("Add a test.", "u3")]
    assert captain_chat("ACME-1", before, show("ACME-1", "a1"), *after) == "Why this name?\nAdd a test."


def test_a_reply_never_carries_what_was_said_about_another_story(captain_chat):
    first = [skill("ACME-1", "a1"), typed("Let me think.", "u1")]
    other = [skill("ACME-9", "a2"), typed("On ACME-9, drop the cache.", "u2"), typed("And its tests.", "u3")]
    assert captain_chat("ACME-9", *first, *other) == "On ACME-9, drop the cache.\nAnd its tests."
    back = [*first, *other, typed("Back to ACME-1: why this name?", "u4")]
    assert captain_chat("ACME-1", *back) == "Back to ACME-1: why this name?"
    again = [*back, shown("ACME-1", "a3"), typed("Then why not subtotal?", "u5"), typed("Or sum.", "u6")]
    assert captain_chat("ACME-1", *again) == "Then why not subtotal?\nOr sum."


def test_a_second_reply_before_the_next_answer_is_the_newest_message_alone(captain_chat):
    rows = [skill("ACME-1", "a1"), typed("Why?", "u1"), relay("toolu_1", "a2"), answer("toolu_1", "u2")]
    assert captain_chat("ACME-1", *rows) == ""
    rows += [typed("How is the epic going?", "u3"), typed("Also bump the version.", "u4")]
    assert captain_chat("ACME-1", *rows) == "Also bump the version."


def test_a_reply_is_the_last_message_alone_and_is_never_sent_twice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    rows = [typed("What is next?", "u1"), typed("Why this name?", "u2")]
    chat.keep("sess", str(write(tmp_path, rows)))
    assert chat.typed_since("ACME-1") == ("Why this name?", "sess")
    rows += [relay("toolu_1", "a1"), answer("toolu_1", "u3")]
    write(tmp_path, rows)
    assert chat.typed_since("ACME-1") == ("", "sess")
    write(tmp_path, [*rows, typed("And why not subtotal?", "u4")])
    assert chat.typed_since("ACME-1") == ("And why not subtotal?", "sess")


def test_a_refused_reply_keeps_the_words(tmp_path: Path):
    rows = [typed("Why this name?", "u1"), relay("toolu_1", "a1"), answer("toolu_1", "u2", error=True)]
    assert chat.said(str(write(tmp_path, rows))) == "Why this name?"
