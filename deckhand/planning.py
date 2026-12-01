from __future__ import annotations

from typing import TYPE_CHECKING

from deckhand import ops
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.features import Feature

SECTIONS = ("Frame", "Shape", "Examples", "Pre-mortem", "Facts", "Contract", "Invariants")
STORY_MAP = "story map"
HINT_PER_WEEK = 8
WRITTEN = "Written by the person."
DRAFTED = "Drafted by an agent; the person has not approved it yet."
APPROVED = "Drafted by an agent; approved by {name} with the feature."
LEGACY = "Drafted by an agent, accepted by the person."


def _id(feature: Feature, name: str) -> tuple[str, str]:
    return feature.project["id"], "section:" + name


def save_section(store: Store, feature: Feature, name: str, body: str, drafted: bool) -> None:
    if name not in SECTIONS:
        raise Refusal(f"{name!r} is not a planning section; the sections are {', '.join(SECTIONS)}")
    if not body.strip():
        raise Refusal(f"the {name} section is empty")
    text = f"{DRAFTED if drafted else WRITTEN}\n\n{body.strip()}"
    key, purpose = _id(feature, name)
    ops.ensure_document(store, key, purpose, key, name, text, project=True)


def document(store: Store, feature: Feature, name: str) -> dict | None:
    id = ops.create_id(*_id(feature, name))
    return next((d for d in store.project_documents(feature.project["id"]) if d["id"] == id), None)


def _approved(line: str) -> bool:
    head, _, tail = APPROVED.partition("{name}")
    return len(line) > len(head) + len(tail) and line.startswith(head) and line.endswith(tail)


def _provenance(line: str) -> bool:
    return line in (WRITTEN, DRAFTED, LEGACY) or _approved(line)


def _split(body: str) -> tuple[str | None, str]:
    first, _, rest = body.partition("\n")
    return (first, rest.lstrip("\n")) if _provenance(first) else (None, body)


def section(store: Store, feature: Feature, name: str) -> str | None:
    found = document(store, feature, name)
    return _split(found["body"])[1] if found else None


def provenance(store: Store, feature: Feature, name: str) -> str | None:
    found = document(store, feature, name)
    return _split(found["body"])[0] if found else None


def saved_at(store: Store, feature: Feature, name: str) -> str | None:
    found = document(store, feature, name)
    return found["at"] if found else None


def next_section(store: Store, feature: Feature) -> str | None:
    for name in SECTIONS:
        if section(store, feature, name) is None:
            return name
    return None if feature.stories else STORY_MAP


def mark_approved(store: Store, feature: Feature, name: str) -> None:
    for section_name in SECTIONS:
        found = document(store, feature, section_name)
        if found is None:
            continue
        line, rest = _split(found["body"])
        if line == DRAFTED:
            key, purpose = _id(feature, section_name)
            text = f"{APPROVED.format(name=name)}\n\n{rest}"
            ops.ensure_document(store, key, purpose, key, section_name, text, project=True)


# Retried on every read of an approved feature, so a mark lost to a failed write lands later.
def mark_current(store: Store, feature: Feature) -> None:
    held = feature.approval
    if held is not None and not feature.reapproval_due and held.data.get("name"):
        mark_approved(store, feature, str(held.data["name"]))
