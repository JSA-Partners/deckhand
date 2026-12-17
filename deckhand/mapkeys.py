from __future__ import annotations

from deckhand import features, ops, signoff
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
        {**e, "key": canon.get(e["key"], e["key"])}
        | {name: [canon.get(k, k) for k in e[name]] for name in ("depends_on", "blocks") if name in e}
        for e in entries
    ]


def check_graph(feature: features.Feature, entries: list[dict], edges: list[tuple[str, str]]) -> None:
    keys = [e["key"] for e in entries]
    for key in sorted({k for k in keys if keys.count(k) > 1}):
        raise Refusal(f"the key {key} is used more than once")
    cut = {story_id(feature, e["cuts"]) for e in entries if "cuts" in e}
    names = {s["id"]: key_of(feature, s) or s["identifier"] for s in feature.live if s["id"] not in cut}
    names |= {story_id(feature, key): key for key in keys}
    after: dict[str, list[str]] = {id: [] for id in names}

    def known(key: str, verb: str, other: str) -> str:
        id = story_id(feature, other)
        if id not in names:
            raise Refusal(f"{key} {verb} {other}, which is nowhere in the map or the feature")
        return id

    for entry in entries:
        key, id = entry["key"], story_id(feature, entry["key"])
        after[id] += [known(key, "depends on", dep) for dep in entry["depends_on"]]
        for waits in entry.get("blocks", []):
            after[known(key, "blocks", waits)].append(id)
    for blocker, blocked in edges:
        if blocker in names and blocked in names:
            after[blocked].append(blocker)
    done: set[str] = set()

    def visit(id: str, path: tuple[str, ...]) -> None:
        if id in path:
            cycle = [names[i] for i in (*path[path.index(id) :], id)]
            raise Refusal("the dependencies form a cycle: " + " -> ".join(cycle))
        if id in done:
            return
        for dep in after[id]:
            visit(dep, (*path, id))
        done.add(id)

    for id in after:
        visit(id, ())


# A signed story merges whatever it waits for, so the captain is warned rather than refused.
def check_blocks(feature: features.Feature, entries: list[dict]) -> list[str]:
    held, found = {s["id"]: s for s in feature.live}, []
    for entry in entries:
        for waits in entry.get("blocks", []):
            story = held.get(story_id(feature, waits))
            if story is None:
                continue
            if features.finished(story):
                raise Refusal(f"{entry['key']} blocks {story['identifier']}, which is already {story['state']}")
            sign = signoff.signed(feature.records.get(story["id"], []), story["id"])
            if sign is not None and sign.data.get("answer") == signoff.SIGN:
                found.append(f"warning: {story['identifier']} is signed off, so it may merge before {entry['key']}")
    return found
