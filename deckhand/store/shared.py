from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlencode

from deckhand.records import Record, epoch

SCHEMA = 1
LIMIT = 2**53

STORY_KINDS = frozenset(
    {
        "decision-item",
        "lean",
        "model",
        "stub",
        "tier",
        "state-chart",
        "discovered",
        "implplan",
        "claim",
        "sign-off",
        "sign-off-void",
        "second-sign-off",
        "change-ended",
        "after-merge",
        "after-merge-done",
        "after-merge-person",
        "story-draft",
        "draft-taken",
        "draft-dropped",
        "reshaped",
        "plannable",
        "merged",
    }
)
FEATURE_KINDS = frozenset({"feature-approval", "crew-join", "feature-review"})
TEAM_KINDS = frozenset({"team-settings", "clock", "budget", "cut", "story-cut", "closed", "close", "check-offer"})
SHARED_KINDS = STORY_KINDS | FEATURE_KINDS | TEAM_KINDS

_TEXT = ("kind", "subject", "content", "author", "by", "at")


@dataclass(frozen=True)
class Shared:
    attachment: str
    issue: str
    record: Record
    version: int
    by: str
    url: str = field(default="", compare=False)


def is_shared(kind: str) -> bool:
    return kind in SHARED_KINDS


def project_of(kind: str, subject: str) -> str | None:
    return subject.partition(":")[0] if kind in FEATURE_KINDS else None


def _version(value: Any) -> bool:
    return type(value) is int and 0 < value < LIMIT


def snapshot(records: list[Shared], writer: str, at: str, token: str) -> dict[str, str | int]:
    entries = []
    for held in records:
        if not _version(held.version):
            raise ValueError(f"a shared record version must be between 1 and 2^53, not {held.version}")
        record = held.record
        entries.append(
            {
                "kind": record.kind,
                "subject": record.subject,
                "version": held.version,
                "content": record.version,
                "author": record.author,
                "by": writer,
                "at": record.at,
                "data": record.data,
            }
        )
    return {"schema": SCHEMA, "writer": writer, "at": at, "token": token, "records": json.dumps(entries)}


def writer_of(attachment: dict) -> str | None:
    metadata = attachment.get("metadata")
    if not isinstance(metadata, dict) or type(metadata.get("schema")) is not int or metadata["schema"] != SCHEMA:
        return None
    found = metadata.get("writer")
    if not isinstance(found, str) or found != attachment.get("creator"):
        return None
    try:
        epoch(metadata["at"])
    except (KeyError, TypeError, ValueError):
        return None
    return found


def _entries(attachment: dict) -> list[Any] | None:
    if writer_of(attachment) is None:
        return None
    try:
        found = json.loads(attachment["metadata"].get("records"))
    except (TypeError, ValueError):
        return None
    return found if isinstance(found, list) else None


def valid(attachment: dict) -> bool:
    return _entries(attachment) is not None


def decoded(issue: str, attachment: dict) -> list[Shared]:
    entries = _entries(attachment)
    if entries is None:
        return []
    by = attachment["creator"]
    found = []
    for entry in entries:
        if not isinstance(entry, dict) or not all(isinstance(entry.get(name), str) for name in _TEXT):
            continue
        if not is_shared(entry["kind"]) or entry["by"] != by or not isinstance(entry.get("data"), dict):
            continue
        if not _version(entry.get("version")):
            continue
        record = Record(entry["kind"], entry["subject"], entry["content"], entry["author"], entry["data"], entry["at"])
        found.append(Shared(attachment["id"], issue, record, entry["version"], by, str(attachment.get("url", ""))))
    return found


def url(issue_url: str, writer: str, token: str) -> str:
    return f"{issue_url}?{urlencode({'deckhand': 'records', 'writer': writer, 'token': token})}"


def winners(rows: Iterable[Shared]) -> dict[tuple[str, str], Shared]:
    found: dict[tuple[str, str], Shared] = {}
    for row in rows:
        key = (row.record.kind, row.record.subject)
        held = found.get(key)
        if held is None or (row.version, row.record.at, row.by) > (held.version, held.record.at, held.by):
            found[key] = row
    return found


def merged(held: Iterable[Shared], local: list[Record]) -> list[Record]:
    won = winners(held)
    kept = [r for r in local if not (is_shared(r.kind) and (r.kind, r.subject) in won)]
    held = [replace(s.record, seq=s.version) for s in won.values()]
    return sorted(held + kept, key=lambda r: f"{r.kind}/{r.subject}")
