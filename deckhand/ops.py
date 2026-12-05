from __future__ import annotations

import hashlib
import re
import uuid
from typing import Any

from deckhand.linear.client import DuplicateId
from deckhand.records import Record
from deckhand.ref import Ref
from deckhand.step import Refusal
from deckhand.store import Store


def create_id(key: str, purpose: str) -> str:
    digest = bytearray(hashlib.sha256(f"deckhand\0{key}\0{purpose}".encode()).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x40
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def ensure_issue(store: Store, key: str, purpose: str, **fields: Any) -> str:
    id = create_id(key, purpose)
    if store.issue(id) is not None:
        return id
    try:
        store.create_issue(id, **fields)
    except DuplicateId:
        pass
    return id


def ensure_labels(store: Store, issue: str, labels: list[str], group: list[str]) -> None:
    found = store.issue(issue)
    held = set(found["labels"]) if found is not None else set()
    wanted = (held - set(group)) | set(labels)
    if found is not None and held == wanted:
        return
    store.set_labels(issue, sorted(wanted))


def ensure_issue_text(store: Store, issue: str, title: str, description: str) -> None:
    found = store.issue(issue)
    if found is not None and (found["title"], found["description"]) == (title, description):
        return
    store.set_issue_text(issue, title, description)


def ensure_issue_title(store: Store, issue: str, title: str) -> None:
    found = store.issue(issue)
    if found is not None and found["title"] != title:
        store.set_issue_text(issue, title, found["description"] or "")


# Linear stores markdown rewritten this way: no trailing newline, [ as \[, and _c_ as *c*.
def as_stored(body: str) -> str:
    escaped = re.sub(r"(?<!\\)\[", r"\\[", body.rstrip("\n"))
    return re.sub(r"_([^_\s]+)_", r"*\1*", escaped)


def ensure_document(
    store: Store, key: str, purpose: str, parent: str, title: str, body: str, project: bool = False
) -> str:
    id = create_id(key, purpose)
    found = store.document(id)
    if found is None or found["title"] != title or as_stored(found["body"]) != as_stored(body):
        store.put_document(id, parent, title, body, project)
    return id


def ensure_record(store: Store, issue: str, record: Record) -> int:
    held = next((held for held in store.records(issue) if held.to_json() == record.to_json()), None)
    return held.seq if held is not None else store.put_record(issue, record)


def issue_id_or_none(store: Store, issue: str) -> str | None:
    try:
        ref = Ref.parse(issue)
    except ValueError:
        return issue
    found = store.issue_by_ref(ref)
    return found["id"] if found else None


def _issue_id(store: Store, issue: str) -> str:
    found = issue_id_or_none(store, issue)
    if found is None:
        raise Refusal(f"no issue {issue}")
    return found


def ensure_relation(store: Store, blocker: str, blocked: str) -> None:
    blocker, blocked = _issue_id(store, blocker), _issue_id(store, blocked)
    if (blocker, blocked) not in store.relations(blocker):
        store.relate(blocker, blocked)


def ensure_project(
    store: Store, key: str, purpose: str, team: str, name: str, description: str, labels: list[str] | None = None
) -> str:
    id = create_id(key, purpose)
    wanted = labels or []
    found = store.project(id)
    if found is not None:
        held = set(found["labels"])
        if not set(wanted) <= held:
            store.set_project_labels(id, sorted(held | set(wanted)))
        return id
    try:
        store.create_project(id, team, name, description, wanted)
    except DuplicateId:
        pass
    return id


def ensure_project_dates(store: Store, project: str, start: str | None, target: str | None) -> None:
    found = store.project(project)
    if found is not None and (found["start_date"], found["target_date"]) == (start, target):
        return
    store.set_project_dates(project, start, target)
