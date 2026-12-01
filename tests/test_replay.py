from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from pathlib import Path

import pytest

from deckhand import asks, checks, features, queue, review, signoff
from deckhand.records import Record, iso
from deckhand.store import shared
from deckhand.store.cache import SharedCache
from deckhand.store.local import LocalRecords, connect
from tests.conftest import ROOT

_found = importlib.util.spec_from_file_location("replay", ROOT / "spec" / "replay.py")
assert _found is not None and _found.loader is not None
replay = importlib.util.module_from_spec(_found)
_found.loader.exec_module(replay)

ISSUE = "0b6c8a52-1111-4222-8333-444455556666"
FEATURE = "7d2e9f10-aaaa-4bbb-8ccc-dddddddddddd"
WRITER = "5e4d3c2b-1234-4567-89ab-cdef01234567"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}")


def at(second: int) -> str:
    return iso(second * 1000)


def put(path: Path, *rows: tuple[int, Record]) -> Path:
    connect(path).close()
    db = sqlite3.connect(path)
    with db:
        for second, record in rows:
            values = (ISSUE, record.kind, record.subject, record.to_json(), at(second))
            db.execute("INSERT INTO records (issue, kind, subject, body, written) VALUES (?, ?, ?, ?, ?)", values)
    db.close()
    return path


def exported(path: Path) -> list[dict]:
    out = path.with_suffix(".jsonl")
    assert replay.main([str(path), str(out), "--feature", f"{ISSUE}={FEATURE}"]) == 0
    return [json.loads(line) for line in out.read_text().splitlines()]


def round_record(n: int, findings: list[dict], **data: object) -> Record:
    body = {"target_hash": f"t{n}", "findings": findings, "base_hash": "", "scoped": False, **data}
    return Record(review.KIND, f"{ISSUE}:branch:{n}", f"t{n}", "agent:review", body)


def sign(answer: str) -> Record:
    return Record(signoff.KIND, ISSUE, "c1:d1", "person:sess", {"answer": answer, "nonce": "ab12cd34", "by": WRITER})


def test_a_free_text_answer_becomes_true(tmp_path: Path):
    assert exported(put(tmp_path / "a.db", (1, sign("Ship it, Ann"))))[0]["data"]["answer"] is True
    assert exported(put(tmp_path / "b.db", (1, sign(signoff.SIGN))))[0]["data"]["answer"] == signoff.SIGN


def test_a_flag_is_kept_only_when_it_is_a_bool(tmp_path: Path):
    path = put(
        tmp_path / "a.db",
        (1, Record(checks.KIND, ISSUE, "c1", "agent:checks", {"passed": "yes"})),
        (2, round_record(1, [], carry=True)),
        (3, round_record(2, [], carry="1")),
    )
    assert [row["data"].get("passed", row["data"].get("carry")) for row in exported(path)] == [None, True, None]


def test_a_hand_kind_is_kept_only_when_known(tmp_path: Path):
    start = Record(asks.HAND_START, ISSUE, "v1", "agent:hand", {"kind": queue.STORY_HAND})
    odd = Record(asks.HAND_START, ISSUE, "v2", "agent:hand", {"kind": "acme-secret"})
    path = put(tmp_path / "a.db", (1, start))
    assert exported(path)[0]["data"] == {"kind": queue.STORY_HAND}
    assert exported(put(tmp_path / "b.db", (1, odd)))[0]["data"] == {}


def test_an_author_that_is_no_person_or_named_agent_refuses(tmp_path: Path):
    path = put(tmp_path / "a.db", (1, Record(checks.KIND, ISSUE, "c1", "ann@acme.test", {"passed": True})))
    with pytest.raises(SystemExit) as refused:
        exported(path)
    assert str(refused.value) == "replay: a checks record has an author that is neither a person nor a named agent"


def test_an_unknown_severity_is_dropped(tmp_path: Path):
    path = put(tmp_path / "a.db", (1, round_record(1, [{"id": "f1", "severity": "P1"}, {"id": "f2", "severity": "x"}])))
    assert exported(path)[0]["data"]["findings"] == [{"id": "finding-1", "severity": "P1"}, {"id": "finding-2"}]


def test_an_unlisted_kind_with_a_nonce_is_left_out(tmp_path: Path):
    void = Record(signoff.VOID, f"{ISSUE}:ab12cd34", "c1", "agent:merge", {"nonce": "ab12cd34"})
    path = put(tmp_path / "a.db", (1, void), (2, sign(signoff.SIGN)))
    assert [row["kind"] for row in exported(path)] == [signoff.KIND]


def snapshot_of(path: Path, *records: Record) -> None:
    held = [shared.Shared("att-1", ISSUE, record, n, WRITER) for n, record in enumerate(records, 1)]
    metadata = shared.snapshot(held, WRITER, at(9), "tok-1")
    attachment = {"id": "att-1", "creator": WRITER, "url": "https://linear.invalid/a", "metadata": metadata}
    SharedCache(path).absorb(ISSUE, [attachment])


def test_a_schema_6_database_replays_its_shared_records_in_order(tmp_path: Path):
    path = tmp_path / "state.db"
    stamps = iter([at(2), at(4)])
    local = LocalRecords(path, now=lambda: next(stamps))
    local.put_record(ISSUE, Record(asks.HAND_START, ISSUE, "v1", "agent:hand", {"kind": queue.STORY_HAND}))
    local.put_record(ISSUE, Record(checks.KIND, ISSUE, "c1", "agent:checks", {"passed": True}))
    approval = Record(features.APPROVAL, FEATURE, "a1", "person:sess", {"answer": "Approve", "by": WRITER}, at(1))
    snapshot_of(path, approval, Record(**{**vars(sign(signoff.SIGN)), "at": at(5)}))
    text = path.with_suffix(".jsonl")
    assert replay.main([str(path), str(text)]) == 0
    rows = [json.loads(line) for line in text.read_text().splitlines()]
    assert [(row["kind"], row["subject"], row["at"]) for row in rows] == [
        (features.APPROVAL, "feature-1", at(1)),
        (asks.HAND_START, "issue-1", at(2)),
        (checks.KIND, "issue-1", at(4)),
        (signoff.KIND, "issue-1", at(5)),
    ]
    assert not UUID.search(text.read_text())


def test_a_record_held_locally_and_shared_is_replayed_once_from_shared(tmp_path: Path):
    path = put(tmp_path / "state.db", (3, sign(signoff.NOT_YET)))
    snapshot_of(path, Record(**{**vars(sign(signoff.SIGN)), "at": at(5)}))
    rows = exported(path)
    assert [(row["kind"], row["data"]["answer"], row["at"]) for row in rows] == [(signoff.KIND, signoff.SIGN, at(5))]
