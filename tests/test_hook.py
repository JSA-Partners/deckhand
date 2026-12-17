from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path

import pytest

from deckhand import answers, cli
from deckhand.steps import hook
from deckhand.store.state import HandRow


def run(monkeypatch: pytest.MonkeyPatch, args: list[str], payload: object) -> int:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    return cli.main(["hook", "apply", *args])


def asked(header: str, labels: list[str], question: str = "Q?", tool_use_id: str | None = "toolu_1") -> dict:
    options = [{"label": x, "description": ""} for x in labels]
    item = {"question": question, "header": header, "options": options, "multiSelect": False}
    payload: dict = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [item]}}
    if tool_use_id is not None:
        payload["tool_use_id"] = tool_use_id
    return payload


def pending_for(state: Path, nonce: str, question: str, options: list[str], at: int = 0, chat: object = ()) -> None:
    folder = state / "pending"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{nonce}.json"
    fields = {"nonce": nonce, "kind": "tuicr", "subject": "s", "version": "v", "stories": ["s1"]}
    fields |= {"question": question, "options": options, "descriptions": [""] * len(options), "chat": chat}
    path.write_text(json.dumps(fields))
    if at:
        os.utime(path, ns=(at, at))


def reason(capsys) -> str:
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    return out["permissionDecisionReason"]


def answered(labels_and_answers: list[tuple[str, str]], tool_use_id: str = "toolu_1") -> dict:
    return {
        "session_id": "s",
        "tool_use_id": tool_use_id,
        "tool_response": {
            "questions": [{"question": q, "header": "tuicr"} for q, _ in labels_and_answers],
            "answers": dict(labels_and_answers),
        },
    }


def test_hook_answer_records_a_bound_dialog(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Wide", "Narrow"])) == 0
    assert run(monkeypatch, ["answer"], answered([("Q?", "A")])) == 0
    assert answers.find("abcd1234", "Q?", tmp_path).answer == "A"


def test_hook_answer_never_fails_the_session(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "SECRET?", ["Wide", "Narrow"])
    answers.bind("toolu_1", "abcd1234", tmp_path)
    (tmp_path / answers.FILE).mkdir()
    assert run(monkeypatch, ["answer"], answered([("SECRET?", "hunter2")])) == 0
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1
    assert "hunter2" not in err and "SECRET" not in err
    assert run(monkeypatch, ["answer"], "not json") == 0


def test_the_ask_hook_binds_a_matching_dialog_to_its_pending_nonce(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Wide", "Narrow"])) == 0
    assert capsys.readouterr().out == ""
    assert answers.bound("toolu_1", tmp_path) == "abcd1234"


REPLIED = ["ACME-1's hand answered you:", "You: a.py:1: Why?", "Hand: Because.", "To answer the hand, type it."]


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr("deckhand.unanswered.WAIT", 0.0)


def put(capsys) -> list[str]:
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "ask"
    return [item["question"] for item in out["updatedInput"]["questions"]]


def test_the_ask_hook_puts_the_chat_lines_in_the_dialog_and_the_answer_still_counts(
    monkeypatch, tmp_path: Path, capsys
):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Done", "Later"], chat=REPLIED)
    payload = asked("tuicr", ["Done", "Later"])
    assert run(monkeypatch, ["ask"], payload) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    shown = "\n".join([*REPLIED, "", "Q?"])
    item = payload["tool_input"]["questions"][0]
    assert out["permissionDecision"] == "ask"
    assert out["updatedInput"] == {"questions": [item | {"question": shown}]}
    assert run(monkeypatch, ["answer"], answered([(shown, "Done")])) == 0
    assert answers.find("abcd1234", "Q?", tmp_path).answer == "Done"


def test_the_ask_hook_puts_each_question_under_its_own_lines(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "aaaa1111", "A?", ["Done", "Later"], chat=["About A."])
    pending_for(tmp_path, "bbbb2222", "B?", ["Done", "Later"], chat=["About B."])
    payload = asked("tuicr", ["Done", "Later"], "A?")
    payload["tool_input"]["questions"] += asked("tuicr", ["Done", "Later"], "B?")["tool_input"]["questions"]
    assert run(monkeypatch, ["ask"], payload) == 0
    assert put(capsys) == ["About A.\n\nA?", "About B.\n\nB?"]


def test_the_ask_hook_keeps_lines_too_long_for_the_dialog_in_a_private_file(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    lines = [f"{n} " + "x" * 90 for n in range(40)]
    pending_for(tmp_path, "abcd1234", "Q?", ["Done", "Later"], chat=lines)
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Done", "Later"])) == 0
    path = tmp_path / "pending" / "abcd1234.txt"
    (shown,) = put(capsys)
    assert str(path) in shown and shown.endswith("\n\nQ?")
    assert path.read_text() == "\n".join(lines) + "\n" and path.stat().st_mode & 0o077 == 0
    assert run(monkeypatch, ["answer"], answered([(shown, "Done")])) == 0
    assert answers.find("abcd1234", "Q?", tmp_path).answer == "Done"


@pytest.mark.parametrize("chat", [False, True, []])
def test_the_ask_hook_leaves_a_dialog_without_chat_lines_as_it_is(monkeypatch, tmp_path: Path, capsys, chat):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Done", "Later"], chat=chat)
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Done", "Later"])) == 0
    assert capsys.readouterr().out == ""


def test_the_ask_hook_binds_the_newest_pending_question_of_the_same_line(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "aaaa1111", "Q?", ["Done", "Later"], at=1_000_000_000_000_000_000)
    pending_for(tmp_path, "bbbb2222", "Q?", ["Done", "Later"], at=2_000_000_000_000_000_000)
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Done", "Later"])) == 0
    assert capsys.readouterr().out == ""
    assert answers.bound("toolu_1", tmp_path) == "bbbb2222"


def test_the_ask_hook_names_the_changed_option_label(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Wide", "Wider"])) == 0
    assert reason(capsys) == "option 2 label differs from the pending question; pass decide context's JSON unchanged"
    assert answers.bound("toolu_1", tmp_path) is None


def test_the_ask_hook_names_a_missing_option(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Wide"])) == 0
    assert reason(capsys) == hook.CHANGED.format("option 2 label")


def test_the_ask_hook_names_the_changed_option_description(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    payload = asked("tuicr", ["Wide", "Narrow"])
    payload["tool_input"]["questions"][0]["options"][0]["description"] = "the wider scope (Recommended)"
    assert run(monkeypatch, ["ask"], payload) == 0
    assert reason(capsys) == hook.CHANGED.format("option 1 description")


def test_the_ask_hook_names_multi_select(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    payload = asked("tuicr", ["Wide", "Narrow"])
    payload["tool_input"]["questions"][0]["multiSelect"] = True
    assert run(monkeypatch, ["ask"], payload) == 0
    assert reason(capsys) == hook.CHANGED.format("multiSelect")


def test_the_ask_hook_names_answers_filled_in(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    payload = asked("tuicr", ["Wide", "Narrow"])
    payload["tool_input"]["answers"] = {"Q?": "Wide"}
    assert run(monkeypatch, ["ask"], payload) == 0
    assert reason(capsys) == hook.ANSWERS_SET
    assert answers.bound("toolu_1", tmp_path) is None


def test_the_ask_hook_denies_an_input_with_no_tool_use_id(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Wide", "Narrow"], tool_use_id=None)) == 0
    assert reason(capsys) == "this Claude Code sends no tool_use_id to hooks; update Claude Code"


def test_a_foreign_dialog_headed_question_passes_in_a_plain_session(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("DECKHAND_ROLE", raising=False)
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    payload = asked("Question", ["Wide (Recommended)", "Narrow"], question="Which scope?")
    assert run(monkeypatch, ["ask"], payload) == 0
    assert capsys.readouterr().out == ""
    assert answers.bound("toolu_1", tmp_path) is None


def test_a_captain_dialog_with_a_deckhand_chip_and_no_pending_question_says_rerun_context(
    monkeypatch, tmp_path: Path, capsys
):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert run(monkeypatch, ["ask"], asked("tuicr", ["Done", "Later"], question="Finished in tuicr?")) == 0
    assert reason(capsys) == hook.UNPENDING


def test_a_captain_brainstorm_dialog_with_a_recommended_option_passes(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert run(monkeypatch, ["ask"], asked("Scope", ["Wide (Recommended)", "Narrow"])) == 0
    assert capsys.readouterr().out == ""


def test_two_deckhand_dialogs_in_one_call_each_bind(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "aaaa1111", "One?", ["Done", "Later"])
    pending_for(tmp_path, "bbbb2222", "Two?", ["Done", "Later"])
    payload = asked("tuicr", ["Done", "Later"], question="One?")
    payload["tool_input"]["questions"].append(
        asked("tuicr", ["Done", "Later"], question="Two?")["tool_input"]["questions"][0]
    )
    assert run(monkeypatch, ["ask"], payload) == 0
    assert capsys.readouterr().out == ""
    assert run(monkeypatch, ["answer"], answered([("Two?", "Later"), ("One?", "Done")])) == 0
    assert answers.find("aaaa1111", "One?", tmp_path).answer == "Done"
    assert answers.find("bbbb2222", "Two?", tmp_path).answer == "Later"


def test_an_answer_with_no_binding_is_not_recorded(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    pending_for(tmp_path, "abcd1234", "Q?", ["Done", "Later"])
    assert run(monkeypatch, ["answer"], answered([("Q?", "Done")], tool_use_id="toolu_9")) == 0
    assert answers.find("abcd1234", "Q?", tmp_path) is None
    assert capsys.readouterr().err.splitlines() == [answers.UNBOUND.format("toolu_9")]


def hook_with(monkeypatch: pytest.MonkeyPatch, store, args: list[str], payload: object, captain=None) -> int:
    from deckhand.steps.hook import Hook

    text = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    Hook(store, captain).apply(args)
    return 0


GAP = {
    "hook_event_name": "PermissionDenied",
    "tool_name": "Bash",
    "tool_input": {"command": "gh pr list"},
    "reason": "not allowed",
}


def test_session_hook_prints_captain_context_only_for_captain(monkeypatch, capsys, tmp_path: Path):
    from deckhand.steps.captain import Captain
    from tests.test_step_captain import NOW, engine_wrote, owned

    engine_wrote(owned())
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    Captain(clock=lambda: NOW).context([])
    want = capsys.readouterr().out
    assert want.splitlines()[-2:] == ["engine: running", "end the turn with: Nothing needs you."]
    store = owned()
    hook_with(monkeypatch, store, ["session"], {"hook_event_name": "SessionStart"}, Captain(clock=lambda: NOW))
    out = capsys.readouterr()
    assert (out.out, out.err) == (want, "")
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    hook_with(monkeypatch, store, ["session"], {}, Captain(clock=lambda: NOW))
    assert capsys.readouterr().out == ""
    monkeypatch.delenv("DECKHAND_ROLE")
    hook_with(monkeypatch, store, ["session"], {}, Captain(clock=lambda: NOW))
    assert capsys.readouterr().out == ""


def test_session_hook_leaves_the_half_week_line_for_the_captain(monkeypatch, capsys, tmp_path: Path):
    from datetime import UTC, datetime

    from deckhand.steps.captain import SAY, Captain
    from tests.test_clock import started
    from tests.test_feature_approval import setup
    from tests.test_step_captain import NOW, engine_wrote

    store = setup()
    started(store, "2026-11-16T09:00:00Z")
    engine_wrote(store, now=datetime(2026, 11, 20, 8, tzinfo=UTC))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    hook_with(monkeypatch, store, ["session"], {"hook_event_name": "SessionStart"}, Captain(clock=lambda: NOW))
    assert SAY not in capsys.readouterr().out
    Captain(clock=lambda: NOW).context([])
    assert SAY in capsys.readouterr().out


class Raising:
    def __getattr__(self, name: str):
        raise AssertionError(f"the store was called: {name}")


def test_a_hand_session_start_prints_the_pointer_and_reads_no_linear(capsys, monkeypatch):
    from deckhand import spec

    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_HAND_KIND", "story")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    from deckhand.steps.hook import Hook

    Hook(Raising()).apply(["session"])
    out = capsys.readouterr()
    assert (out.out, out.err) == (spec.pointer("ACME-1") + "\n", "")


def test_a_draft_session_start_points_at_the_draft_context(capsys, monkeypatch):
    from deckhand import spec

    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_HAND_KIND", "draft")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    from deckhand.steps.hook import Hook

    Hook(Raising()).apply(["session"])
    out = capsys.readouterr()
    assert (out.out, out.err) == (spec.draft_pointer("ACME-1") + "\n", "")


@pytest.mark.parametrize("kind", ["", "unknown"])
def test_a_hand_of_no_known_kind_prints_nothing(capsys, monkeypatch, kind):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_HAND_KIND", kind)
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    from deckhand.steps.hook import Hook

    Hook(Raising()).apply(["session"])
    assert capsys.readouterr().out == ""


def test_a_spike_session_start_prints_nothing(capsys, monkeypatch):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_HAND_KIND", "spike")
    monkeypatch.setenv("DECKHAND_SPIKE", "ACME-1")
    monkeypatch.delenv("DECKHAND_STORY", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    from deckhand.steps.hook import Hook

    Hook(Raising()).apply(["session"])
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


def test_permission_gap_recorded_for_hand(monkeypatch, capsys, tmp_path: Path):
    from deckhand import gaps
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["permission"], GAP)
    [held] = store.records("s1")
    want = gaps.record("s1", "PermissionDenied", "Bash", "gh pr list", "not allowed")
    assert held.to_json() == want.to_json()
    hook_with(monkeypatch, store, ["permission"], GAP)
    assert len(store.records("s1")) == 1
    hook_with(monkeypatch, store, ["permission"], {"hook_event_name": "PermissionRequest"})
    assert len(store.records("s1")) == 2
    assert capsys.readouterr().err == ""


VIOLATED = "<sandbox_violations>\ndeny network-outbound example.com:443\n</sandbox_violations>"
REFUSED_RUN = {
    "hook_event_name": "PostToolUse",
    "tool_name": "Bash",
    "tool_input": {"command": "curl -sI https://example.com"},
    "tool_response": {"stdout": "exit=56", "stderr": VIOLATED},
}
FAILED_RUN = {
    "hook_event_name": "PostToolUseFailure",
    "tool_name": "Bash",
    "tool_input": {"command": "curl -sI https://example.com"},
    "error": f"Exit code 56\nHTTP/1.1 403 blocked-by-allowlist\n{VIOLATED}",
    "is_interrupt": False,
}


def test_a_sandbox_refusal_in_a_hands_bash_result_is_recorded_once(monkeypatch, capsys, tmp_path: Path):
    from deckhand import gaps
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["violation"], REFUSED_RUN)
    hook_with(monkeypatch, store, ["violation"], FAILED_RUN | {"tool_input": {"command": "curl https://example.com"}})
    want = gaps.violation("s1", "curl https://example.com", VIOLATED)
    assert [r.to_json() for r in store.records("s1")] == [want.to_json()]
    assert capsys.readouterr().out == ""


def test_a_refused_command_that_exits_non_zero_is_recorded_from_its_error(monkeypatch, tmp_path: Path):
    from deckhand import gaps
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["violation"], FAILED_RUN)
    [held] = store.records("s1")
    assert (held.kind, held.data["denied"]) == (gaps.VIOLATION, ["network-outbound example.com:443"])


def test_a_violation_printed_on_stdout_is_not_recorded(monkeypatch, tmp_path: Path):
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["violation"], REFUSED_RUN | {"tool_response": {"stdout": VIOLATED, "stderr": ""}})
    assert store.records("s1") == []


@pytest.mark.parametrize("role,payload", [(None, REFUSED_RUN), ("hand", GAP), ("captain", REFUSED_RUN)])
def test_a_violation_hook_writes_nothing_without_a_hands_refused_run(monkeypatch, tmp_path: Path, role, payload):
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    if role:
        monkeypatch.setenv("DECKHAND_ROLE", role)
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["violation"], payload)
    assert store.records("s1") == []


@pytest.mark.parametrize("event,refused", [("PostToolUse", REFUSED_RUN), ("PostToolUseFailure", FAILED_RUN)])
def test_the_violation_hook_starts_deckhand_only_for_a_hands_refused_run(tmp_path, event, refused):
    entry = next(e for e in hooks()[event] if e.get("matcher") == "Bash")
    command = entry["hooks"][0]["command"]
    for role, given, starts in [("hand", refused, True), ("hand", GAP, False), ("captain", refused, False)]:
        root = tmp_path / f"{role}-{starts}"
        (root / "bin").mkdir(parents=True)
        argv = root / "argv"
        (root / "bin" / "deckhand").write_text(f"#!/bin/sh\necho \"$@\" > '{argv}'\ncat >> '{argv}'\nexit 1\n")
        (root / "bin" / "deckhand").chmod(0o755)
        env = {"PATH": "/usr/bin:/bin", "CLAUDE_PLUGIN_ROOT": str(root), "DECKHAND_ROLE": role}
        done = subprocess.run(["/bin/sh", "-c", command], env=env, input=json.dumps(given), text=True)
        assert done.returncode == 0
        assert argv.exists() == starts
        if starts:
            assert argv.read_text().startswith("hook apply violation\n{")


def test_permission_hook_silent_outside_hands(monkeypatch, capsys):
    from tests.test_step_decide import feature_store

    store = feature_store()
    hook_with(monkeypatch, store, ["permission"], GAP)
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    hook_with(monkeypatch, store, ["permission"], GAP)
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["permission"], GAP)
    assert store.records("s1") == []
    assert capsys.readouterr().out == ""


CAPTAIN_DENIAL = {
    "hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {
            "behavior": "deny",
            "message": (
                "the captain runs deckhand commands only; check the fact with Read, Grep or Glob, or ask a spike"
            ),
        },
    }
}


def test_a_captain_permission_request_is_denied_except_ask(monkeypatch, capsys):
    from tests.test_step_decide import feature_store

    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    for tool, input in (("Bash", {"command": "git log"}), ("Write", {"file_path": "/x"}), ("WebFetch", {})):
        hook_with(
            monkeypatch,
            store,
            ["permission"],
            {"hook_event_name": "PermissionRequest", "tool_name": tool, "tool_input": input},
        )
        assert json.loads(capsys.readouterr().out) == CAPTAIN_DENIAL
    asked_request = {"hook_event_name": "PermissionRequest", "tool_name": "AskUserQuestion", "tool_input": {}}
    hook_with(monkeypatch, store, ["permission"], asked_request)
    hook_with(monkeypatch, store, ["permission"], GAP)
    assert capsys.readouterr().out == ""
    assert store.records("s1") == []


@pytest.mark.parametrize("payload", ["not json", [], ""])
def test_a_captain_permission_request_that_cannot_be_read_is_denied(monkeypatch, capsys, payload):
    from tests.test_step_decide import feature_store

    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    hook_with(monkeypatch, feature_store(), ["permission"], payload)
    assert json.loads(capsys.readouterr().out) == CAPTAIN_DENIAL


def test_a_hand_permission_request_is_unchanged(monkeypatch, capsys, tmp_path: Path):
    from deckhand import gaps
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    request = {"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "git log"}}
    hook_with(monkeypatch, store, ["permission"], request)
    assert capsys.readouterr().out == ""
    [held] = store.records("s1")
    assert held.to_json() == gaps.record("s1", "PermissionRequest", "Bash", "git log", "").to_json()


def test_permission_hook_never_decides(monkeypatch, capsys, tmp_path: Path):
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["permission"], GAP)
    assert capsys.readouterr().out == ""
    hook_with(monkeypatch, store, ["permission"], "not json")
    hook_with(monkeypatch, store, ["permission"], [])
    out = capsys.readouterr()
    assert out.out == ""
    assert len(out.err.splitlines()) == 2
    monkeypatch.setenv("DECKHAND_STORY", "ACME-99")
    hook_with(monkeypatch, store, ["permission"], GAP)
    assert capsys.readouterr().out == ""


def test_hooks_json_uses_the_full_path_form():
    from tests.conftest import ROOT

    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]
    want = {
        "SessionStart": ("startup|resume|compact|clear", "session"),
        "PermissionRequest": ("*", "permission"),
        "PermissionDenied": ("*", "permission"),
    }
    for event, (matcher, action) in want.items():
        [entry] = hooks[event]
        assert entry["matcher"] == matcher
        [command] = entry["hooks"]
        assert (
            command["command"]
            == f'[ -n "$DECKHAND_ROLE" ] || exit 0; "${{CLAUDE_PLUGIN_ROOT}}/bin/deckhand" hook apply {action}'
        )
    pre = {entry["matcher"]: [h["command"] for h in entry["hooks"]] for entry in hooks["PreToolUse"]}
    assert pre["Bash"] == [
        '[ "$DECKHAND_ROLE" = captain ] || exit 0; "${CLAUDE_PLUGIN_ROOT}/bin/deckhand" hook apply bash || exit 2',
        '[ "$DECKHAND_ROLE" = hand ] || exit 0; "${CLAUDE_PLUGIN_ROOT}/bin/deckhand" hook apply bash || exit 0',
    ]
    assert pre["WebFetch"] == [
        '[ "$DECKHAND_ROLE" = hand ] || exit 0; "${CLAUDE_PLUGIN_ROOT}/bin/deckhand" hook apply fetch || exit 2'
    ]


def test_a_turn_that_ends_on_an_api_error_marks_its_end_as_a_stop_does():
    from tests.conftest import ROOT

    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]
    assert hooks.get("StopFailure") == hooks["Stop"]


def test_permission_gap_recorded_after_the_feature_is_released(monkeypatch, tmp_path: Path):
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = feature_store()
    store.set_issue_state("s1", "Done")
    store.set_issue_state("s2", "Done")
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["permission"], GAP)
    assert len(store.records("s1")) == 1


def test_permission_gap_recorded_once_the_next_feature_opens(monkeypatch, tmp_path: Path):
    from tests.test_step_decide import feature_store, released

    (tmp_path / "isolated-config").mkdir()
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    store = released(feature_store())
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["permission"], GAP)
    assert len(store.records("s1")) == 1


def turn_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str | None, action: str, stdin: str = ""
) -> HandRow:
    from deckhand.steps.hook import Hook
    from deckhand.store.state import LocalState

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    if role is None:
        monkeypatch.delenv("DECKHAND_ROLE", raising=False)
    else:
        monkeypatch.setenv("DECKHAND_ROLE", role)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    with LocalState(tmp_path / "deckhand.db") as rows:
        rows.want("hand-ACME-1", "ACME-1", "s1", "story", str(tmp_path))
    Hook(Raising()).apply([action])
    with LocalState(tmp_path / "deckhand.db") as rows:
        return rows.hands()["hand-ACME-1"]


def turn_ended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str | None) -> str | None:
    return turn_marked(tmp_path, monkeypatch, role, "stop").turn_ended


def test_hook_stop_marks_the_turn_end_for_a_hand(monkeypatch, tmp_path: Path, capsys):
    assert turn_ended(tmp_path, monkeypatch, "hand") is not None
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


@pytest.mark.parametrize(
    ("stdin", "failures"),
    [('{"hook_event_name": "StopFailure"}', 1), ('{"hook_event_name": "Stop"}', 0), ("not json", 0)],
)
def test_a_stop_failure_marks_the_turn_failed(monkeypatch, tmp_path: Path, capsys, stdin, failures):
    hand = turn_marked(tmp_path, monkeypatch, "hand", "stop", stdin)
    assert (hand.turn_ended is not None, hand.turn_failures) == (True, failures)
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


@pytest.mark.parametrize("role", ["captain", None])
def test_hook_stop_outside_a_hand_writes_nothing(monkeypatch, tmp_path: Path, capsys, role):
    assert turn_ended(tmp_path, monkeypatch, role) is None
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


@pytest.mark.parametrize("action", ["stop", "fetch"])
def test_a_hand_may_apply_the_stop_and_fetch_hooks(monkeypatch, action):
    from deckhand.step import hand_may_apply

    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    assert hand_may_apply("hook", [action])


@pytest.mark.parametrize("role", ["captain", None])
def test_hook_start_writes_turn_started_in_the_hand_role_only(monkeypatch, tmp_path: Path, capsys, role):
    from deckhand.step import hand_may_apply

    assert turn_marked(tmp_path / "hand", monkeypatch, "hand", "start").turn_started is not None
    assert turn_marked(tmp_path / "other", monkeypatch, role, "start", "{}").turn_started is None
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    assert hand_may_apply("hook", ["start"])


def test_hook_stop_marks_the_turn_end_for_a_spike_hand(monkeypatch, tmp_path: Path, capsys):
    from deckhand.steps.hook import Hook
    from deckhand.store.state import LocalState

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_HAND_KIND", "spike")
    monkeypatch.setenv("DECKHAND_SPIKE", "a1b2c3d4e5f6")
    monkeypatch.delenv("DECKHAND_STORY", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    with LocalState(tmp_path / "deckhand.db") as rows:
        rows.want("spike-a1b2c3d4e5f6", "a1b2c3d4e5f6", "p1", "spike", str(tmp_path))
    Hook(Raising()).apply(["stop"])
    with LocalState(tmp_path / "deckhand.db") as rows:
        assert rows.hands()["spike-a1b2c3d4e5f6"].turn_ended is not None
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


@pytest.mark.parametrize(("source", "kept"), [("startup", False), ("resume", True), ("compact", True), ("clear", True)])
def test_a_captain_startup_clears_the_hold_and_a_compact_keeps_it(tmp_path: Path, monkeypatch, capsys, source, kept):
    from deckhand.steps.captain import Captain
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState
    from deckhand.watch import HOLD

    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    Captain().apply(["hold"])
    capsys.readouterr()
    context = []
    stub = type("Stub", (), {"context": lambda self, args, tell: context.append((args, tell))})()
    hook_with(monkeypatch, Raising(), ["session"], {"hook_event_name": "SessionStart", "source": source}, stub)
    with LocalState(default_path()) as rows:
        assert (rows.get(HOLD) is not None) is kept
    assert context == [([], False)]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("role", "kept"), [("captain", False), ("hand", True), (None, True)])
def test_only_the_captains_stop_ends_its_hold(tmp_path: Path, monkeypatch, capsys, role, kept):
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState
    from deckhand.watch import HOLD

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    with LocalState(default_path()) as rows:
        rows.put(HOLD, {})
    turn_ended(tmp_path, monkeypatch, role)
    with LocalState(default_path()) as rows:
        assert (rows.get(HOLD) is not None) is kept
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


@pytest.mark.parametrize("payload", ["", "not json", "[1]"])
def test_a_captain_session_with_unreadable_input_still_prints_its_context_as_a_startup(
    tmp_path: Path, monkeypatch, capsys, payload
):
    from deckhand.steps.captain import Captain
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState
    from deckhand.watch import HOLD

    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    Captain().apply(["hold"])
    capsys.readouterr()
    context = []
    stub = type("Stub", (), {"context": lambda self, args, tell: context.append((args, tell))})()
    hook_with(monkeypatch, Raising(), ["session"], payload, stub)
    with LocalState(default_path()) as rows:
        assert rows.get(HOLD) is None
    assert context == [([], False)]
    assert capsys.readouterr().err == ""


BASH_DENIAL = {
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": (
            "the captain runs deckhand commands only: deckhand, then words of letters, digits and _./:=@,+%-,"
            " 'single-quoted' text or \"double-quoted\" text without $ ` \\ !, separated by spaces;"
            " check the fact with Read, Grep or Glob, or ask a spike"
        ),
    }
}


def bash(command: object) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}


@pytest.mark.parametrize(
    "command",
    [
        "deckhand captain context",
        "deckhand",
        'deckhand feature apply new --name "Help files"',
        'deckhand review apply X resolve --reason "a; b & c"',
        "deckhand decide context decision-item 'Search & filter'",
        "deckhand plan apply Facts --file /tmp/x/facts.md --drafted",
        'deckhand x "don\'t stop"',
        "deckhand plan context 'a $(b)'",
        'deckhand x \'say "hi"\' "a # * ? [b] ~ {c}"',
    ],
)
def test_a_captain_bare_deckhand_call_passes(monkeypatch, capsys, command):
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert run(monkeypatch, ["bash"], bash(command)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "command",
    [
        "deckhand captain context; ls",
        "deckhand next#;echo PWNED",
        "deckhand next # '\necho PWNED\n# '",
        "deckhand $'\\'' $(echo PWNED) '$'\\'''",
        'deckhand x "a $(b)"',
        'deckhand plan context "\\$(id)"',
        'deckhand x "hi!"',
        'deckhand x a"b"',
        "deckhand x 'a''b'",
        "deckhand plan context 'one\ntwo'",
        "deckhand x\techo",
        "deckhand x 'café'",
        "deckhand x ~/f",
        "deckhand x *",
        "deckhand x {a,b}",
        " deckhand captain context",
        "deckhand captain context ",
        "deckhandx",
        "",
        "deckhand x;rm y",
        "deckhand x | tee",
        "deckhand x > f",
        'deckhand "$(id)"',
        "deckhand `id`",
        "deckhand x && y",
        "deckhand 'unbalanced",
        'deckhand "a\\" \' $(id) \'"',
        'deckhand "one\ntwo"',
        "deckhand captain context && ls",
        "deckhand captain context || ls",
        "deckhand captain context & ls",
        "deckhand captain context | head",
        "deckhand captain context > out.txt",
        "deckhand stories apply --file < map.json",
        "deckhand plan context spike `cat key`",
        "deckhand plan context spike $(cat key)",
        "deckhand captain context\nls",
        "ls -R skills/feature",
        "uv run --no-project python -I -c 'print(1)'",
        "DECKHAND_ROLE=hand deckhand captain context",
        None,
        ["deckhand", "captain"],
    ],
)
def test_a_captain_bash_call_other_than_one_bare_deckhand_is_denied(monkeypatch, capsys, command):
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert run(monkeypatch, ["bash"], bash(command)) == 0
    assert json.loads(capsys.readouterr().out) == BASH_DENIAL


@pytest.mark.parametrize("payload", ["not json", [], "", {"tool_name": "Bash"}])
def test_a_captain_bash_call_that_cannot_be_read_is_denied(monkeypatch, capsys, payload):
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    assert run(monkeypatch, ["bash"], payload) == 0
    assert json.loads(capsys.readouterr().out) == BASH_DENIAL


@pytest.mark.parametrize("role", ["hand", None])
@pytest.mark.parametrize("payload", [bash("ls -R skills; cat x | head"), bash("deckhand story context"), "not json"])
def test_the_bash_hook_leaves_a_hand_and_a_plain_session_alone(monkeypatch, capsys, role, payload):
    if role:
        monkeypatch.setenv("DECKHAND_ROLE", role)
    else:
        monkeypatch.delenv("DECKHAND_ROLE", raising=False)
    assert run(monkeypatch, ["bash"], payload) == 0
    assert capsys.readouterr().out == ""


def hooks() -> dict:
    return json.loads((Path(__file__).parent.parent / "hooks" / "hooks.json").read_text())["hooks"]


def every_hook() -> list[tuple[str, str | None]]:
    return [(event, entry.get("matcher")) for event, entries in hooks().items() for entry in entries]


def run_hook_process(
    base: Path, event: str, matcher: str | None, role: str | None, stub: str | None, at: int = 0
) -> subprocess.CompletedProcess[str]:
    entry = next(e for e in hooks()[event] if e.get("matcher") == matcher)
    root = base / "plugin root"
    root.mkdir()
    if stub is not None:
        (root / "bin").mkdir()
        script = root / "bin" / "deckhand"
        script.write_text(stub)
        script.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "CLAUDE_PLUGIN_ROOT": str(root)}
    if role:
        env["DECKHAND_ROLE"] = role
    command = entry["hooks"][at]["command"]
    return subprocess.run(["/bin/sh", "-c", command], env=env, input="{}", text=True, capture_output=True)


def run_hook(base: Path, event: str, matcher: str | None, role: str | None, stub: str | None) -> int:
    return run_hook_process(base, event, matcher, role, stub).returncode


def run_bash_hook(base: Path, role: str | None, stub: str | None) -> int:
    return run_hook(base, "PreToolUse", "Bash", role, stub)


@pytest.mark.parametrize("event,matcher", every_hook())
def test_a_plain_session_starts_deckhand_only_for_the_question_dialog(tmp_path, event, matcher):
    marker = tmp_path / "started"
    run_hook(tmp_path, event, matcher, None, f"#!/bin/sh\ntouch '{marker}'\n")
    assert marker.exists() == (matcher == "AskUserQuestion")


@pytest.mark.parametrize("role", ["hand", "captain"])
@pytest.mark.parametrize("event", ["Stop", "StopFailure"])
def test_a_hand_and_the_captain_start_deckhand_on_a_stop(tmp_path, event, role):
    argv = tmp_path / "argv"
    run_hook(tmp_path, event, None, role, f"#!/bin/sh\necho \"$@\" >> '{argv}'\n")
    assert argv.read_text() == "hook apply stop\n"


PER_TURN = [
    "SessionStart",
    "Stop",
    "StopFailure",
    "UserPromptSubmit",
    "PermissionRequest",
    "PermissionDenied",
    "Notification",
]


@pytest.mark.parametrize("event", PER_TURN)
def test_per_turn_hooks_start_nothing_outside_a_deckhand_role(tmp_path, event):
    argv = tmp_path / "argv"
    [entry] = hooks()[event]
    assert run_hook(tmp_path, event, entry.get("matcher"), None, f"#!/bin/sh\necho \"$@\" >> '{argv}'\n") == 0
    assert not argv.exists()


@pytest.mark.parametrize("role", ["hand", "captain"])
def test_a_typed_prompt_starts_deckhand_for_a_hand_and_the_captain(tmp_path, role):
    argv = tmp_path / "argv"
    run_hook(tmp_path, "UserPromptSubmit", None, role, f"#!/bin/sh\necho \"$@\" >> '{argv}'\n")
    assert argv.read_text() == "hook apply start\n"


@pytest.mark.parametrize("event", ["UserPromptSubmit", "Stop", "StopFailure"])
def test_a_hands_turn_hook_exits_0_and_prints_nothing_when_deckhand_fails(tmp_path, event):
    done = run_hook_process(tmp_path, event, None, "hand", "#!/bin/sh\necho context; echo oops >&2; exit 2\n")
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_a_spike_hands_permission_gap_is_kept_for_its_answer(monkeypatch, tmp_path: Path):
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_SPIKE", "abc123")
    monkeypatch.delenv("DECKHAND_STORY", raising=False)
    hook_with(monkeypatch, Raising(), ["permission"], GAP)
    hook_with(monkeypatch, Raising(), ["permission"], GAP)
    with LocalState(default_path()) as rows:
        held = rows.get("spike-gap:abc123") or []
    want = {"event": "PermissionDenied", "tool": "Bash", "command": "gh pr list", "reason": "not allowed"}
    assert [{k: v for k, v in g.items() if k != "at"} for g in held] == [want, want]
    assert held[-1]["at"].endswith("Z")


def test_the_bash_hook_command_exits_2_in_the_captain_role_when_deckhand_cannot_start(tmp_path: Path):
    assert run_bash_hook(tmp_path, "captain", None) == 2


@pytest.mark.parametrize("role", ["hand", None])
def test_the_bash_hook_command_exits_0_outside_the_captain_without_starting_deckhand(tmp_path: Path, role):
    marker = tmp_path / "started"
    assert run_bash_hook(tmp_path, role, f"#!/bin/sh\ntouch '{marker}'\n") == 0
    assert not marker.exists()


def test_the_bash_hook_command_exits_0_in_the_captain_role_when_deckhand_passes(tmp_path: Path):
    marker = tmp_path / "started"
    assert run_bash_hook(tmp_path, "captain", f"#!/bin/sh\ntouch '{marker}'\n") == 0
    assert marker.exists()


def test_the_bash_hook_command_exits_2_in_the_captain_role_when_deckhand_refuses(tmp_path: Path):
    assert run_bash_hook(tmp_path, "captain", "#!/bin/sh\nexit 1\n") == 2


def fetch(url: object) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "WebFetch", "tool_input": {"url": url, "prompt": "p"}}


def fetch_denial(domains: str) -> dict:
    reason = f"a hand's WebFetch reaches only the sandbox domains in .claude/deckhand.toml: {domains}"
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


@pytest.mark.parametrize(
    "url,domains,allowed",
    [
        ("https://API.GitHub.com./x", ["api.github.com"], True),
        ("https://evil.com@api.github.com/", ["api.github.com"], True),
        ("https://api.github.com.evil.com/", ["api.github.com"], False),
        ("https://a.b.npmjs.org/", ["*.npmjs.org"], True),
        ("https://npmjs.org/", ["*.npmjs.org"], False),
        ("https://evilnpmjs.org/", ["*.npmjs.org"], False),
        ("https://api.github.com:8443/", ["api.github.com"], True),
        ("https://api.github.com:99999/", ["api.github.com"], True),
        ("not a url", ["x"], False),
        ("api.github.com/x", ["api.github.com"], False),
        ("https://1.2.3.4/", ["x"], False),
        ("https://[::1/", ["::1"], False),
        ("https://./", [""], False),
        ("https://evil.com\\@api.github.com/", ["api.github.com"], False),
        ("https://api.github.com\\@evil.com/", ["api.github.com"], False),
        ("https://api.github.com/a\\b", ["api.github.com"], False),
        ("https://api.github.com/", [], False),
    ],
)
def test_allowed_host(url, domains, allowed):
    from deckhand.steps.hook import allowed_host

    assert allowed_host(url, domains) is allowed


def test_the_fetch_hook_denies_an_unlisted_host(monkeypatch, capsys):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_WEB", "github.com *.npmjs.org")
    assert run(monkeypatch, ["fetch"], fetch("https://evil.com/")) == 0
    assert json.loads(capsys.readouterr().out) == fetch_denial("github.com, *.npmjs.org")


@pytest.mark.parametrize("url", ["https://github.com/acme/widgets", "https://registry.npmjs.org/x"])
def test_the_fetch_hook_lets_a_listed_host_through(monkeypatch, capsys, url):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_WEB", "github.com *.npmjs.org")
    assert run(monkeypatch, ["fetch"], fetch(url)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "payload",
    ["not json", [], "", {"tool_name": "WebFetch"}, {"tool_input": "x"}, fetch(None), fetch(["https://github.com/"])],
)
def test_a_fetch_that_cannot_be_read_is_denied(monkeypatch, capsys, payload):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_WEB", "github.com")
    assert run(monkeypatch, ["fetch"], payload) == 0
    assert json.loads(capsys.readouterr().out) == fetch_denial("github.com")


def test_a_fetch_without_the_domain_list_is_denied(monkeypatch, capsys):
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.delenv("DECKHAND_WEB", raising=False)
    assert run(monkeypatch, ["fetch"], fetch("https://github.com/")) == 0
    assert json.loads(capsys.readouterr().out) == fetch_denial("none")


@pytest.mark.parametrize("role", ["captain", None])
def test_the_fetch_hook_command_starts_nothing_outside_a_hand(tmp_path: Path, role):
    marker = tmp_path / "started"
    assert run_hook(tmp_path, "PreToolUse", "WebFetch", role, f"#!/bin/sh\ntouch '{marker}'\n") == 0
    assert not marker.exists()


def test_the_fetch_hook_command_exits_2_in_a_hand_when_deckhand_cannot_start(tmp_path: Path):
    assert run_hook(tmp_path, "PreToolUse", "WebFetch", "hand", None) == 2


@pytest.mark.parametrize("role,starts", [("hand", True), ("captain", False), (None, False)])
def test_the_hands_bash_hook_starts_deckhand_only_for_a_hand_and_never_blocks_on_its_failure(tmp_path, role, starts):
    argv = tmp_path / "argv"
    done = run_hook_process(tmp_path, "PreToolUse", "Bash", role, f"#!/bin/sh\necho \"$@\" >> '{argv}'\nexit 2\n", at=1)
    assert done.returncode == 0
    assert argv.exists() == starts


SPIKE_TESTS = 'cd /tmp && sh {w}/tests/about_test.sh; echo "about rc=$?"; sh {w}/tests/coracle_test.sh'
STALLED = 'cd tests && sh about_test.sh; echo "about exit=$?"; ./about_test.sh; echo "direct about exit=$?"'


@pytest.fixture
def worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "widgets" / ".worktrees" / "spike-abc"
    (path / "tests").mkdir(parents=True)
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_WORKTREE", str(path))
    return path


def hand_bash(command: object, cwd: Path) -> dict:
    return bash(command) | {"cwd": str(cwd)}


@pytest.mark.parametrize(
    "command,at",
    [
        (SPIKE_TESTS, "."),
        ("cd", "."),
        ("cd ~ && ls", "."),
        ("git status\ncd /tmp", "."),
        ("ls; cd ..", "."),
        ("true && pushd /tmp", "."),
        ("if true; then cd /tmp; fi", "."),
        ("cd -P /tmp && ls", "."),
        ("(cd /tmp && ls)", "."),
        ("cd ../.. && ls", "tests"),
        ("cd tests && cd ../..", "."),
        ("cd {w}/../other && ls", "."),
        ("cd /tmp && cat > m <<'EOF'\nx\nEOF", "."),
        ("cd /tmp && git log <<< x", "."),
        ("echo a && \\\ncd /tmp", "."),
        ("cat <<EOF\ncd tests\nEOF\ncd /tmp", "."),
        ("cat > s.sh <<'EOF'\nfoo \\\nEOF\ncd /tmp", "."),
    ],
)
def test_a_hand_that_cds_out_of_its_worktree_is_told_to_stay(monkeypatch, capsys, worktree, command, at):
    assert run(monkeypatch, ["bash"], hand_bash(command.format(w=worktree), worktree / at)) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert (out["hookEventName"], out["permissionDecision"]) == ("PreToolUse", "deny")
    assert str(worktree) in out["permissionDecisionReason"]
    assert "sh tests/" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command,at",
    [
        (STALLED, "."),
        ('cd tests && for f in *.sh; do sh "$f"; done', "."),
        ("cd {w}/tests && sh about_test.sh", "."),
        ('cd tests && echo "x=1"', "."),
        ("pushd tests && ls", "."),
        ("cd tests && cd .. && cd tests", "."),
        ("cd ..", "tests/sub"),
        ('cd "$PWD/tests" && echo "x=1"', "."),
        ('cd "$TMPDIR" && ls', "."),
        ("cd - && ls", "."),
        ("cd . && ls", "."),
        ("echo ====; cd {w} && ls -R | head -50", "."),
        ("cd tests && cd ..", "."),
        ("cd {w}/tests; cd ..", "."),
        ('if cd tests; then echo "x=1"; fi', "."),
        ("while cd tests; do break; done", "."),
        ("until cd tests; do :; done", "."),
        ("ls # list\ncd tests && echo x=1", "."),
        ("echo ${{f#tests/}}; cd tests && echo x=1", "."),
        ("git log --format=%h#x; cd tests", "."),
        ("echo `cd tests && echo x=1`", "."),
        ('echo "$(cd tests && ls)"', "."),
        ("builtin cd tests && echo x=1", "."),
        ("command cd tests", "."),
        ("FOO=1 cd tests && echo x", "."),
        ("time cd tests", "."),
        ('"cd" tests', "."),
        ("cd 'unbalanced", "."),
        ("builtin cd ..", "tests"),
        ("builtin cd /tmp; cd ..", "tests"),
        ("ls 2>&1 | grep cd", "."),
        ("sh tests/about_test.sh; echo cd /tmp", "."),
    ],
)
def test_a_hand_cd_inside_its_worktree_is_told_to_name_paths(monkeypatch, capsys, worktree, command, at):
    (worktree / "tests" / "sub").mkdir()
    assert run(monkeypatch, ["bash"], hand_bash(command.format(w=worktree), worktree / at)) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert (out["hookEventName"], out["permissionDecision"]) == ("PreToolUse", "deny")
    assert str(worktree) in out["permissionDecisionReason"]
    assert "sh tests/" in out["permissionDecisionReason"]
    assert "sh -c 'cd folder && command'" in out["permissionDecisionReason"]
    assert "a folder of the worktree" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command,at",
    [
        ("cd .. && ls", "tests"),
        ("git log --format='cd /tmp'", "."),
        ("ls 2>&1 | grep 'cd'", "."),
        ('echo "#"; ls', "."),
        ("sh -c 'cd tests && echo \"x=1\"'", "."),
        ("cat <<EOF\nfoo \\\nEOF\ncd /tmp\nEOF", "."),
        ("cd {w} && ls", "tests"),
        ("cd {w}/tests/.. && ls", "tests/sub"),
        ('for t in tests/*_test.sh; do sh "$t"; echo "exit=$?"; done', "."),
        ("sh -c 'cd tests && sh about_test.sh'", "."),
        ("cat <<EOF\ncd /tmp\nEOF", "."),
        ("cat <<-'EOF'\n\tcd /tmp\n\tEOF\nls", "."),
        ("cat <<\\EOF\ncd /tmp\nEOF", "."),
        ("cat <<1x\ncd /tmp\n1x", "."),
        ("cat <<EOF\n\tEOF\ncd /tmp\nEOF", "."),
        ('git commit -F - <<"EOF" && ls\ncd /tmp\nEOF', "."),
    ],
)
def test_a_hand_that_stays_in_its_worktree_is_left_alone(monkeypatch, capsys, worktree, command, at):
    assert run(monkeypatch, ["bash"], hand_bash(command.format(w=worktree), worktree / at)) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("payload", ["not json", [], "", {"tool_name": "Bash"}, bash("ls 'unbalanced")])
def test_a_hand_bash_call_that_cannot_be_read_is_left_to_the_prompt(monkeypatch, capsys, worktree, payload):
    assert run(monkeypatch, ["bash"], payload) == 0
    assert capsys.readouterr().out == ""


def test_a_hand_launched_without_its_worktree_named_is_left_to_the_prompt(monkeypatch, capsys, worktree):
    monkeypatch.delenv("DECKHAND_WORKTREE")
    assert run(monkeypatch, ["bash"], hand_bash(SPIKE_TESTS.format(w=worktree), worktree)) == 0
    assert capsys.readouterr().out == ""


def test_session_hook_keeps_the_captain_transcript_path(monkeypatch, tmp_path: Path):
    from deckhand import chat
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState

    class Quiet:
        def context(self, args: list[str], tell: bool = True) -> None:
            pass

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    start = {"hook_event_name": "SessionStart", "source": "resume", "session_id": "s", "transcript_path": "/t/s.jsonl"}
    hook_with(monkeypatch, None, ["session"], start, Quiet())
    with LocalState(default_path()) as rows:
        assert rows.get(chat.TRANSCRIPT) == {"session_id": "s", "path": "/t/s.jsonl"}


def words_pending(state: Path, words: str) -> None:
    pending_for(state, "abcd1234", "Sign off ACME-2?", ["Sign off", "Not yet"])
    path = state / "pending" / "abcd1234.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"kind": "sign-off", "key": "ACME-2", "words": words}))


@pytest.mark.parametrize(("typed_words", "denied"), [("Use a CI matrix", False), ("Use a matrix job", True)])
def test_the_ask_hook_denies_when_the_chat_words_changed(monkeypatch, tmp_path: Path, capsys, typed_words, denied):
    from deckhand import chat
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState
    from tests.test_chat import skill, typed, write

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    words_pending(tmp_path, "Use a CI matrix")
    transcript = write(tmp_path, [typed("Plan the export.", "u0"), skill("ACME-2", "a1"), typed(typed_words, "u1")])
    payload = asked("Sign off", ["Sign off", "Not yet"], "Sign off ACME-2?") | {
        "session_id": "s2",
        "transcript_path": str(transcript),
    }
    run(monkeypatch, ["ask"], payload)
    out = capsys.readouterr().out
    if denied:
        decision = json.loads(out)["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
        assert decision["permissionDecisionReason"] == hook.WORDS_CHANGED
        assert answers.bound("toolu_1", tmp_path) is None
        with LocalState(default_path()) as rows:
            assert rows.get(chat.TRANSCRIPT) == {"session_id": "s2", "path": str(transcript)}
    else:
        assert out == ""
        assert answers.bound("toolu_1", tmp_path) == "abcd1234"


def test_the_ask_hook_takes_a_sign_off_after_a_conversation_whatever_was_typed(monkeypatch, tmp_path: Path, capsys):
    from tests.test_chat import typed, write

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    words_pending(tmp_path, "")
    path = tmp_path / "pending" / "abcd1234.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"chat": REPLIED, "replied": REPLIED}))
    payload = asked("Sign off", ["Sign off", "Not yet"], "Sign off ACME-2?")
    payload |= {"transcript_path": str(write(tmp_path, [typed("no, go on", "u1")]))}
    run(monkeypatch, ["ask"], payload)
    assert put(capsys) == ["\n".join([*REPLIED, "", "Sign off ACME-2?"])]
    assert answers.bound("toolu_1", tmp_path) == "abcd1234"


def test_the_ask_hook_ignores_chat_words_on_a_dialog_that_carries_none(monkeypatch, tmp_path: Path, capsys):
    from tests.test_chat import typed, write

    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    pending_for(tmp_path, "abcd1234", "Q?", ["Wide", "Narrow"])
    path = tmp_path / "pending" / "abcd1234.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"kind": "finding"}))
    payload = asked("Finding", ["Wide", "Narrow"]) | {"transcript_path": str(write(tmp_path, [typed("hi", "u1")]))}
    run(monkeypatch, ["ask"], payload)
    assert capsys.readouterr().out == ""
    assert answers.bound("toolu_1", tmp_path) == "abcd1234"


def test_a_dialog_with_chat_words_and_no_transcript_path_is_not_denied(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    words_pending(tmp_path, "Use a CI matrix")
    run(monkeypatch, ["ask"], asked("Sign off", ["Sign off", "Not yet"], "Sign off ACME-2?"))
    assert capsys.readouterr().out == ""
    assert answers.bound("toolu_1", tmp_path) == "abcd1234"


def prompt_note(kind: str = "permission_prompt", message: str = "Claude needs network access to pypi.org") -> dict:
    return {"hook_event_name": "Notification", "notification_type": kind, "message": message}


def hand_on_story(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from tests.test_step_decide import feature_store

    (tmp_path / "isolated-config").mkdir(exist_ok=True)
    (tmp_path / "isolated-config" / "config.toml").write_text('team_key = "ACME"\n')
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    return feature_store()


@pytest.mark.parametrize("kind", ["permission_prompt", "elicitation_dialog"])
def test_a_prompt_notification_records_a_gap_for_a_hand(monkeypatch, capsys, tmp_path: Path, kind):
    store = hand_on_story(monkeypatch, tmp_path)
    hook_with(monkeypatch, store, ["prompt"], prompt_note(kind))
    [held] = store.records("s1")
    assert (held.kind, held.data["event"], held.data["reason"]) == (
        "permission-gap",
        "Notification",
        "Claude needs network access to pypi.org",
    )
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


def test_a_notification_that_is_no_prompt_records_nothing(monkeypatch, capsys, tmp_path: Path):
    store = hand_on_story(monkeypatch, tmp_path)
    hook_with(monkeypatch, store, ["prompt"], prompt_note("idle_prompt"))
    assert store.records("s1") == []


def test_a_notification_right_after_its_permission_request_keeps_the_requests_command(monkeypatch, tmp_path: Path):
    store = hand_on_story(monkeypatch, tmp_path)
    request = {"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "git log"}}
    hook_with(monkeypatch, store, ["permission"], request)
    hook_with(monkeypatch, store, ["prompt"], prompt_note())
    [held] = store.records("s1")
    assert (held.data["tool"], held.data["command"]) == ("Bash", "git log")


def test_a_notification_right_after_a_denial_is_recorded_as_the_prompt(monkeypatch, tmp_path: Path):
    store = hand_on_story(monkeypatch, tmp_path)
    hook_with(monkeypatch, store, ["permission"], GAP)
    hook_with(monkeypatch, store, ["prompt"], prompt_note())
    assert sorted(r.data["event"] for r in store.records("s1")) == ["Notification", "PermissionDenied"]


def test_a_spike_notification_right_after_a_denial_is_kept(monkeypatch, tmp_path: Path):
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState

    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_SPIKE", "abc123")
    hook_with(monkeypatch, Raising(), ["permission"], GAP)
    hook_with(monkeypatch, Raising(), ["prompt"], prompt_note())
    with LocalState(default_path()) as rows:
        held = rows.get("spike-gap:abc123") or []
    assert [g["event"] for g in held] == ["PermissionDenied", "Notification"]


def test_a_prompt_notification_is_recorded_again_with_a_new_time(monkeypatch, tmp_path: Path):
    store = hand_on_story(monkeypatch, tmp_path)
    hook_with(monkeypatch, store, ["prompt"], prompt_note())
    [first] = store.records("s1")
    hook_with(monkeypatch, store, ["prompt"], prompt_note())
    [again] = store.records("s1")
    assert again.at > first.at


@pytest.mark.parametrize("payload", [prompt_note(), "not json"])
def test_a_captain_prompt_notification_prints_and_records_nothing(monkeypatch, capsys, payload):
    from tests.test_step_decide import feature_store

    store = feature_store()
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    hook_with(monkeypatch, store, ["prompt"], payload)
    assert capsys.readouterr().out == ""
    assert store.records("s1") == []


def test_a_spike_prompt_notification_is_kept_unless_its_request_just_was(monkeypatch, tmp_path: Path):
    from deckhand.store.local import default_path
    from deckhand.store.state import LocalState

    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_SPIKE", "abc123")
    hook_with(monkeypatch, Raising(), ["prompt"], prompt_note())
    request = {"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "git log"}}
    hook_with(monkeypatch, Raising(), ["permission"], request)
    hook_with(monkeypatch, Raising(), ["prompt"], prompt_note())
    with LocalState(default_path()) as rows:
        held = rows.get("spike-gap:abc123") or []
    assert [g["event"] for g in held] == ["Notification", "PermissionRequest"]


def test_the_notification_hook_starts_deckhand_for_prompts_and_dialogs():
    [entry] = hooks()["Notification"]
    assert entry["matcher"] == "permission_prompt|elicitation_dialog"
    [command] = entry["hooks"]
    assert (
        command["command"]
        == '[ -n "$DECKHAND_ROLE" ] || exit 0; "${CLAUDE_PLUGIN_ROOT}/bin/deckhand" hook apply prompt'
    )


def test_a_hand_may_apply_the_prompt_hook(monkeypatch):
    from deckhand.step import hand_may_apply

    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    assert hand_may_apply("hook", ["prompt"])


def test_a_stop_failure_keeps_its_error_for_the_board(monkeypatch, tmp_path: Path, capsys):
    from deckhand import blocked
    from deckhand.store.state import LocalState

    stdin = json.dumps({"hook_event_name": "StopFailure", "error": "server_error"})
    hand = turn_marked(tmp_path, monkeypatch, "hand", "stop", stdin)
    assert hand.turn_failures == 1
    with LocalState(tmp_path / "deckhand.db") as rows:
        kept = rows.get(f"{blocked.STOP_ERROR}hand-ACME-1")
    assert kept is not None and kept["error"] == "server_error" and kept["at"].endswith("Z")
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "")


def test_a_clean_stop_keeps_no_error(monkeypatch, tmp_path: Path):
    from deckhand import blocked
    from deckhand.store.state import LocalState

    turn_marked(tmp_path, monkeypatch, "hand", "stop", '{"hook_event_name": "Stop"}')
    with LocalState(tmp_path / "deckhand.db") as rows:
        assert rows.get(f"{blocked.STOP_ERROR}hand-ACME-1") is None


@pytest.mark.parametrize(
    "command",
    ["deckhand build apply ACME-1 commit --message F && git show --stat HEAD", "git status; deckhand build context X"],
)
def test_a_hand_that_chains_a_deckhand_call_is_told_to_run_it_alone(monkeypatch, capsys, worktree, command):
    assert run(monkeypatch, ["bash"], hand_bash(command, worktree)) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert (out["permissionDecision"], out["permissionDecisionReason"]) == ("deny", hook.CHAINED)


def test_a_hands_lone_deckhand_call_passes(monkeypatch, capsys, worktree):
    assert run(monkeypatch, ["bash"], hand_bash("deckhand build context ACME-1 2>&1", worktree)) == 0
    assert capsys.readouterr().out == ""


def test_a_hands_chain_of_lone_deckhand_calls_passes(monkeypatch, capsys, worktree):
    command = "deckhand build context ACME-1 && deckhand implplan context ACME-1"
    assert run(monkeypatch, ["bash"], hand_bash(command, worktree)) == 0
    assert capsys.readouterr().out == ""
