from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from deckhand.records import Record, epoch
from deckhand.store import shared
from deckhand.store.local import connect, opened
from deckhand.store.shared import Shared


def _at(attachment: dict) -> str:
    return attachment["metadata"]["at"]


def _covered(rows: list[Shared], won: dict[tuple[str, str], Shared]) -> bool:
    return all(
        (s.record.kind, s.record.subject) in won and won[s.record.kind, s.record.subject].version >= s.version
        for s in rows
    )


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

    # Newest first, a snapshot is kept unless the ones kept already cover its records, so a lagging read drops
    # nothing it lacks and an old snapshot comes back only when it holds something newer ones do not.
    def absorb(self, issue: str, attachments: list[dict]) -> None:
        found = [a for a in attachments if shared.valid(a)]
        if not found:
            return
        with self._locked() as db:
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
                        continue
                    won = shared.winners([*won.values(), *rows])
                    self._keep(db, issue, attachment)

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
        return [found for at, body in rows for found in shared.decoded(at, json.loads(body))]

    def held(self, issue: str) -> list[Shared]:
        with opened(self._path) as db:
            return self._held(db, issue)

    def recorded(self, kind: str) -> list[str]:
        with opened(self._path) as db:
            return sorted({s.issue for s in self._held(db) if s.record.kind == kind})

    def next_version(self, kind: str, subject: str) -> int:
        with opened(self._path) as db:
            cached = [s.version for s in self._held(db) if (s.record.kind, s.record.subject) == (kind, subject)]
            (queued,) = db.execute(
                "SELECT max(version) FROM outbox WHERE kind = ? AND subject = ?", (kind, subject)
            ).fetchone()
        return max([*cached, queued or 0, 0]) + 1

    def queue(self, issue: str, record: Record, version: int) -> int:
        body = json.dumps({"record": record.to_json(), "at": record.at})
        with self._locked() as db:
            last = db.execute(
                "SELECT seq, body FROM outbox WHERE issue = ? AND kind = ? AND subject = ? ORDER BY seq DESC LIMIT 1",
                (issue, record.kind, record.subject),
            ).fetchone()
            if last is not None and json.loads(last[1])["record"] == record.to_json():
                return last[0]
            cursor = db.execute(
                "INSERT INTO outbox (issue, kind, subject, version, body) VALUES (?, ?, ?, ?, ?)",
                (issue, record.kind, record.subject, version, body),
            )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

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

    def landed(self, issue: str, attachment: dict | None, seqs: list[int], replaced: list[str]) -> None:
        with self._locked() as db:
            if attachment is not None:
                self._keep(db, issue, attachment)
            db.execute(f"DELETE FROM outbox WHERE seq IN ({','.join('?' * len(seqs))})", seqs)
            for id in [id for id in replaced if attachment is None or id != attachment["id"]]:
                db.execute("INSERT OR IGNORE INTO deletes (attachment) VALUES (?)", (id,))
                db.execute("DELETE FROM shared WHERE attachment = ?", (id,))

    def forget(self, attachment: str) -> None:
        with self._locked() as db:
            db.execute("DELETE FROM shared WHERE attachment = ?", (attachment,))
            db.execute("DELETE FROM deletes WHERE attachment = ?", (attachment,))

    def waiting(self) -> list[str]:
        with opened(self._path) as db:
            return [issue for (issue,) in db.execute("SELECT DISTINCT issue FROM outbox ORDER BY issue")]

    def doomed(self) -> list[str]:
        with opened(self._path) as db:
            return [id for (id,) in db.execute("SELECT attachment FROM deletes ORDER BY attachment")]
