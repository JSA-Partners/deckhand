from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from deckhand import transcripts

SESSION = "0a1b2c3d-0000-4000-8000-00000000abcd"


def call(id: str, command: str, name: str = "Bash") -> dict:
    block = {"type": "tool_use", "id": id, "name": name, "input": {"command": command}}
    return {"type": "assistant", "cwd": "/work/widgets", "message": {"content": [block]}}


def result(id: str, text: str, error: bool = False) -> dict:
    block = {"type": "tool_result", "tool_use_id": id, "content": text, "is_error": error}
    return {"type": "user", "message": {"content": [block]}}


def typed(text: str) -> dict:
    return {"type": "user", "message": {"content": text}}


def meta(text: str) -> dict:
    return {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": text}]}}


def write(folder: Path, rows: list[dict], session: str = SESSION, age: float = 0.0) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{session}.jsonl"
    file.write_text("".join(json.dumps(row) + "\n" for row in rows))
    if age:
        moment = file.stat().st_mtime - age
        os.utime(file, (moment, moment))
    return file


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(folder))
    return folder


def test_projects_sit_under_the_claude_config_dir(claude: Path):
    assert transcripts.projects() == claude / "projects"


def test_records_come_newest_first_and_skip_broken_lines(tmp_path: Path):
    file = write(tmp_path, [typed("first"), typed("second")])
    with file.open("a") as handle:
        handle.write("{not json\n")
    assert [transcripts.typed(r) for r in transcripts.records(file)] == ["second", "first"]


def test_records_stop_at_the_cap(tmp_path: Path):
    file = write(tmp_path, [typed("old " * 50), typed("new")])
    last = len(json.dumps(typed("new")))
    assert [transcripts.typed(r) for r in transcripts.records(file, cap=last + 2)] == ["new"]


def test_typed_skips_meta_results_commands_and_long_briefs():
    assert transcripts.typed(typed("why did it stop")) == "why did it stop"
    assert transcripts.typed(meta("Base directory for this skill: /x")) == ""
    assert transcripts.typed(result("t1", "deckhand: no")) == ""
    assert transcripts.typed(typed("<command-name>/deckhand:captain</command-name>")) == ""
    assert transcripts.typed(typed("word " * 200)) == ""


def test_recent_lists_transcripts_touched_since_the_cutoff_newest_first(claude: Path):
    root = claude / "projects"
    old = write(root / "a", [typed("x")], "old", age=3 * 3600)
    new = write(root / "b", [typed("x")], "new", age=60)
    newer = write(root / "a", [typed("x")], "newer", age=10)
    cutoff = new.stat().st_mtime - 3600
    assert transcripts.recent(root, cutoff) == [newer, new]
    assert old not in transcripts.recent(root, cutoff)


def test_recent_of_a_missing_folder_is_empty(tmp_path: Path):
    assert transcripts.recent(tmp_path / "absent", 0.0) == []


def test_around_prints_what_surrounds_each_match(claude: Path):
    rows = [typed("start"), call("t1", "deckhand build apply SBX-1 push"), result("t1", "deckhand: no remote", True)]
    rows += [typed("why did it stop"), typed("later"), typed("much later")]
    write(claude / "projects" / "a", rows)
    lines = transcripts.around(claude / "projects", SESSION[:8], "no remote", 1)
    assert lines == [
        "  CALL deckhand build apply SBX-1 push",
        "> RES deckhand: no remote",
        "  USER why did it stop",
    ]


def test_around_names_an_ambiguous_or_unknown_session(claude: Path):
    write(claude / "projects" / "a", [typed("x")], "abc1")
    write(claude / "projects" / "a", [typed("x")], "abc2")
    assert transcripts.around(claude / "projects", "abc", "x", 1) == [
        "2 transcripts start with abc; give more of the id"
    ]
    assert transcripts.around(claude / "projects", "abc1", "nothing", 1) == ["nothing in abc1 matches nothing"]


@pytest.mark.parametrize(
    "text",
    [
        "curl -H 'Authorization: lin_api_abc123' https://api.linear.app/graphql",
        'curl -H "Authorization: Bearer abc.def" x',
        "LINEAR_API_KEY=abc123 python3 x.py",
        "gh auth token ghp_abc123",
    ],
)
def test_redact_hides_credentials(text: str):
    hidden = transcripts.redact(text)
    assert "abc" not in hidden and "[redacted]" in hidden


def test_around_shows_the_first_hits_and_counts_the_rest(claude: Path):
    write(claude / "projects" / "a", [typed(f"hit {n}") for n in range(transcripts.HITS + 3)])
    lines = transcripts.around(claude / "projects", SESSION[:8], "hit", 0)
    assert lines[-1] == "3 more matches; narrow the text"
    assert len(lines) == transcripts.HITS + 1


def test_around_of_an_unreadable_transcript_says_so(claude: Path):
    file = write(claude / "projects" / "a", [typed("x")])
    file.chmod(0)
    try:
        assert transcripts.around(claude / "projects", SESSION[:8], "x", 1) == [f"{SESSION[:8]}: cannot be read"]
    finally:
        file.chmod(0o600)
