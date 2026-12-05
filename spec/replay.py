"""Export a state database's records as a minimized replay for the lifecycle invariants."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from deckhand import (
    asks,
    checks,
    claims,
    clock,
    close,
    deadline,
    dialogs,
    features,
    invariants,
    learning,
    queue,
    review,
    signoff,
    status,
    versions,
)
from deckhand.invariants import Entry
from deckhand.policy import STAGES
from deckhand.records import Record, epoch
from deckhand.store import shared

KINDS = {asks.HAND_START, checks.KIND, review.KIND, claims.KIND, *dialogs.KINDS}
LABELS = {
    "Approve",
    "Change",
    signoff.SIGN,
    signoff.NOT_YET,
    signoff.DONE,
    signoff.LATER,
    review.DECLINE,
    review.ACCEPT,
    review.PROCEED,
    review.REWORK,
}
HANDS = {queue.STORY_HAND, queue.DRAFT_HAND, queue.SPIKE}
SPLIT = {signoff.KIND, review.CAP_DECISION}
BUILT = {asks.HAND_START, checks.KIND}
FLAGS = ("passed", "carry")
WORDS = {*STAGES, "feature"}
AGENT = re.compile(r"agent:[a-z]+")

Row = tuple[str, Record]


class Aliases:
    def __init__(self) -> None:
        self._held: dict[str, str] = {}
        self._counts: Counter[str] = Counter()

    def __call__(self, value: str, role: str) -> str:
        if not value:
            return value
        if value not in self._held:
            self._counts[role] += 1
            self._held[value] = f"{role}-{self._counts[role]}"
        return self._held[value]

    def parts(self, text: str, role: str) -> str:
        return ":".join(p if p.isdigit() or p in WORDS else self(p, role) for p in text.split(":"))


def _tables(db: sqlite3.Connection) -> set[str]:
    return {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _operator(db: sqlite3.Connection) -> str | None:
    if "engine" not in _tables(db):
        return None
    row = db.execute("SELECT body FROM engine WHERE key = ?", (status.SNAPSHOT,)).fetchone()
    me = json.loads(row[0]).get("me") if row else None
    return me if isinstance(me, str) and me else None


def _rows(db: sqlite3.Connection) -> tuple[list[Row], set[str]]:
    local: dict[str, list[Record]] = {}
    for issue, body, written in db.execute("SELECT issue, body, written FROM records"):
        at = json.loads(body).get("at") or written
        local.setdefault(issue, []).append(replace(Record.from_json(body), at=at))
    held: dict[str, list[shared.Shared]] = {}
    if "shared" in _tables(db):
        for issue, body in db.execute("SELECT issue, body FROM shared"):
            held.setdefault(issue, []).extend(shared.decoded(issue, json.loads(body)))
    found = [
        (issue, record)
        for issue in dict.fromkeys([*local, *held])
        for record in shared.merged(held.get(issue, []), local.get(issue, []))
    ]
    built = {issue for issue, records in local.items() if any(r.kind in BUILT for r in records)}
    return sorted([*found, *_replaced(found)], key=lambda row: epoch(row[1].at)), built


# A re-approval replaces the approval record, so each earlier approval comes back from its answer's queue record.
def _replaced(rows: list[Row]) -> list[Row]:
    held: dict[str, list[Record]] = {}
    for _, record in rows:
        if record.kind == features.APPROVAL:
            held.setdefault(record.subject, []).append(record)
    found = []
    for issue, timed in rows:
        data = timed.data
        if timed.kind != learning.QUEUE_TIME or data.get("kind") != features.APPROVAL:
            continue
        later = held.get(data.get("subject"), [])
        if data.get("recorded") is not True or not timed.author.startswith(review.PERSON) or not later:
            continue
        if all(epoch(timed.at) < epoch(r.at) for r in later):
            kept = {key: data[key] for key in ("answer", "by") if key in data} | {"nonce": timed.subject}
            approval = Record(features.APPROVAL, data["subject"], timed.version, timed.author, kept, timed.at)
            found.append((issue, approval))
    return found


def read(path: Path) -> tuple[list[Row], set[str], str | None]:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / path.name
        for suffix in ("", "-wal", "-shm"):
            source = path.with_name(path.name + suffix)
            if source.exists():
                shutil.copyfile(source, copy.with_name(copy.name + suffix))
        db = sqlite3.connect(f"{copy.as_uri()}?mode=ro", uri=True)
        try:
            return *_rows(db), _operator(db)
        finally:
            db.close()


def _owned(record: Record) -> str | None:
    if feature := shared.project_of(record.kind, record.subject):
        return feature
    if record.kind in (clock.BUDGET, deadline.KIND):
        return record.subject
    if record.kind == close.KIND:
        return record.subject.partition(":")[0]
    if record.kind == close.OFFER:
        return record.version
    owner, stage, _ = [*record.subject.rsplit(":", 2), "", ""][:3]
    return owner if record.kind == review.KIND and stage == "feature" else None


def _named(rows: list[Row]) -> dict[str, set[str]]:
    named: dict[str, set[str]] = {}
    for issue, record in rows:
        feature = _owned(record)
        named.setdefault(issue, set()).update([feature] if feature else [])
        if record.kind == features.APPROVAL:
            for story in record.data.get(versions.STORIES) or {}:
                named.setdefault(story, set()).add(record.subject)
    return named


def _features(rows: list[Row], given: dict[str, str]) -> list[str]:
    named = _named(rows)
    every = set().union(*named.values())
    approved = {record.subject for _, record in rows if record.kind == features.APPROVAL}
    only = every if len(every) == 1 and every <= approved else set()
    found = []
    for issue, record in rows:
        held = named[issue]
        if feature := _owned(record) or given.get(issue):
            found.append(feature)
        elif len(held) == 1 or (not held and only):
            found.append(next(iter(held or only)))
        else:
            raise SystemExit(f"replay: issue {issue} names {len(held)} features; pass --feature {issue}=FEATURE")
    return found


def _data(record: Record, alias: Aliases) -> dict:
    data = record.data
    kept = {key: data[key] for key in FLAGS if type(data.get(key)) is bool}
    if data.get("kind") in HANDS:
        kept["kind"] = data["kind"]
    if "answer" in data:
        kept["answer"] = data["answer"] if data["answer"] in LABELS else True
    if "by" in data:
        kept["by"] = alias(data["by"], "person")
    if "nonce" in data:
        kept["nonce"] = True
    if record.kind == review.KIND:
        kept["head"] = alias(review.reviewed(record), "head")
        kept["findings"] = [_finding(f, alias) for f in data["findings"]]
    return kept


def _finding(finding: dict, alias: Aliases) -> dict:
    kept = {"id": alias(finding["id"], "finding")}
    if finding.get("severity") in review.SEVERITIES:
        kept["severity"] = finding["severity"]
    return kept


def _author(record: Record) -> str:
    if record.author.startswith(review.PERSON):
        return review.PERSON
    if AGENT.fullmatch(record.author):
        return record.author
    raise SystemExit(f"replay: a {record.kind} record has an author that is neither a person nor a named agent")


def _minimized(record: Record, alias: Aliases) -> Record:
    subject = alias.parts(record.subject, "finding" if record.kind == review.DECISION else "ref")
    role = "head" if record.kind == checks.KIND else "ref"
    version = alias.parts(record.version, role) if record.kind in SPLIT else alias(record.version, role)
    return Record(record.kind, subject, version, _author(record), _data(record, alias), record.at)


# A story built elsewhere has its checks and rounds there, but its approval still covers its feature.
def _witnessed(rows: list[Row], built: set[str]) -> tuple[list[Row], int]:
    elsewhere = {issue for issue, record in rows if record.kind == claims.KIND} - built
    kept = [(issue, record) for issue, record in rows if issue not in elsewhere or record.kind == features.APPROVAL]
    return kept, len(elsewhere)


# The operator is aliased after the records, so their aliases do not hang on whether the state has a snapshot.
def replay(rows: list[Row], given: dict[str, str], me: str | None = None) -> dict[str, list[Entry]]:
    kept = [row for row in rows if row[1].kind in KINDS]
    alias = Aliases()
    found = [
        (alias(issue, "issue"), alias(feature, "feature"), _minimized(record, alias))
        for (issue, record), feature in zip(kept, _features(kept, given), strict=True)
    ]
    operator = alias(me, "person") if me else ""
    history: dict[str, list[Entry]] = {}
    for key, feature, record in found:
        history.setdefault(key, []).append(Entry(feature, record, operator))
    return history


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path, help="the run's state database")
    parser.add_argument("out", type=Path, help="the replay to write")
    parser.add_argument("--feature", action="append", default=[], metavar="ISSUE=FEATURE")
    args = parser.parse_args(argv)
    pairs = [pair.partition("=") for pair in args.feature]
    if any(not issue or not sep or not feature for issue, sep, feature in pairs):
        parser.error("--feature takes ISSUE=FEATURE")
    given = {issue: feature for issue, _, feature in pairs}
    rows, built, me = read(args.db)
    rows, left = _witnessed(rows, built)
    if left:
        print(
            f"replay: left out {left} {'story' if left == 1 else 'stories'} with no hand-start or checks in this state",
            file=sys.stderr,
        )
    args.out.write_text(invariants.dump(replay(rows, given, me)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
