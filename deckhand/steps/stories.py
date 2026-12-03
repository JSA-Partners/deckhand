from __future__ import annotations

import json

from deckhand import answers, claims, crew, cuts, features, fleet, git, inputs, ops, planning, spikes, tiers, versions
from deckhand.linear.client import LinearError
from deckhand.records import Record, content_hash
from deckhand.step import Refusal, register, team_key
from deckhand.store import Store
from deckhand.store.open import Stores

USAGE = (
    "stories takes [--team-key KEY] [--project ID] on both verbs, --json on context only, and --file MAP.json on apply"
)
MISSED_BY = ("rule", "example", "invariant", "spike", "external")
_LISTS = ("depends_on", "unknowns", "new_here")
_REQUIRED = ("key", "title", "outcome", "repository", "tier")
_OPTIONAL = ("state_chart", "algorithm", "after_merge", "missed_by", "cuts", "decisions")
_TIERS = ", ".join(f"{t.fact} ({t.label})" for t in tiers.TIERS)
SHAPE = {
    "key": "a short name for the story, unique in the map",
    "title": "the story title",
    "outcome": "what is true once the story is done",
    "repository": "a repository label of the team",
    "depends_on": "keys of the stories this one waits for",
    "unknowns": "what is not known yet, a list of strings",
    "new_here": "what is new to this codebase, a list of strings",
    "tier": f"the highest that applies, one of {_TIERS}",
    "state_chart": "the story's states and the moves between them, required at tiers 2 and 3, empty otherwise",
    "algorithm": (
        "optional, true when the story holds a costly pure algorithm a proof would pay for; "
        "the person is asked whether to prove it in Lean"
    ),
    "after_merge": (
        "optional, chores to do in the development environment once the story merges, a list of strings; "
        "a release or deploy to production is its own story"
    ),
    "decisions": (
        'optional, the decision items, a list of objects {"item": text, "draft": your answer}, '
        'or {"item": text, "customer_data": true} with no draft for anything about customer data'
    ),
    "missed_by": f"after approval, the planning step that missed this story, one of {', '.join(MISSED_BY)}",
    "cuts": "after approval, the key or REF of a story this one replaces; that story leaves the feature",
}


def _parse(args: list[str]) -> dict:
    found: dict = {"json": False}
    rest = iter(args)
    for arg in rest:
        if arg == "--json":
            found["json"] = True
        elif arg in ("--team-key", "--project", "--file"):
            found[arg[2:].replace("-", "_")] = next(rest, "")
        else:
            raise Refusal(f"unknown argument {arg}; {USAGE}")
    return found


def _read_map(path: str) -> list[dict]:
    try:
        entries = json.loads(inputs.read(path, "--file", USAGE))
    except ValueError:
        raise Refusal(f"{path}: not valid JSON") from None
    if not isinstance(entries, list):
        raise Refusal("the story map must be a list of objects")
    for index, entry in enumerate(entries):
        _check_entry(index, entry)
    return entries


def _check_entry(index: int, entry: object) -> None:
    if not isinstance(entry, dict):
        raise Refusal(f"entry {index} is not an object")
    for name in entry:
        if name not in (*_REQUIRED, *_LISTS, *_OPTIONAL):
            raise Refusal(f"entry {index} has an unknown field {name}")
    for name in _REQUIRED:
        value = entry.get(name)
        if not isinstance(value, str) or not value.strip():
            raise Refusal(f"entry {index} field {name} must be a non-empty string")
    for name in _LISTS:
        value = entry.get(name)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise Refusal(f"entry {index} field {name} must be a list of strings")
    value = entry.get("after_merge", [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Refusal(f"entry {index} field after_merge must be a list of strings")
    _check_decisions(index, entry.get("decisions", []))
    if any(not item.strip() for item in entry.get("after_merge", [])):
        raise Refusal(f"entry {index} field after_merge holds an empty item")
    _check_tier(index, entry)
    if not isinstance(entry.get("algorithm", False), bool):
        raise Refusal(f"entry {index} field algorithm must be true or false")
    for name in ("missed_by", "cuts"):
        if name in entry and not isinstance(entry[name], str):
            raise Refusal(f"entry {index} field {name} must be a string")


def _check_decisions(index: int, value: object) -> None:
    shape = (
        'each decision is an object {"item": text, "draft": text}, or {"item": text, "customer_data": true}'
        " with no draft for anything about customer data"
    )
    if not isinstance(value, list):
        raise Refusal(f"entry {index} field decisions must be a list; {shape}")
    for number, decision in enumerate(value):
        where = f"entry {index} decision {number}"
        if not isinstance(decision, dict) or set(decision) not in ({"item", "draft"}, {"item", "customer_data"}):
            raise Refusal(f"{where} is not an object with item and draft, or item and customer_data; {shape}")
        if "customer_data" in decision and decision["customer_data"] is not True:
            raise Refusal(f"{where} has a customer_data that is not true; {shape}")
        texts = [text for key, text in decision.items() if key != "customer_data"]
        if not all(isinstance(text, str) and text.strip() for text in texts):
            raise Refusal(f"{where} needs a non-empty item and draft; {shape}")
        if decision["item"] in (earlier["item"] for earlier in value[:number]):
            raise Refusal(f"{where} repeats the item {decision['item']}")


def _check_tier(index: int, entry: dict) -> None:
    tier = tiers.named(entry.get("tier"))
    if tier is None:
        raise Refusal(f"entry {index} field tier must be one of {', '.join(tiers.FACTS)}")
    chart = entry.get("state_chart", "")
    if not isinstance(chart, str):
        raise Refusal(f"entry {index} field state_chart must be a string")
    if tier.level in features.STATE_CHART_TIERS and not chart.strip():
        raise Refusal(f"entry {index} at tier {tier.level} needs a state_chart")
    if tier.level not in features.STATE_CHART_TIERS and chart.strip():
        raise Refusal(f"entry {index} has a state_chart at tier {tier.level}; only tiers 2 and 3 take one")


def map_records(id: str, entry: dict) -> list[Record]:
    tier = tiers.BY_FACT[entry["tier"]]
    chart = entry.get("state_chart", "")
    algorithm = entry.get("algorithm") is True
    data = {"level": tier.level, "fact": tier.fact} | ({"algorithm": True} if algorithm else {})
    version = content_hash(tier.fact + "\0algorithm" if algorithm else tier.fact)
    return [
        Record("tier", id, version, versions.MAP_AUTHOR, data),
        Record("state-chart", id, versions.chart_version(chart), versions.MAP_AUTHOR, {"chart": chart}),
    ]


def _check_graph(entries: list[dict]) -> None:
    keys = [e["key"] for e in entries]
    for key in sorted({k for k in keys if keys.count(k) > 1}):
        raise Refusal(f"the key {key} is used more than once")
    after = {e["key"]: e["depends_on"] for e in entries}
    for key, deps in after.items():
        for dep in deps:
            if dep not in after:
                raise Refusal(f"{key} depends on {dep}, which is nowhere in the map")
    done: set[str] = set()

    def visit(key: str, path: tuple[str, ...]) -> None:
        if key in path:
            raise Refusal("the dependencies form a cycle: " + " -> ".join((*path[path.index(key) :], key)))
        if key in done:
            return
        for dep in after[key]:
            visit(dep, (*path, key))
        done.add(key)

    for key in after:
        visit(key, ())


def _description(entry: dict) -> str:
    parts = [f"Outcome: {entry['outcome'].strip()}"]
    for heading, name in (("Unknowns", "unknowns"), ("New here", "new_here")):
        if entry[name]:
            parts.append("\n".join([f"{heading}:", *[f"- {item}" for item in entry[name]]]))
    return "\n\n".join(parts)


# A reshaped feature's map adopts a story moved in from the old feature by the key its stub carries.
def _story_id(feature: features.Feature, key: str) -> str:
    for story in feature.stories:
        if any(r.kind == "stub" and r.subject == key for r in feature.records.get(story["id"], [])):
            return story["id"]
    return ops.create_id(feature.project["id"], "story:" + key)


# A cut names a story by its key in the map or by its issue REF.
def _cut_id(feature: features.Feature, cut: str) -> str:
    found = next((s["id"] for s in feature.stories if s["identifier"] == cut), None)
    return found or _story_id(feature, cut)


# A rerun still finds its feature by the discovered record once the cut story has left it.
def _names_cut(feature: features.Feature, cut: str) -> bool:
    if any(s["identifier"] == cut for s in feature.stories):
        return True
    held = [r for found in feature.records.values() for r in found]
    return any(r.kind == "stub" and r.subject == cut for r in held) or any(
        r.kind == "discovered" and r.data.get("cuts") == cut for r in held
    )


# A story that already names its cut in its discovered record is a rerun, which may finish the cut.
def _recut(feature: features.Feature, id: str, cut: str) -> bool:
    held = feature.records.get(id, [])
    return any(r.kind == "discovered" and r.data.get("cuts") == cut for r in held)


def _check_cut(feature: features.Feature, held: dict[str, dict], key: str, cut: str, new: bool) -> None:
    if feature.approval is None:
        raise Refusal(f"{key} cuts {cut}, but a story is cut only after approval")
    if not new:
        if _recut(feature, _story_id(feature, key), cut):
            return
        raise Refusal(f"{key} cuts {cut}, but only a story new after approval cuts one")
    gone = held.get(_cut_id(feature, cut))
    if gone is None:
        raise Refusal(f"{key} cuts {cut}, which is not a story of this feature")
    if features.finished(gone):
        raise Refusal(f"{key} cuts {cut}, which is already {gone['state']}")


def _check_discovery(feature: features.Feature, entries: list[dict]) -> None:
    held = {s["id"]: s for s in feature.stories}
    keys = {e["key"] for e in entries}
    approved = feature.approval is not None
    for entry in entries:
        key = entry["key"]
        new = _story_id(feature, key) not in held
        missed = entry.get("missed_by")
        if missed is not None and missed not in MISSED_BY:
            raise Refusal(f"{key}: missed_by must be one of {', '.join(MISSED_BY)}")
        cut = entry.get("cuts")
        if cut is not None:
            if cut in keys:
                raise Refusal(f"{key} cuts {cut}, which is still in the map")
            _check_cut(feature, held, key, cut, new)
        if approved and new:
            if missed is None:
                raise Refusal(f"{key} is new after approval; it needs missed_by, one of {', '.join(MISSED_BY)}")
            if cut is None:
                raise Refusal(f"{key} is new after approval; it needs cuts, the key of a story it replaces")


def _discovery(entry: dict) -> dict:
    return {"missed_by": entry["missed_by"]} | ({"cuts": entry["cuts"]} if "cuts" in entry else {})


def _cut(store: Store, team: str, feature: features.Feature, entries: list[dict], by: str) -> None:
    live = {s["id"]: s for s in cuts.open_stories(feature)}
    for entry in (e for e in entries if "cuts" in e):
        story = live.get(_cut_id(feature, entry["cuts"]))
        if story is None:
            continue
        why = {"for": entry["key"], "missed_by": entry.get("missed_by", "")}
        cuts.note(store, team, feature, story, "discovered", by, _story_id(feature, entry["key"]), **why)
        cuts.drop(store, story)


def _feature(store: Store, team: str, me: str, project: str, cut: list[str]) -> features.Feature:
    if not cut:
        return crew.planned(store, team, me, project)
    outside = f"{cut[0]} is no story of an open feature you plan"
    return crew.planned(store, team, me, project, lambda f: any(_names_cut(f, c) for c in cut), outside)


APPROVED = (
    "approved: a map now holds only the new stories, each with missed_by and cuts; a story left out of it is kept"
)


def _held(feature: features.Feature) -> list[dict]:
    found = []
    for story in feature.live:
        stub = next((r for r in feature.records.get(story["id"], []) if r.kind == "stub"), None)
        found.append({"key": stub.subject if stub else "", "ref": story["identifier"]})
    return found


@register("stories")
class Stories:
    def __init__(self, store: Store | None = None, runner: git.Runner = git.run) -> None:
        self._stores = Stores(app=store, person=store)
        self._runner = runner

    def _store_for_run(self) -> Store:
        return self._stores("app")

    def _refuse_running_spike(self, store: Store, feature: features.Feature) -> None:
        project = feature.project["id"]
        asked = spikes.keys(answers.state_dir(), project)
        if asked:
            asked -= {spikes.key_of(project, document) for document in spikes.answered(store, feature)}
        if not asked:
            return
        read = fleet.read(self._runner)
        if read.note:
            raise Refusal(read.note)
        for key, session in sorted(fleet.spikes(read.sessions).items()):
            if key in asked and fleet.live(session):
                raise Refusal(f"spike {key} is still running")

    def context(self, args: list[str]) -> None:
        parsed = _parse(args)
        store = self._store_for_run()
        me = claims.here(self._stores.person)
        feature = crew.planned(store, team_key(parsed), me, parsed.get("project", ""))
        facts = {
            "feature": feature.project["name"],
            "stories": len(feature.stories),
            "held": _held(feature),
            "after_approval": APPROVED if feature.approval is not None else "",
            "next": planning.STORY_MAP,
            "map": SHAPE,
            "repositories": [],
        }
        try:
            facts["repositories"] = store.repository_labels(team_key(parsed))
            known = ", ".join(facts["repositories"]) or "none; run /deckhand:setup"
        except (Refusal, LinearError) as error:
            known = f"unknown, {error}"
        if parsed["json"]:
            print(json.dumps(facts, indent=2))
            return
        print(f"feature: {facts['feature']}, {facts['stories']} stories")
        print(f"repositories: {known}")
        for held in facts["held"]:
            print(f"held: {held['ref']} {held['key']}".rstrip())
        if facts["after_approval"]:
            print(facts["after_approval"])
        print("map: a JSON list of objects with these fields")
        for name, meaning in SHAPE.items():
            print(f"  {name}: {meaning}")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        entries = _read_map(parsed.get("file", ""))
        _check_graph(entries)
        store = self._store_for_run()
        team = team_key(parsed)
        me = claims.here(self._stores.person)
        feature = _feature(store, team, me, parsed.get("project", ""), [e["cuts"] for e in entries if "cuts" in e])
        self._refuse_running_spike(store, feature)
        known = store.repository_labels(team)
        for entry in entries:
            if entry["repository"] not in known:
                raise Refusal(
                    f"{entry['key']}: {entry['repository']} is not a repository label of team {team};"
                    f" its labels: {', '.join(known) or 'none'}"
                )
        _check_discovery(feature, entries)
        project = feature.project["id"]
        ids = {e["key"]: _story_id(feature, e["key"]) for e in entries}
        existing = {s["id"] for s in feature.stories}
        for entry in entries:
            id = ids[entry["key"]]
            if id not in existing:
                ops.ensure_issue(
                    store,
                    project,
                    "story:" + entry["key"],
                    team=team,
                    title=entry["title"],
                    description=_description(entry),
                    project=project,
                    labels=[entry["repository"]],
                )
        for entry in entries:
            id = ids[entry["key"]]
            ops.ensure_issue_text(store, id, entry["title"], _description(entry))
            ops.ensure_labels(store, id, [entry["repository"]], known)
            for dep in entry["depends_on"]:
                ops.ensure_relation(store, ids[dep], id)
            stub = {
                "unknowns": entry["unknowns"],
                "new_here": entry["new_here"],
                "decisions": entry.get("decisions", []),
                "after_merge": entry.get("after_merge", []),
                "description": _description(entry),
            }
            ops.ensure_record(store, id, Record("stub", entry["key"], "1", versions.MAP_AUTHOR, stub))
            for record in map_records(id, entry):
                ops.ensure_record(store, id, record)
            if "missed_by" in entry:
                record = Record("discovered", entry["key"], "1", versions.MAP_AUTHOR, _discovery(entry))
                ops.ensure_record(store, id, record)
        _cut(store, team, feature, entries, me)
        print(f"done: {len(entries)} stories in the map for {feature.project['name']}")
        held = {issue["id"]: issue["identifier"] for issue in store.issues(list(ids.values()))}
        for entry in entries:
            print(f"story: {held.get(ids[entry['key']], ids[entry['key']])} {entry['key']}")
