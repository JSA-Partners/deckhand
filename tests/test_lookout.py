from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

from deckhand.records import Record
from deckhand.store.local import LocalRecords

LOOKOUT = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "lookout"
ISSUE = "7c1f3a52-0b7e-4c1e-9a55-3f7a1d2b9e10"


def script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, LOOKOUT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def queue_time(store: LocalRecords, subject: str, kind: str, shown: str, answered: str | None, answer: str | None):
    data = {"kind": kind, "subject": subject, "shown": shown, "answered": answered, "answer": answer}
    data |= {"recorded": answer is not None, "by": "ana"}
    store.put_record(ISSUE, Record("queue-time", subject, "v1", "ana", data))


def test_time_study_reads_queue_time_from_deckhands_own_database(tmp_path: Path) -> None:
    study = script("time_study")
    db = tmp_path / "deckhand.db"
    store = LocalRecords(db)
    queue_time(store, "a", "approval", "2026-12-01T10:00:00.000Z", "2026-12-01T10:01:00.000Z", "approve")
    queue_time(store, "b", "approval", "2026-12-01T11:00:00.000Z", "2026-12-01T11:05:00.000Z", "approve")
    queue_time(store, "c", "approval", "2026-12-01T12:00:00.000Z", "2026-12-01T12:03:00.000Z", None)
    rows = study.load(db, datetime(2026, 11, 1, tzinfo=UTC))
    assert len(rows) == 3
    assert study.summary(rows) == ["approval: 3 answered, median 3m, 90th percentile 5m, 1 with no record"]


def test_time_study_opens_the_database_read_only(tmp_path: Path) -> None:
    db = tmp_path / "deckhand.db"
    LocalRecords(db)
    connection = script("time_study").open_readonly(db)
    with pytest.raises(sqlite3.OperationalError):
        connection.execute("DELETE FROM records")


def test_the_scanner_flags_a_typed_gate_and_a_raw_push(tmp_path: Path) -> None:
    transcript = tmp_path / "abc12345.jsonl"
    turns = [
        {"type": "user", "cwd": str(tmp_path), "message": {"role": "user", "content": "go"}},
        {
            "type": "assistant",
            "cwd": str(tmp_path),
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "git push origin main"}}],
            },
        },
    ]
    transcript.write_text("\n".join(json.dumps(turn) for turn in turns) + "\n")
    _, evidence = script("scan_sessions").scan(transcript, 1_000_000)
    assert "  typed a gate: go" in evidence
    assert "  worked around it: git push origin main" in evidence


def test_the_skill_names_no_home_path_or_client() -> None:
    files = [path for path in LOOKOUT.rglob("*") if path.is_file() and path.suffix != ".pyc"]
    assert len(files) == 5
    for path in files:
        text = path.read_text()
        for banned in ("/Users/", "Fogline", "fogline", "jsapartners", "/.claude/projects/"):
            assert banned not in text, f"{path.name} names {banned}"
