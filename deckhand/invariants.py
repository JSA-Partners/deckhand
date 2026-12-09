from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from deckhand import asks, checks, claims, features, queue, review, settle, signoff
from deckhand.records import Record, epoch


@dataclass(frozen=True)
class Entry:
    feature: str
    record: Record
    operator: str = ""


History = Mapping[str, list[Entry]]


def _when(record: Record) -> float:
    return epoch(record.at) if record.at else 0.0


def _records(entries: list[Entry]) -> list[Record]:
    return sorted((e.record for e in entries), key=_when)


def _before(records: list[Record], record: Record) -> list[Record]:
    return [r for r in records if _when(r) < _when(record)]


def _by_person(record: Record) -> bool:
    return record.author.startswith(review.PERSON)


def _decided_by_person(record: Record) -> bool:
    return record.kind != review.CAP_DECISION or _by_person(record)


def approved_before_build(history: History) -> list[str]:
    approved: dict[str, list[float]] = {}
    for entries in history.values():
        for e in entries:
            if e.record.kind == features.APPROVAL and _by_person(e.record):
                approved.setdefault(e.feature, []).append(_when(e.record))
    found = []
    for issue, entries in history.items():
        for e in entries:
            start = e.record
            if start.kind != asks.HAND_START or start.data.get("kind") != queue.STORY_HAND:
                continue
            if not any(at < _when(start) for at in approved.get(e.feature, [])):
                missing = f"no earlier person approval of feature {e.feature}"
                found.append(f"{issue}: the story hand started at {start.at} with {missing}")
    return found


# Checks and review rounds stay in the signer's own state, so a teammate's sign-off has none in this one.
def _teammates(entry: Entry) -> bool:
    by = entry.record.data.get("by")
    return bool(entry.operator and by and by != entry.operator)


def ready_only_signed_reviewed(history: History) -> list[str]:
    found = []
    for issue, entries in history.items():
        records = _records(entries)
        for entry in sorted(entries, key=lambda e: _when(e.record)):
            sign = entry.record
            if sign.kind != signoff.KIND or not _by_person(sign) or sign.data.get("answer") != signoff.SIGN:
                continue
            if _teammates(entry):
                continue
            head, earlier = signoff.signed_head(sign), _before(records, sign)
            if not checks.passing(earlier, issue, head):
                found.append(f"{issue}: signed off at {head} with no passing checks at {head} before it")
            if not any(r.kind == review.KIND and review.reviewed(r) == head for r in earlier):
                found.append(f"{issue}: signed off at {head} with no review round of {head} before it")
    return found


def _agent_decides(record: Record) -> bool:
    if _by_person(record) or "answer" not in record.data:
        return False
    return "nonce" in record.data or (record.kind == review.DECISION and record.author != settle.AUTHOR)


def person_only_decides(history: History) -> list[str]:
    return [
        f"{issue}: {r.kind} {r.subject} is a decision authored {r.author}"
        for issue, entries in history.items()
        for r in _records(entries)
        if _agent_decides(r)
    ]


def reruns_converge(history: History) -> list[str]:
    found = []
    for issue, entries in history.items():
        seen: set[str] = set()
        for r in _records(entries):
            key = json.dumps([r.kind, r.subject, r.version, r.author, r.data], sort_keys=True)
            if key in seen:
                found.append(f"{issue}: {r.kind} {r.subject} at version {r.version} is held twice")
            seen.add(key)
    return found


def one_claim_wins(history: History) -> list[str]:
    found = []
    for issue, entries in history.items():
        records = _records(entries)
        if not any(r.kind == claims.KIND for r in records):
            continue
        for sign in (r for r in records if r.kind == signoff.KIND):
            by = sign.data.get("by")
            if not any(r.kind == claims.KIND and r.data.get("by") == by for r in _before(records, sign)):
                found.append(f"{issue}: signed off by {by}, who claimed it at no time before")
    return found


def rounds_bounded(history: History) -> list[str]:
    found = []
    for issue, entries in history.items():
        records = _records(entries)
        for round in (r for r in records if r.kind == review.KIND):
            prefix = round.subject.rsplit(":", 1)[0]
            upto = [r for r in records if _when(r) <= _when(round) and _decided_by_person(r)]
            counted, _ = review.counted(upto, prefix)
            count = review.p1_rounds(counted, review.excused(upto, prefix), review.proceeded(upto, prefix))
            if count > review.CAP:
                past = f"past the cap of {review.CAP}, with no proceed from the person"
                found.append(f"{issue}: {prefix} round {review.round_number(round)} makes {count} P1 rounds, {past}")
    return found


ALL: dict[str, Callable[[History], list[str]]] = {
    "ApprovedBeforeBuild": approved_before_build,
    "ReadyOnlySignedReviewed": ready_only_signed_reviewed,
    "PersonOnlyDecides": person_only_decides,
    "RerunsConverge": reruns_converge,
    "OneClaimWins": one_claim_wins,
    "RoundsBounded": rounds_bounded,
}


def check(history: History) -> list[str]:
    return [f"{name}: {line}" for name, holds in ALL.items() for line in holds(history)]


_LINE = ("issue", "feature", "kind", "subject", "version", "author", "data", "at")


def load(text: str) -> dict[str, list[Entry]]:
    found: dict[str, list[Entry]] = {}
    for line in filter(str.strip, text.splitlines()):
        row = json.loads(line)
        fields = {name: row[name] for name in _LINE[2:]}
        found.setdefault(row["issue"], []).append(Entry(row["feature"], Record(**fields), row.get("operator", "")))
    return found


def dump(history: History) -> str:
    rows = (
        {
            "issue": issue,
            "feature": e.feature,
            **({"operator": e.operator} if e.operator else {}),
            **{name: getattr(e.record, name) for name in _LINE[2:]},
        }
        for issue, entries in history.items()
        for e in entries
    )
    return "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
