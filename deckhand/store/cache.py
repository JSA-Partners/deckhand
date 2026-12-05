from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from deckhand import retry
from deckhand.records import Record, epoch
from deckhand.store import shared
from deckhand.store.local import connect, opened
from deckhand.store.shared import Shared

# The app and person stores of one process share the viewer; a state folder can pass to another person.
_KNOWN: dict[Path, str] = {}


def _at(attachment: dict) -> str:
    return attachment["metadata"]["at"]


def _covered(rows: list[Shared], won: dict[tuple[str, str], Shared]) -> bool:
    return all(
        (s.record.kind, s.record.subject) in won and won[s.record.kind, s.record.subject].version >= s.version
        for s in rows
    )


_SHARED = sorted(shared.SHARED_KINDS)
_KINDS = ",".join("?" * len(_SHARED))
_MARK = "UPDATE records SET outbox = ? WHERE issue = ? AND kind = ? AND subject = ?"


def _legacy(db: sqlite3.Connection, marked: bool = False) -> list[tuple[str, Record]]:
    rows = db.execute(
        f"SELECT issue, body, written FROM records WHERE (outbox IS NULL OR ?) AND kind IN ({_KINDS}) "
        "ORDER BY issue, kind, subject",
        (marked, *_SHARED),
    ).fetchall()
    return [(issue, replace(Record.from_json(body), at=written)) for issue, body, written in rows]


def _scope(issue: str, kind: str, subject: str) -> tuple[str, str, str]:
    return ("" if kind in shared.FEATURE_KINDS else issue, kind, subject)


def _forget_row(db: sqlite3.Connection, issue: str, record: Record) -> None:
    db.execute("DELETE FROM records WHERE issue = ? AND kind = ? AND subject = ?", (issue, record.kind, record.subject))


def _newer(held: Shared, record: Record) -> bool:
    return epoch(held.record.at) >= epoch(record.at)


def _token(attachment: dict) -> object:
    return attachment["metadata"].get("token")


def _settle(db: sqlite3.Connection, attachments: list[dict]) -> None:
    for attachment in attachments:
        token = _token(attachment)
        if isinstance(token, str):
            db.execute("DELETE FROM records WHERE outbox = ?", (token,))
            db.execute("DELETE FROM unread WHERE token = ?", (token,))


def _doom(db: sqlite3.Connection, attachment: str, writer: str) -> None:
    db.execute("INSERT OR IGNORE INTO deletes (attachment, writer) VALUES (?, ?)", (attachment, writer))


class SharedCache:
    def __init__(self, path: Path) -> None:
        self._path = path
        connect(path).close()

    @contextmanager
    def _locked(self) -> Iterator[sqlite3.Connection]:
        with opened(self._path) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def know(self, viewer: str | None) -> None:
        if viewer is None:
            _KNOWN.pop(self._path, None)
        else:
            _KNOWN[self._path] = viewer

    # Newest first, a snapshot is kept unless the ones kept already cover its records, so a lagging read drops
    # nothing it lacks and an old snapshot comes back only when it holds something newer ones do not.
    # A covered one of the viewer this process knows is deleted, since no later write of theirs names it.
    # Until the viewer is known, a covered one stays cached, so the next write replaces it.
    def absorb(self, issue: str, attachments: list[dict]) -> None:
        found = [a for a in attachments if shared.valid(a)]
        if not found:
            return
        listed = {a["id"] for a in found}
        with self._locked() as db:
            me = _KNOWN.get(self._path)
            doomed = {id for (id,) in db.execute("SELECT attachment FROM deletes")}
            by: dict[str, list[dict]] = {}
            for attachment in found:
                if attachment["id"] not in doomed:
                    by.setdefault(attachment["creator"], []).append(attachment)
            for writer, read in by.items():
                held = db.execute("SELECT body FROM shared WHERE issue = ? AND writer = ?", (issue, writer))
                candidates = {a["id"]: a for a in [*(json.loads(body) for (body,) in held), *read]}
                won: dict[tuple[str, str], Shared] = {}
                db.execute("DELETE FROM shared WHERE issue = ? AND writer = ?", (issue, writer))
                for attachment in sorted(candidates.values(), key=lambda a: (epoch(_at(a)), a["id"]), reverse=True):
                    rows = shared.decoded(issue, attachment)
                    if _covered(rows, won):
                        if attachment["id"] not in listed:
                            continue
                        if me is None:
                            self._keep(db, issue, attachment)
                        elif writer == me:
                            _doom(db, attachment["id"], writer)
                        continue
                    won = shared.winners([*won.values(), *rows])
                    self._keep(db, issue, attachment)
            _settle(db, found)

    @staticmethod
    def _keep(db: sqlite3.Connection, issue: str, attachment: dict) -> None:
        row = (attachment["id"], issue, attachment["creator"], _at(attachment), json.dumps(attachment))
        db.execute("INSERT OR REPLACE INTO shared (attachment, issue, writer, at, body) VALUES (?, ?, ?, ?, ?)", row)

    @staticmethod
    def _held(db: sqlite3.Connection, issue: str | None = None) -> list[Shared]:
        if issue is None:
            rows = db.execute("SELECT issue, body FROM shared").fetchall()
        else:
            rows = db.execute("SELECT issue, body FROM shared WHERE issue = ?", (issue,)).fetchall()
        return [found for held, body in rows for found in shared.decoded(held, json.loads(body))]

    def held(self, issue: str) -> list[Shared]:
        with opened(self._path) as db:
            return self._held(db, issue)

    def recorded(self, kind: str) -> list[str]:
        with opened(self._path) as db:
            return sorted({s.issue for s in self._held(db) if s.record.kind == kind})

    def project_records(self, project: str) -> list[Shared]:
        with opened(self._path) as db:
            held = self._held(db)
        return [s for s in held if shared.project_of(s.record.kind, s.record.subject) == project]

    def project_queued(self, project: str) -> dict[tuple[str, str], int]:
        with opened(self._path) as db:
            rows = db.execute("SELECT kind, subject, max(version) FROM outbox GROUP BY kind, subject").fetchall()
        return {
            (kind, subject): version for kind, subject, version in rows if shared.project_of(kind, subject) == project
        }

    def outbox(self, issue: str) -> list[Record]:
        with opened(self._path) as db:
            rows = db.execute("SELECT body FROM outbox WHERE issue = ? ORDER BY seq", (issue,)).fetchall()
        held = [json.loads(body) for (body,) in rows]
        return [replace(Record.from_json(row["record"]), at=row["at"]) for row in held]

    def next_version(self, kind: str, subject: str) -> int:
        with opened(self._path) as db:
            return self._next(db, kind, subject)

    @classmethod
    def _next(cls, db: sqlite3.Connection, kind: str, subject: str) -> int:
        cached = [s.version for s in cls._held(db) if (s.record.kind, s.record.subject) == (kind, subject)]
        (queued,) = db.execute(
            "SELECT max(version) FROM (SELECT version FROM outbox WHERE kind = ? AND subject = ? "
            "UNION ALL SELECT version FROM unread WHERE kind = ? AND subject = ?)",
            (kind, subject, kind, subject),
        ).fetchone()
        return max([*cached, queued or 0, 0]) + 1

    def queue(self, issue: str, record: Record, version: int) -> int:
        body = json.dumps({"record": record.to_json(), "at": record.at})
        with self._locked() as db:
            last = db.execute(
                "SELECT version, body FROM outbox WHERE issue = ? AND kind = ? AND subject = ? "
                "ORDER BY seq DESC LIMIT 1",
                (issue, record.kind, record.subject),
            ).fetchone()
            if last is not None and json.loads(last[1])["record"] == record.to_json():
                return last[0]
            db.execute(
                "INSERT INTO outbox (issue, kind, subject, version, body) VALUES (?, ?, ?, ?, ?)",
                (issue, record.kind, record.subject, version, body),
            )
        return version

    # A token once sent carries exactly its own rows on every retry; the rows queued since wait for the next build.
    def build(self, issue: str, writer: str) -> tuple[list[Shared], list[str], list[int], str]:
        with self._locked() as db:
            rows = db.execute(
                "SELECT seq, version, body, token FROM outbox WHERE issue = ? ORDER BY seq", (issue,)
            ).fetchall()
            if not rows:
                return [], [], [], ""
            sent = next((token for *_, token in rows if token is not None), None)
            rows = [row for row in rows if row[-1] == sent]
            token = sent or uuid.uuid4().hex
            seqs = [seq for seq, *_ in rows]
            db.execute(f"UPDATE outbox SET token = ? WHERE seq IN ({','.join('?' * len(seqs))})", (token, *seqs))
            own = [s for s in self._held(db, issue) if s.by == writer]
            replaced = [
                id
                for (id,) in db.execute(
                    "SELECT attachment FROM shared WHERE issue = ? AND writer = ? ORDER BY attachment", (issue, writer)
                )
            ]
        queued = []
        for _, version, body, _ in rows:
            held = json.loads(body)
            record = replace(Record.from_json(held["record"]), at=held["at"])
            queued.append(Shared("", issue, record, version, writer))
        merged = shared.winners([*own, *queued]).values()
        return sorted(merged, key=lambda s: (s.record.kind, s.record.subject)), replaced, seqs, token

    # A duplicate's versions stay counted until a read caches it, so no later write falls to or below them.
    def landed(self, issue: str, attachment: dict | None, seqs: list[int], replaced: list[str]) -> list[str]:
        sent = ",".join("?" * len(seqs))
        with self._locked() as db:
            if attachment is None:
                db.execute(
                    f"INSERT INTO unread SELECT token, issue, kind, subject, version FROM outbox WHERE seq IN ({sent})",
                    seqs,
                )
            else:
                self._keep(db, issue, attachment)
                _settle(db, [attachment])
            db.execute(f"DELETE FROM outbox WHERE seq IN ({sent})", seqs)
            doomed = [] if attachment is None else [id for id in replaced if id != attachment["id"]]
            for id in doomed:
                _doom(db, id, attachment["creator"])
                db.execute("DELETE FROM shared WHERE attachment = ?", (id,))
        return doomed

    def forget(self, attachment: str) -> None:
        with self._locked() as db:
            db.execute("DELETE FROM shared WHERE attachment = ?", (attachment,))
            db.execute("DELETE FROM deletes WHERE attachment = ?", (attachment,))

    def queued(self) -> list[str]:
        with opened(self._path) as db:
            return [issue for (issue,) in db.execute("SELECT DISTINCT issue FROM outbox ORDER BY issue")]

    def legacy(self, marked: bool = False) -> list[tuple[str, Record]]:
        with opened(self._path) as db:
            return _legacy(db, marked)

    # Legacy rows join the outbox once, a feature kind on the lowest issue holding it, and stay visible until they land.
    def migrate(self) -> int:
        with self._locked() as db:
            rows = _legacy(db)
            held = self._held(db)
            queued = {_scope(*row) for row in db.execute("SELECT issue, kind, subject FROM outbox")}
            chosen: dict[tuple[str, str, str], tuple[str, Record]] = {}
            for issue, record in rows:
                key = _scope(issue, record.kind, record.subject)
                if key in queued:
                    continue
                if any(_scope(s.issue, s.record.kind, s.record.subject) == key and _newer(s, record) for s in held):
                    _forget_row(db, issue, record)
                    continue
                home, kept = chosen.get(key, (issue, record))
                newest = record if epoch(record.at) > epoch(kept.at) else kept
                chosen[key] = (min(home, issue), newest)
            tokens: dict[str, str] = {}
            for key, (home, record) in chosen.items():
                token = tokens.setdefault(home, uuid.uuid4().hex)
                version = self._next(db, record.kind, record.subject)
                body = json.dumps({"record": record.to_json(), "at": record.at})
                db.execute(
                    "INSERT INTO outbox (issue, kind, subject, version, body, token) VALUES (?, ?, ?, ?, ?, ?)",
                    (home, record.kind, record.subject, version, body, token),
                )
                for issue, other in rows:
                    if _scope(issue, other.kind, other.subject) == key:
                        db.execute(_MARK, (token, issue, other.kind, other.subject))
        return len(chosen)

    def waiting(self) -> int:
        with opened(self._path) as db:
            (queued,) = db.execute("SELECT count(*) FROM outbox").fetchone()
            (legacy,) = db.execute(
                f"SELECT count(*) FROM records WHERE outbox IS NULL AND kind IN ({_KINDS})", _SHARED
            ).fetchone()
            (doomed,) = db.execute(
                "SELECT count(*) FROM deletes WHERE writer = coalesce(?, writer)", (_KNOWN.get(self._path),)
            ).fetchone()
            return queued + legacy + doomed

    def feature_subjects(self, issue: str) -> list[str]:
        feature = ",".join("?" * len(shared.FEATURE_KINDS))
        with opened(self._path) as db:
            rows = db.execute(
                f"SELECT subject FROM outbox WHERE issue = ? AND kind IN ({feature})",
                (issue, *sorted(shared.FEATURE_KINDS)),
            )
            return [subject for (subject,) in rows]

    # A deleted issue's feature record moves to its lowest legacy sibling, else to the feature's anchor.
    def drop(self, issue: str, anchors: dict[str, str] | None = None) -> list[str]:
        anchors = anchors or {}
        dropped: set[str] = set()
        with self._locked() as db:
            rows = db.execute("SELECT seq, kind, subject, token FROM outbox WHERE issue = ?", (issue,)).fetchall()
            tokens: dict[str, str] = {}
            for seq, kind, subject, token in rows:
                siblings = db.execute(
                    "SELECT min(issue) FROM records WHERE outbox = ? AND kind = ? AND subject = ? AND issue != ?",
                    (token, kind, subject, issue),
                ).fetchone()[0]
                home = anchors.get(subject.partition(":")[0]) if kind in shared.FEATURE_KINDS else None
                if kind in shared.FEATURE_KINDS and token is not None and siblings is not None:
                    moved = tokens.setdefault(siblings, uuid.uuid4().hex)
                    db.execute("UPDATE outbox SET issue = ?, token = ? WHERE seq = ?", (siblings, moved, seq))
                    db.execute(
                        "UPDATE records SET outbox = ? WHERE outbox = ? AND kind = ? AND subject = ?",
                        (moved, token, kind, subject),
                    )
                elif home is not None:
                    moved = tokens.setdefault(home, uuid.uuid4().hex)
                    db.execute("UPDATE outbox SET issue = ?, token = ? WHERE seq = ?", (home, moved, seq))
                else:
                    dropped.add(kind)
                    db.execute("DELETE FROM outbox WHERE seq = ?", (seq,))
            db.execute(f"DELETE FROM records WHERE issue = ? AND kind IN ({_KINDS})", (issue, *_SHARED))
            db.execute("DELETE FROM unread WHERE issue = ?", (issue,))
        return sorted(dropped)

    def doomed(self, writer: str) -> list[str]:
        with opened(self._path) as db:
            rows = db.execute("SELECT attachment FROM deletes WHERE writer = ? ORDER BY attachment", (writer,))
            return [id for (id,) in rows]

    def failed(self, key: str, ref: str, problem: str, at: float) -> None:
        with self._locked() as db:
            db.execute(
                "INSERT INTO backoff (key, tries, at, ref, problem) VALUES (?, 1, ?, ?, ?) ON CONFLICT (key) DO UPDATE "
                "SET tries = tries + 1, at = excluded.at, ref = excluded.ref, problem = excluded.problem",
                (key, at, ref, problem),
            )

    def cleared(self, key: str) -> None:
        with self._locked() as db:
            db.execute("DELETE FROM backoff WHERE key = ?", (key,))

    def backing(self, key: str, now: float) -> tuple[str, str] | None:
        with opened(self._path) as db:
            row = db.execute("SELECT tries, at, ref, problem FROM backoff WHERE key = ?", (key,)).fetchone()
        if row is None or now - row[1] >= retry.wait(row[0]):
            return None
        return row[2], row[3]
