from __future__ import annotations

import multiprocessing
import sqlite3
import stat
import threading
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest

from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import local
from deckhand.store.local import SCHEMA_VERSION, LocalRecords, connect, default_path

ID = "7c1f3a52-0b7e-4c1e-9a55-3f7a1d2b9e10"
OTHER = "0d4e8b16-5a2c-4f0e-8d3b-6c9a7e1f2b34"


def checks(subject: str = "s", version: str = "v1") -> Record:
    return Record("checks", subject, version, "person", {"level": 1})


def test_a_record_round_trips_with_its_write_time(tmp_path: Path) -> None:
    store = LocalRecords(tmp_path / "deckhand.db", now=lambda: "2026-01-01T00:00:00.000Z")
    store.put_record(ID, Record("checks", ID, "v1", "person", {"level": 1}))
    found = store.records(ID)
    assert found == [Record("checks", ID, "v1", "person", {"level": 1})]
    assert found[0].at == "2026-01-01T00:00:00.000Z"


def test_a_second_write_of_the_same_kind_and_subject_replaces_the_first(tmp_path: Path) -> None:
    store = LocalRecords(tmp_path / "deckhand.db")
    store.put_record(ID, checks(version="v1"))
    store.put_record(ID, checks(version="v2"))
    found = store.records(ID)
    assert [r.version for r in found] == ["v2"]


def test_records_come_back_in_url_order(tmp_path: Path) -> None:
    store = LocalRecords(tmp_path / "deckhand.db")
    for kind, subject in [("wake", "a"), ("checks", "b"), ("wake", "b"), ("checks", "a")]:
        store.put_record(ID, Record(kind, subject, "v1", "person", {}))
    order = [(r.kind, r.subject) for r in store.records(ID)]
    assert order == [("checks", "a"), ("checks", "b"), ("wake", "a"), ("wake", "b")]


def test_records_of_another_issue_are_not_returned(tmp_path: Path) -> None:
    store = LocalRecords(tmp_path / "deckhand.db")
    store.put_record(ID, checks())
    assert store.records(OTHER) == []


def test_two_connections_write_at_once_without_locking_errors(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    stores = [LocalRecords(path), LocalRecords(path)]
    errors: list[Exception] = []

    def write(store: LocalRecords, start: int) -> None:
        try:
            for n in range(start, 200, 2):
                store.put_record(ID, checks(subject=f"s{n:03d}"))
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=write, args=(store, i)) for i, store in enumerate(stores)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(LocalRecords(path).records(ID)) == 200


def _open_and_write(paths: list[Path], start: Barrier, name: str, report: Queue) -> None:
    errors = []
    for path in paths:
        start.wait(30)
        try:
            store = LocalRecords(path)
            store.put_record(ID, checks(subject=name))
            store.records(ID)
        except Exception as error:
            errors.append(f"{type(error).__name__}: {error}")
    report.put(errors)


def test_two_processes_open_a_fresh_file_at_once(tmp_path: Path) -> None:
    paths = [tmp_path / str(n) / "deckhand.db" for n in range(40)]
    spawn = multiprocessing.get_context("spawn")
    start, report = spawn.Barrier(2), spawn.Queue()
    workers = [spawn.Process(target=_open_and_write, args=(paths, start, name, report)) for name in ("a", "b")]
    for worker in workers:
        worker.start()
    errors = [error for _ in workers for error in report.get(timeout=60)]
    for worker in workers:
        worker.join(60)
    assert errors == []
    for path in paths:
        assert sorted(r.subject for r in LocalRecords(path).records(ID)) == ["a", "b"]


def test_a_second_process_reads_what_the_first_wrote(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    LocalRecords(path).put_record(ID, checks())
    assert [r.subject for r in LocalRecords(path).records(ID)] == ["s"]


def test_an_identifier_instead_of_a_uuid_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    store = LocalRecords(path)
    with pytest.raises(Refusal, match="ACME-17"):
        store.put_record("ACME-17", checks())
    assert store.records(ID) == []
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM records").fetchone() == (0,)


def test_the_file_is_created_with_the_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "deckhand.db"
    LocalRecords(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_connect_makes_the_folder_and_every_table(tmp_path: Path) -> None:
    db = connect(tmp_path / "nested" / "deckhand.db")
    try:
        names = {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        db.close()
    assert {"records", "messages", "hands", "engine"} <= names


def test_the_default_path_follows_the_state_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path))
    assert default_path() == tmp_path / "deckhand.db"


def test_records_refuses_an_identifier(tmp_path: Path) -> None:
    store = LocalRecords(tmp_path / "deckhand.db")
    with pytest.raises(Refusal):
        store.records("ACME-5")


def test_a_corrupt_file_is_refused_in_plain_words(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    path.write_bytes(b"not a database, just some bytes" * 100)
    with pytest.raises(Refusal) as refused:
        LocalRecords(path)
    assert refused.value.rule == f"deckhand.db in the state folder {tmp_path} is corrupt"


def test_a_path_that_cannot_be_opened_is_refused_in_plain_words(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    path.mkdir()
    with pytest.raises(Refusal) as refused:
        LocalRecords(path)
    assert refused.value.rule == f"deckhand.db in the state folder {tmp_path} cannot be opened"


def test_a_read_only_file_is_refused_in_plain_words(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    store = LocalRecords(path)
    path.chmod(0o444)
    try:
        with pytest.raises(Refusal) as refused:
            store.put_record(ID, checks())
    finally:
        path.chmod(0o644)
    assert refused.value.rule == f"deckhand.db in the state folder {tmp_path} is read-only"


def test_a_file_locked_by_another_process_is_refused_in_plain_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "deckhand.db"
    store = LocalRecords(path)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(local, "BUSY_SECONDS", 0)
    try:
        with pytest.raises(Refusal) as refused:
            store.put_record(ID, checks())
    finally:
        holder.close()
    assert refused.value.rule == f"deckhand.db in the state folder {tmp_path} is locked by another process"


def test_opening_an_existing_file_does_not_wait_for_a_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "deckhand.db"
    LocalRecords(path).put_record(ID, checks())
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(local, "BUSY_SECONDS", 0, raising=False)
    try:
        assert [r.subject for r in LocalRecords(path).records(ID)] == ["s"]
    finally:
        holder.close()


def test_a_new_state_folder_is_owner_only(tmp_path: Path) -> None:
    LocalRecords(tmp_path / "state" / "deckhand.db")
    assert stat.S_IMODE((tmp_path / "state").stat().st_mode) == 0o700


def test_an_existing_file_open_to_others_becomes_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    LocalRecords(path)
    path.chmod(0o644)
    LocalRecords(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_recorded_lists_each_issue_holding_a_record_of_a_kind_once(tmp_path: Path) -> None:
    store = LocalRecords(tmp_path / "deckhand.db")
    store.put_record(OTHER, checks("a"))
    store.put_record(OTHER, checks("b"))
    store.put_record(ID, checks())
    store.put_record(ID, Record("wake", "s", "v1", "person", {}))
    assert store.recorded("checks") == sorted([ID, OTHER])
    assert store.recorded("wake") == [ID]
    assert store.recorded("hand-start") == []


def test_local_records_refuse_a_shared_kind(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    store = LocalRecords(path)
    with pytest.raises(ValueError):
        store.put_record(ID, Record("decision-item", "s1:q1", "v1", "person", {"answer": "Yes"}))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM records").fetchone() == (0,)


V2_RECORDS = (
    "CREATE TABLE records (issue TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL, "
    "body TEXT NOT NULL, written TEXT NOT NULL, PRIMARY KEY (issue, kind, subject))"
)
V2_HANDS = (
    "CREATE TABLE hands (name TEXT PRIMARY KEY, ref TEXT NOT NULL, issue TEXT NOT NULL, kind TEXT NOT NULL, "
    "cwd TEXT NOT NULL, wanted TEXT NOT NULL, short TEXT, session TEXT, turn_ended TEXT, "
    "restarts INTEGER NOT NULL DEFAULT 0)"
)
V4_HANDS = V2_HANDS.removesuffix(")") + ", turn_started TEXT, turn_failures INTEGER NOT NULL DEFAULT 0, resumed TEXT)"
V2_REST = (
    "CREATE TABLE messages (seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE NOT NULL, hand TEXT NOT NULL, "
    "kind TEXT NOT NULL, body TEXT NOT NULL, written TEXT NOT NULL, delivered TEXT, acked TEXT)",
    "CREATE TABLE engine (key TEXT PRIMARY KEY, body TEXT NOT NULL, written TEXT NOT NULL)",
)


def built(path: Path, version: int, hands: str) -> None:
    legacy = Record("tier", ID, "v1", "person", {"level": 1})
    with sqlite3.connect(path) as db:
        for table in (V2_RECORDS, hands, *V2_REST):
            db.execute(table)
        db.execute("INSERT INTO records VALUES (?, 'tier', ?, ?, 'w')", (ID, ID, legacy.to_json()))
        db.execute(f"PRAGMA user_version={version}")


def columns(path: Path, table: str) -> set[str]:
    with sqlite3.connect(path) as db:
        return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def test_schema_four_database_opens_as_the_current_schema_with_its_rows_kept(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    built(path, 4, V4_HANDS)
    store = LocalRecords(path)
    assert [(r.kind, r.subject) for r in store.records(ID)] == [("tier", ID)]
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,) == (7,)
    assert {"shared", "outbox", "deletes"} <= {
        name for (name,) in sqlite3.connect(path).execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "outbox" in columns(path, "records")


def test_schema_two_database_opens_as_the_current_schema(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    built(path, 2, V2_HANDS)
    LocalRecords(path)
    assert "outbox" in columns(path, "records")
    assert {"turn_started", "turn_failures", "resumed"} <= columns(path, "hands")
    assert {"attachment", "issue", "writer", "at", "body"} == columns(path, "shared")
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)


def test_schema_five_database_keeps_its_shared_rows_when_it_opens(tmp_path: Path) -> None:
    path = tmp_path / "deckhand.db"
    LocalRecords(path)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO outbox (issue, kind, subject, version, body) VALUES ('s1', 'lean', 's1', 4, '{}')")
        db.execute("INSERT INTO unread VALUES ('t1', 's1', 'lean', 's1', 3)")
        db.execute("INSERT INTO deletes VALUES ('att-1', 'user-a')")
        db.execute("DROP TABLE backoff")
        db.execute("PRAGMA user_version=5")
    LocalRecords(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT issue, kind, version FROM outbox").fetchall() == [("s1", "lean", 4)]
        assert db.execute("SELECT token, version FROM unread").fetchall() == [("t1", 3)]
        assert db.execute("SELECT attachment, writer FROM deletes").fetchall() == [("att-1", "user-a")]
        assert db.execute("SELECT count(*) FROM backoff").fetchone() == (0,)
        assert db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
