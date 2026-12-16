from __future__ import annotations

import json
from typing import TYPE_CHECKING, NamedTuple

from deckhand import planning, review, tiers
from deckhand.records import Record, content_hash
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.features import Feature

STORY_KINDS = ("lean",)
MAP_AUTHOR = "agent:stories"


def _hash(*parts: str) -> str:
    return content_hash("\n".join(content_hash(part) for part in parts))


def item_subject(text: str) -> str:
    return content_hash(text)[:12]


def held(records: list[Record], kind: str, subject: str) -> Record | None:
    found = [r for r in records if r.kind == kind and r.subject == subject]
    return found[-1] if found else None


def mapped(records: list[Record], kind: str, story: str) -> Record | None:
    found = held(records, kind, story)
    return found if found is not None and found.author == MAP_AUTHOR else None


def tier(records: list[Record], story: str) -> tiers.Tier | None:
    found = mapped(records, "tier", story)
    return tiers.from_record(found.data) if found else None


def algorithm(records: list[Record], story: str) -> bool:
    found = mapped(records, "tier", story)
    return found is not None and found.data.get("algorithm") is True


def lean_version(records: list[Record], story: str) -> str:
    found = mapped(records, "tier", story)
    return found.version if found else ""


def lean(records: list[Record], story: str) -> bool | None:
    version = lean_version(records, story)
    answers = [
        r
        for r in records
        if r.kind == "lean" and r.subject == story and r.author.startswith(review.PERSON) and r.version == version
    ]
    said = answers[-1].data.get("answer") if answers else None
    return {tiers.LEAN_ANSWER: True, tiers.NOT_NEEDED: False}.get(said) if isinstance(said, str) else None


def chart(records: list[Record], story: str) -> str:
    found = mapped(records, "state-chart", story)
    text = found.data.get("chart") if found else None
    return text if isinstance(text, str) else ""


def story_text_version(issue: dict) -> str:
    return _hash(issue["title"], issue["description"] or "")


def story_version(issue: dict, records: list[Record]) -> str:
    found = mapped(records, "tier", issue["id"])
    fact = str(found.data.get("fact", "")) if found else ""
    return _hash(story_text_version(issue), found.version if found else "", fact)


def chart_version(chart: str) -> str:
    return content_hash(chart)


def _stub(records: list[Record]) -> dict:
    stub = next((r for r in records if r.kind == "stub"), None)
    return stub.data if stub else {}


def expected_items(records: list[Record]) -> object:
    return _stub(records).get("decisions", [])


class ItemText(NamedTuple):
    ask: str
    name: str
    why: str


# An item mapped before its ask and name were asked for reads its own text for both.
def item_text(records: list[Record], item: str) -> ItemText:
    expected = expected_items(records)
    entries = [e for e in expected if isinstance(e, dict)] if isinstance(expected, list) else []
    found = next((e for e in entries if e.get("item") == item), {})
    said = {name: found.get(name) for name in ItemText._fields}
    ask, name, why = (value if isinstance(value, str) else "" for value in said.values())
    return ItemText(ask or item, name or item, why)


# What the person approved of an item; its ask, name and why are wording, so rewording them voids nothing.
def approved_items(records: list[Record]) -> object:
    expected = expected_items(records)
    if not isinstance(expected, list):
        return expected
    kept = ("item", "draft", "customer_data")
    return [{k: e[k] for k in kept if k in e} if isinstance(e, dict) else e for e in expected]


def item_version(item: str, draft: str) -> str:
    return content_hash(item + "\0" + draft)


# An answer the map has since taken as its draft still decides the item, though the draft's version moved.
def settles(record: Record, item: str, draft: str) -> bool:
    return record.version == item_version(item, draft) or record.data.get("answer") == draft


def answer(records: list[Record], item: str, draft: str) -> str | None:
    found = held([r for r in records if r.author.startswith(review.PERSON)], "decision-item", item_subject(item))
    if found is None or not settles(found, item, draft) or not found.data.get("answer"):
        return None
    return str(found.data["answer"])


def drafts(records: list[Record]) -> dict[str, str]:
    expected = expected_items(records)
    entries = [e for e in expected if isinstance(e, dict)] if isinstance(expected, list) else []
    return {str(e.get("item", "")): str(e.get("draft", "")) for e in entries if not e.get("customer_data")} | {
        str(e.get("item", "")): "" for e in entries if e.get("customer_data")
    }


def customer_items(records: list[Record]) -> set[str]:
    expected = expected_items(records)
    entries = [e for e in expected if isinstance(e, dict)] if isinstance(expected, list) else []
    return {str(e.get("item", "")) for e in entries if e.get("customer_data")}


def after_merge(records: list[Record]) -> list[str]:
    items = _stub(records).get("after_merge", [])
    return [item for item in items if isinstance(item, str)] if isinstance(items, list) else []


# A story that joined after the approval is planned and signed off on its own, so it never voids the approval.
def added(records: list[Record]) -> bool:
    from deckhand import cuts

    return any(r.kind == ADDED and r.data.get(LATE) is True for r in cuts.since_reshape(records, frozenset({ADDED})))


def blockers(store: Store, feature: Feature, story: dict) -> list[str]:
    live = {s["id"] for s in feature.live}
    return sorted({a for a, b in store.relations(story["id"]) if b == story["id"] and a in live})


def _approved_blockers(store: Store, feature: Feature, story: dict) -> list[str]:
    return [id for id in blockers(store, feature, story) if not added(feature.records.get(id, []))]


def repositories(store: Store, story: dict) -> list[str]:
    labels = sorted(set(story["labels"]) & set(store.repository_labels(story["team"])))
    return labels or sorted(story["labels"])


def feature_version(store: Store, feature: Feature) -> str:
    from deckhand import models

    parts = [planning.section(store, feature, name) or "" for name in planning.SECTIONS]
    for story in sorted(feature.live, key=lambda s: s["id"]):
        records = feature.records.get(story["id"], [])
        if added(records):
            continue
        chart = mapped(records, "state-chart", story["id"])
        items = [approved_items(records), after_merge(records), _approved_blockers(store, feature, story)]
        parts += [story["id"], story_version(story, records), json.dumps(items, sort_keys=True)]
        parts.append(chart.version if chart else "")
        model = models.held(records, story["id"])
        if model is not None:
            parts.append(model.version)
        said = lean(records, story["id"]) if algorithm(records, story["id"]) else None
        if said is not None:
            parts.append(tiers.LEAN_ANSWER if said else tiers.NOT_NEEDED)
    return _hash(*parts)


def story_of(feature: Feature, id: str) -> dict:
    found = next((s for s in feature.live if s["id"] == id), None)
    if found is None:
        raise Refusal(f"{id} is not a story of {feature.project['name']}")
    return found


def version_for(store: Store, feature: Feature, kind: str, subject: str) -> str:
    if kind == "feature-approval":
        return feature_version(store, feature)
    if kind not in STORY_KINDS:
        raise Refusal(f"no version is defined for the decision kind {kind!r}")
    story = story_of(feature, subject)
    return lean_version(feature.records.get(story["id"], []), story["id"])


def current(store: Store, feature: Feature, record: Record) -> bool:
    return record.version == version_for(store, feature, record.kind, record.subject)


ADDED = "discovered"
# Records written before a story could join late lack this mark, and their approvals counted the story.
LATE = "added"
STORIES, CHANGED = "stories", "changed"
PROOF = {True: "Lean", False: "no Lean proof", None: ""}
HASHED = (
    "Contract",
    "Examples",
    "Invariants",
    "scope",
    "state chart",
    "model",
    "decisions",
    "after merge",
    "depends on",
)


def _short(text: str) -> str:
    return content_hash(text)[:12]


# What a story's hand builds to, by name, so a re-approval can say which part moved and leave the rest alone.
def story_parts(store: Store, feature: Feature, story: dict, sections: list[str]) -> dict[str, str]:
    from deckhand import models

    records, id = feature.records.get(story["id"], []), story["id"]
    level, model = tier(records, id), models.held(records, id)
    items = [json.dumps(found, sort_keys=True) for found in (approved_items(records), after_merge(records))]
    hashed = [*sections, story_text_version(story), chart(records, id), model.version if model else "", *items]
    hashed.append(json.dumps(_approved_blockers(store, feature, story)))
    said = lean(records, id) if algorithm(records, id) else None
    named = dict(zip(HASHED, map(_short, hashed), strict=True))
    return {"tier": level.label if level else "", "proof": PROOF[said]} | named


def approved(store: Store, feature: Feature) -> dict:
    sections = [planning.section(store, feature, name) or "" for name in HASHED[:3]]
    parts = {s["id"]: story_parts(store, feature, s, sections) for s in feature.live}
    held = feature.approval.data.get(STORIES) if feature.approval is not None else None
    before = held if isinstance(held, dict) else {}
    changed = {
        id: [name for name in now if before[id].get(name) != now[name]]
        for id, now in parts.items()
        if isinstance(before.get(id), dict)
    }
    moved = {id: names for id, names in changed.items() if names}
    return ({STORIES: parts} if parts else {}) | ({CHANGED: moved} if moved else {})


def approved_stamp(approval: Record | None, story: str) -> str | None:
    held = approval.data.get(STORIES) if approval is not None else None
    parts = held.get(story) if isinstance(held, dict) else None
    return _short(json.dumps(parts, sort_keys=True)) if isinstance(parts, dict) else None
