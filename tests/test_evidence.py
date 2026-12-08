from __future__ import annotations

import os
from pathlib import Path

import pytest

from deckhand import evidence
from deckhand.evidence import Session
from tests.test_transcripts import SESSION, call, meta, result, typed, write

CACHE = "/home/ana/.claude/plugins/cache/acme/deckhand"


def read_tool(id: str, path: str) -> dict:
    block = {"type": "tool_use", "id": id, "name": "Read", "input": {"file_path": path}}
    return {"type": "assistant", "message": {"content": [block]}}


def ran(command: str, answer: str = "done", error: bool = False) -> list[dict]:
    return [call("t-" + command, command), result("t-" + command, answer, error)]


STARTED = ran("deckhand build context SBX-1", "story: SBX-1")


def lines(tmp_path: Path, rows: list[dict]) -> list[str]:
    found = evidence.scan(write(tmp_path, [*STARTED, *rows]))
    assert found is not None
    return found.lines


def test_a_session_that_never_ran_deckhand_is_not_scanned(tmp_path: Path):
    rows = [*ran("gh api repos/acme/widgets"), typed("why did it stop")]
    assert evidence.scan(write(tmp_path, rows)) is None


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (ran("gh api -X PUT repos/acme/widgets/topics"), "worked around it: gh api -X PUT repos/acme/widgets/topics"),
        (
            ran("gh api repos/acme/widgets/labels -f name=x"),
            "worked around it: gh api repos/acme/widgets/labels -f name=x",
        ),
        (
            ran("gh api graphql -f query='mutation { closeIssue }'"),
            "worked around it: gh api graphql -f query='mutation { closeIssue }'",
        ),
        (ran("gh pr edit 31 --body x"), "worked around it: gh pr edit 31 --body x"),
        (
            ran("curl -s -H 'Authorization: lin_api_abc' https://api.linear.app/graphql"),
            "worked around it: curl -s -H 'Authorization: [redacted]' https://api.linear.app/graphql",
        ),
        (ran('python3 -c "from deckhand import config"'), 'worked around it: python3 -c "from deckhand import config"'),
        (
            ran("sqlite3 ~/.local/state/deckhand/deckhand.db 'delete from hands'"),
            "worked around it: sqlite3 ~/.local/state/deckhand/deckhand.db 'delete from hands'",
        ),
        (
            ran("rm ~/.local/state/deckhand/answers.jsonl"),
            "worked around it: rm ~/.local/state/deckhand/answers.jsonl",
        ),
        (
            ran("deckhand merge apply SBX-1", "Exit code 1\ndeckhand: SBX-1 is not signed off", True),
            "refused: deckhand: SBX-1 is not signed off",
        ),
        (
            ran("deckhand review context SBX-1", "deckhand: review context: no story SBX-1"),
            "refused: deckhand: review context: no story SBX-1",
        ),
        (
            ran("deckhand checks apply SBX-1", "Traceback (most recent call last):\n  File x\nValueError: bad"),
            "traceback: ValueError: bad",
        ),
        (ran("deckhand build --help"), "went looking: deckhand build --help"),
        (
            [*ran("deckhand checks apply SBX-1"), *ran("deckhand checks apply SBX-1 2>&1")],
            "retried: checks apply SBX-1",
        ),
        (
            [read_tool("r1", f"{CACHE}/6.0.0/deckhand/queue.py")],
            f"read deckhand's source: {CACHE}/6.0.0/deckhand/queue.py",
        ),
        ([typed("why did it stop?")], "person said: why did it stop?"),
        ([typed("go")], "typed a gate: go"),
        (ran("git push origin main"), "worked around it: git push origin main"),
    ],
)
def test_each_signal_is_found(tmp_path: Path, rows: list[dict], line: str):
    assert lines(tmp_path, rows) == [f"  {line}"]


def test_what_a_file_or_another_program_printed_is_not_runtime(tmp_path: Path):
    text = "deckhand: build context: rule\nTraceback (most recent call last):\n  File x\nValueError: bad"
    rows = [read_tool("r1", "/work/widgets/notes.md"), result("r1", text)]
    rows += ran("uv run pytest", text, True)
    assert lines(tmp_path, rows) == []


def test_reading_github_is_not_a_workaround(tmp_path: Path):
    rows = ran("gh api repos/acme/widgets/rulesets --jq '.[]'") + ran("gh api graphql -f query='{ viewer { login } }'")
    assert lines(tmp_path, rows) == []


def test_heavier_signals_come_first_and_repeats_once(tmp_path: Path):
    rows = [typed("this is wrong")] * 2 + [*ran("gh pr edit 1")] * 2
    rows += [call(f"h{n}", f"gh issue edit {n}") for n in range(20)]
    found = lines(tmp_path, rows)
    assert found[0] == "  worked around it: gh pr edit 1" and found.count("  worked around it: gh pr edit 1") == 1
    assert found[-1] == "  person said: this is wrong"


def test_reading_a_context_again_is_not_a_retry(tmp_path: Path):
    assert lines(tmp_path, [*ran("deckhand captain context"), *ran("deckhand captain context")]) == []


def test_a_heredoc_body_is_text_not_a_command(tmp_path: Path):
    plan = "cat > PLAN.md <<'EOF'\n1. gh pr edit 31 --body x\ndeckhand build --help\nEOF"
    assert lines(tmp_path, ran(plan)) == []


def test_a_script_fed_to_python_that_calls_linear_is_a_workaround(tmp_path: Path):
    script = "python3 - <<'EOF'\nurlopen('https://api.linear.app/graphql')\nEOF"
    assert lines(tmp_path, ran(script)) == ["  worked around it: urlopen('https://api.linear.app/graphql')"]


def test_the_head_says_who_the_session_is_and_which_deckhand_it_ran(tmp_path: Path):
    rows = [
        {"type": "custom-title", "customTitle": "ana.hand-SBX-1"},
        meta(f"Base directory for this skill: {CACHE}/6.0.0/skills/story"),
    ]
    rows += [
        {
            "type": "assistant",
            "cwd": "/work/widgets",
            "gitBranch": "main",
            "message": {"usage": {"output_tokens": 2_000_000}},
        }
    ]
    found = evidence.scan(write(tmp_path, [*STARTED, *rows]))
    assert found is not None
    head = evidence.head(found, "6.0.1", found.touched + 300)
    assert head == f"{SESSION[:8]} ana.hand-SBX-1 [hand on SBX-1] idle 5m 2M tokens on 6.0.0 (stale, 6.0.1 installed)"
    assert evidence.head(found, "6.0.0", found.touched).endswith("on 6.0.0")


@pytest.mark.parametrize(
    "command",
    [
        'deckhand improve context --around "gh pr create"',
        'deckhand improve apply add --cost speed --text "a hand ran git push by hand"',
        'git commit -m "fix: stop gh issue edit"',
        "echo 'gh api -X PUT repos/acme/widgets'",
        'git commit -m "see deckhand --help"',
    ],
)
def test_a_signal_inside_a_quoted_argument_is_text(tmp_path: Path, command: str):
    assert lines(tmp_path, ran(command)) == []


def test_a_signal_whose_command_is_unquoted_keeps_its_quoted_arguments(tmp_path: Path):
    found = lines(tmp_path, ran('python3 -c "from deckhand import config"'))
    assert found == ['  worked around it: python3 -c "from deckhand import config"']


def test_a_quoted_source_path_is_still_read(tmp_path: Path):
    path = f"{CACHE}/6.0.0/deckhand/steps/hook.py"
    assert lines(tmp_path, ran(f'cat "{path}"')) == [f"  read deckhand's source: {path}"]


def test_a_session_that_only_ran_improve_is_not_scanned(tmp_path: Path):
    rows = ran("deckhand improve context --since 72", "deckhand: improve context: --since takes a number")
    assert evidence.scan(write(tmp_path, rows)) is None


@pytest.mark.parametrize(
    ("answer", "line"),
    [
        ("deckhand: captain context could not be read: OperationalError", "failed"),
        ("mkdir: /x: Operation not permitted", "sandbox refused"),
    ],
)
def test_a_context_that_failed_at_exit_zero_is_found(tmp_path: Path, answer: str, line: str):
    assert lines(tmp_path, ran("deckhand captain context", answer)) == [f"  {line}: {answer}"]


def test_a_checkout_run_is_named(tmp_path: Path):
    found = evidence.scan(write(tmp_path, ran("/work/deckhand/bin/deckhand captain context")))
    assert found is not None and found.versions == ["a checkout"]


def session(id: str, touched: float, lines: list[str], versions: list[str] | None = None) -> Session:
    return Session(id, "", "/work/widgets", "main", 0, versions or [], touched, lines)


def test_blocks_print_sessions_with_evidence_and_count_the_rest():
    found = [session("a" * 8, 100.0, ["  refused: x"]), session("b" * 8, 90.0, [])]
    shown, keys = evidence.blocks(found, None, 100.0, None)
    assert shown == ["aaaaaaaa widgets [main] idle <1m", "  refused: x", "", "Nothing found in 1 other session."]
    assert keys == {"aaaaaaaa:  refused: x"}


def test_new_prints_only_what_no_earlier_new_printed():
    found = [session("a" * 8, 100.0, ["  refused: x", "  refused: y"])]
    shown, keys = evidence.blocks(found, None, 100.0, {"aaaaaaaa:  refused: x"})
    assert shown == ["aaaaaaaa widgets [main] idle <1m", "  refused: y", ""]
    assert keys == {"aaaaaaaa:  refused: y"}


def test_lines_past_the_cap_wait_for_the_next_new():
    found = [session("a" * 8, 100.0, [f"  refused: {n}" for n in range(evidence.PER_SESSION + 2)])]
    shown, keys = evidence.blocks(found, None, 100.0, set())
    assert shown[-2:] == ["  and 2 more", ""]
    later, _ = evidence.blocks(found, None, 100.0, keys)
    assert later[1:] == [f"  refused: {n}" for n in (8, 9)] + [""]


def test_sessions_past_the_cap_are_not_marked_seen():
    found = [session(f"{n:08d}", 100.0 - n, ["  refused: x"]) for n in range(evidence.BLOCKS + 1)]
    _, keys = evidence.blocks(found, None, 100.0, set())
    later, _ = evidence.blocks(found, None, 100.0, keys)
    assert later[0].startswith(f"{evidence.BLOCKS:08d} ")


def test_blocks_stop_at_the_cap():
    found = [session(f"{n:08d}", 100.0 - n, ["  refused: x"]) for n in range(evidence.BLOCKS + 3)]
    shown, _ = evidence.blocks(found, None, 100.0, None)
    assert shown[-1] == "3 more sessions hold evidence; narrow with --since or --new."


def test_versions_line_counts_sessions_by_version():
    found = [session("a", 0, [], ["6.0.0"]), session("b", 0, [], ["6.0.0"]), session("c", 0, [], ["a checkout"])]
    assert (
        evidence.versions_line(found, "6.0.1")
        == "versions: 6.0.0 in 2 sessions (stale), a checkout in 1 session; installed 6.0.1"
    )
    assert evidence.versions_line([], None) == "versions: no session ran deckhand; installed none"


def test_installed_is_the_newest_version_in_the_plugin_cache(tmp_path: Path):
    for version in ("5.1.2", "6.0.0", "6.0.1"):
        launcher = tmp_path / "plugins" / "cache" / "acme" / "deckhand" / version / "bin" / "deckhand"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("")
        if version != "6.0.1":
            os.chmod(launcher, 0o755)
    assert evidence.installed(tmp_path) == "6.0.0"
    assert evidence.installed(tmp_path / "absent") is None
