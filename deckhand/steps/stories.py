from __future__ import annotations

import json

from deckhand import (
    answers,
    approval,
    claims,
    contracts,
    conversation,
    crew,
    cuts,
    drafts,
    features,
    fleet,
    git,
    inputs,
    mapentry,
    mapkeys,
    ops,
    order,
    planning,
    spikes,
    tiers,
    versions,
)
from deckhand.linear.client import LinearError
from deckhand.records import Record, content_hash
from deckhand.step import Refusal, register, team_key
from deckhand.store import Store
from deckhand.store.open import Stores

USAGE = (
    "stories takes [--team-key KEY] [--project ID] on both verbs, --json on context only, and --file MAP.json on apply"
)
_TIERS = ", ".join(f"{t.fact} ({t.label})" for t in tiers.TIERS)
SHAPE = {
    "key": "a short name for a new story, unique in the map; a held story keeps its key or is named by its REF",
    "title": "the story title",
    "outcome": "what is true once the story is done",
    "repository": "a repository label of the team",
    "depends_on": "keys or REFs of the stories this one waits for",
    "unknowns": "what is not known yet, a list of strings",
    "new_here": "what is new to this codebase, a list of strings",
    "tier": f"the highest that applies, one of {_TIERS}",
    "state_chart": "the story's states and the moves between them, required at tiers 2 and 3, empty otherwise",
    "algorithm": (
        "optional, true when the story holds a costly pure algorithm worth proving in Lean; "
        "the approval then covers the proof"
    ),
    "after_merge": (
        "optional, chores to do in the development environment once the story merges, a list of strings; "
        "a release or deploy to production is its own story"
    ),
    "decisions": "optional, only choices that change what is built and the code cannot answer, each with these fields",
    "missed_by": f"after approval, the planning step that missed this story, one of {', '.join(mapentry.MISSED_BY)}",
    "blocks": "optional, keys or REFs of the stories that wait for this one, started or not",
    "cuts": "optional, after approval, the key or REF of a story this one replaces; that story leaves the feature",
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
    if not entries:
        raise Refusal("the story map holds no story")
    for index, entry in enumerate(entries):
        mapentry.check(index, entry)
    return entries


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


def _description(entry: dict) -> str:
    parts = [f"Outcome: {entry['outcome'].strip()}"]
    for heading, name in (("Unknowns", "unknowns"), ("New here", "new_here")):
        if entry[name]:
            parts.append("\n".join([f"{heading}:", *[f"- {item}" for item in entry[name]]]))
    return "\n\n".join(parts)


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
        raise Refusal(
            f"{key} cuts {cut}, but a story is cut only after approval; before it, the person cancels it in Linear"
        )
    if not new:
        if _recut(feature, mapkeys.story_id(feature, key), cut):
            return
        raise Refusal(f"{key} cuts {cut}, but only a story new after approval cuts one")
    gone = held.get(mapkeys.story_id(feature, cut))
    if gone is None:
        raise Refusal(f"{key} cuts {cut}, which is not a story of this feature")
    if features.finished(gone):
        raise Refusal(f"{key} cuts {cut}, which is already {gone['state']}")


def _check_discovery(feature: features.Feature, entries: list[dict]) -> None:
    held = {s["id"]: s for s in feature.stories}
    mapped = {mapkeys.story_id(feature, e["key"]) for e in entries}
    approved = feature.approval is not None
    for entry in entries:
        key = entry["key"]
        new = mapkeys.story_id(feature, key) not in held
        missed = entry.get("missed_by")
        if missed is not None and missed not in mapentry.MISSED_BY:
            raise Refusal(f"{key}: missed_by must be one of {', '.join(mapentry.MISSED_BY)}")
        cut = entry.get("cuts")
        if cut is not None:
            if mapkeys.story_id(feature, cut) in mapped:
                raise Refusal(f"{key} cuts {cut}, which is still in the map")
            _check_cut(feature, held, key, cut, new)
        if approved and new:
            if missed is None:
                raise Refusal(
                    f"{key} is new after approval; it needs missed_by, one of {', '.join(mapentry.MISSED_BY)}"
                )


# The mark is written before the stub, so a rerun of a save that failed between them still marks the story.
def _joins_late(feature: features.Feature, id: str) -> bool:
    records = feature.records.get(id, [])
    return feature.approval is not None and (versions.added(records) or all(r.kind != "stub" for r in records))


def _discovery(entry: dict) -> dict:
    return {"missed_by": entry["missed_by"], versions.LATE: True} | ({"cuts": entry["cuts"]} if "cuts" in entry else {})


def _cut(store: Store, team: str, feature: features.Feature, entries: list[dict], by: str) -> list[dict]:
    live = {s["id"]: s for s in cuts.open_stories(feature)}
    found = []
    for entry in (e for e in entries if "cuts" in e):
        story = live.get(mapkeys.story_id(feature, entry["cuts"]))
        if story is None:
            continue
        why = {"for": entry["key"], "missed_by": entry.get("missed_by", "")}
        cuts.note(store, team, feature, story, "discovered", by, mapkeys.story_id(feature, entry["key"]), **why)
        cuts.drop(store, story)
        found.append(story)
    return found


# Before approval the map is the whole feature; a story leaves it only when the person cancels it in Linear.
def _check_whole(feature: features.Feature, mapped: set[str]) -> None:
    if feature.approval is not None:
        return
    left = [
        f"{s['identifier']} {mapkeys.key_of(feature, s)}".rstrip()
        for s in cuts.open_stories(feature)
        if s["id"] not in mapped
    ]
    if left:
        raise Refusal(
            f"the map leaves out {', '.join(left)}; include each held story, or have the person cancel it in Linear"
        )


DROP_FIRST = "drop the draft first so the map's text applies, or change only its title"
CUT_INSTEAD = "after approval a new story that cuts it carries the change, or change only its title"


def _check_drafted(feature: features.Feature, entries: list[dict], ids: dict[str, str]) -> None:
    refs = {s["id"]: s["identifier"] for s in feature.stories}
    for entry in entries:
        records = feature.records.get(ids[entry["key"]], [])
        stub = next((r for r in records if r.kind == "stub"), None)
        held = stub.data.get("description") if stub else None
        if drafts.owns_text(records) and isinstance(held, str) and held != _description(entry):
            then = DROP_FIRST if features.replanning(feature) else CUT_INSTEAD
            raise Refusal(f"{refs[ids[entry['key']]]} took its draft, which is its description; {then}")


def _feature(store: Store, team: str, me: str, project: str, cut: list[str]) -> features.Feature:
    if not cut:
        return crew.planned(store, team, me, project)
    outside = f"{cut[0]} is no story of an open feature you plan"
    return crew.planned(store, team, me, project, lambda f: any(_names_cut(f, c) for c in cut), outside)


APPROVED = (
    "approved: to add stories, save a map of only those, each with missed_by, with deckhand stories apply --file"
    " MAP.json; no new approval is asked, a story left out is kept, and blocks names the stories that wait for one"
)
REAPPROVE = "re-approval is due: stories not yet started wait until the person approves {feature} again"
BEFORE = (
    "before approval: the map is the whole feature; name each held story by its key or REF,"
    " and the person cancels in Linear a story to drop"
)


def _held(feature: features.Feature) -> list[dict]:
    return [{"key": mapkeys.key_of(feature, story), "ref": story["identifier"]} for story in feature.live]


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
            "before_approval": BEFORE if feature.approval is None else "",
            "next": planning.STORY_MAP,
            "map": SHAPE,
            "decision": mapentry.DECISION,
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
        for rule in (facts["before_approval"], facts["after_approval"]):
            if rule:
                print(rule)
        print("map: a JSON list of objects with these fields")
        for name, meaning in SHAPE.items():
            print(f"  {name}: {meaning}")
            for field, said in mapentry.DECISION.items() if name == "decisions" else ():
                print(f"    {field}: {said}")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        entries = _read_map(parsed.get("file", ""))
        store = self._store_for_run()
        team = team_key(parsed)
        me = claims.here(self._stores.person)
        feature = _feature(store, team, me, parsed.get("project", ""), [e["cuts"] for e in entries if "cuts" in e])
        self._refuse_running_spike(store, feature)
        entries = mapkeys.keyed(feature, team, entries)
        mapkeys.check_graph(feature, entries, order.edges(store, feature))
        known = store.repository_labels(team)
        for entry in entries:
            if entry["repository"] not in known:
                raise Refusal(
                    f"{entry['key']}: {entry['repository']} is not a repository label of team {team};"
                    f" its labels: {', '.join(known) or 'none'}"
                )
        _check_discovery(feature, entries)
        signed = mapkeys.check_blocks(feature, entries)
        project = feature.project["id"]
        ids = {e["key"]: mapkeys.story_id(feature, e["key"]) for e in entries}
        existing = {s["id"] for s in feature.stories}
        _check_whole(feature, set(ids.values()))
        _check_drafted(feature, entries, ids)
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
            if drafts.owns_text(feature.records.get(id, [])):
                ops.ensure_issue_title(store, id, entry["title"])
            else:
                ops.ensure_issue_text(store, id, entry["title"], _description(entry))
            ops.ensure_labels(store, id, [entry["repository"]], known)
            for dep in entry["depends_on"]:
                ops.ensure_relation(store, mapkeys.story_id(feature, dep), id)
            for waits in entry.get("blocks", []):
                ops.ensure_relation(store, id, mapkeys.story_id(feature, waits))
            if "missed_by" in entry and _joins_late(feature, id):
                record = Record(versions.ADDED, entry["key"], "1", versions.MAP_AUTHOR, _discovery(entry))
                ops.ensure_record(store, id, record)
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
        cut = _cut(store, team, feature, entries, me)
        _summary(store, feature, entries, ids, cut)
        for line in signed:
            print(line)
        # Read again only for an approved feature, since only the saved map says what its version is now.
        if feature.approval is None or feature.reapproval_due:
            return
        saved = features.of_project(store, team, project)
        conversation.added([s for s in saved.live if s["id"] in ids.values() and approval.added_gaps(saved, s)])
        if saved.reapproval_due:
            conversation.begin(saved)
            print(REAPPROVE.format(feature=feature.project["name"]))


def _summary(
    store: Store, feature: features.Feature, entries: list[dict], ids: dict[str, str], cut: list[dict]
) -> None:
    existing = {s["id"] for s in feature.stories}
    mapped = set(ids.values())
    out = {s["id"] for s in cut}
    kept = [s for s in feature.live if s["id"] not in mapped | out]
    holds = ({s["id"] for s in feature.live} - out) | (mapped - existing)
    print(f"done: {feature.project['name']} holds {len(holds)} stories")
    refs = {issue["id"]: issue["identifier"] for issue in store.issues(list(mapped))}
    for entry in entries:
        id = ids[entry["key"]]
        print(f"{'updated' if id in existing else 'created'}: {refs.get(id, id)} {entry['key']}")
    policy_of = contracts.local_policies()
    for entry in (e for e in entries if e.get("algorithm")):
        id = ids[entry["key"]]
        print(approval.lean_line(refs.get(id, id), [entry["repository"]], policy_of))
    for label, stories in (("cut", cut), ("kept", kept)):
        for story in stories:
            print(f"{label}: {story['identifier']} {mapkeys.key_of(feature, story)}".rstrip())
