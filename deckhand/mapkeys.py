from __future__ import annotations

from deckhand import features, ops
from deckhand.records import Record
from deckhand.ref import Ref
from deckhand.step import Refusal


# A held story is named by its REF first, then by its stub's key, which a reshaped feature's map adopts it by.
def story_id(feature: features.Feature, key: str) -> str:
    found = next((s for s in feature.stories if s["identifier"] == key), None)
    found = found or next((s for s in feature.stories if key in _stub_keys(feature, s)), None)
    return found["id"] if found else ops.create_id(feature.project["id"], "story:" + key)


def _stub_keys(feature: features.Feature, story: dict) -> list[str]:
    return [r.subject for r in _held_records(feature, story) if r.kind == "stub"]


def _held_records(feature: features.Feature, story: dict) -> list[Record]:
    return feature.records.get(story["id"], [])


def key_of(feature: features.Feature, story: dict) -> str:
    return next(iter(_stub_keys(feature, story)), "")


def _team_ref(key: str, team: str) -> bool:
    try:
        return Ref.parse(key).team == team.upper()
    except ValueError:
        return False


# A map naming a held story by its REF saves it under the key its stub already has.
def keyed(feature: features.Feature, team: str, entries: list[dict]) -> list[dict]:
    by_id = {s["id"]: s for s in feature.stories}
    seen: dict[str, str] = {}
    for entry in entries:
        key, id = entry["key"], story_id(feature, entry["key"])
        if id not in by_id and _team_ref(key, team):
            raise Refusal(f"{key} is no story of {feature.project['name']}; a new story takes a short key")
        if id in by_id and seen.setdefault(id, key) != key:
            raise Refusal(f"{seen[id]} and {key} name the same story {by_id[id]['identifier']}")
    canon = {s["identifier"]: key_of(feature, s) or s["identifier"] for s in feature.stories}
    return [
        {**e, "key": canon.get(e["key"], e["key"]), "depends_on": [canon.get(d, d) for d in e["depends_on"]]}
        for e in entries
    ]
