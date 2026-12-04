from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from enum import Enum

from deckhand import claims, implplan, ops, planning, review, signoff, versions
from deckhand.records import Record, epoch
from deckhand.step import Refusal
from deckhand.store import Store, shared

APPROVAL = "feature-approval"
PURPOSE = "feature"
FEATURE_LABEL = "deckhand"
DONE = "Done"
FINISHED = (DONE, "Canceled", "Duplicate")
DROPPED = ("Canceled", "Duplicate")
MERGED = "merged"
STATE_CHART_TIERS = (2, 3)


class Phase(Enum):
    PARKED = "parked"
    PLANNING = "planning"
    BUILDING = "building"
    RELEASED = "released"


@dataclass
class Feature:
    project: dict
    stories: list[dict] = field(default_factory=list)
    records: dict[str, list[Record]] = field(default_factory=dict)
    version: str | None = None
    shared: dict[tuple[str, str], Record] = field(default_factory=dict)
    issues: frozenset[str] | None = None
    sections: dict[str, str] = field(default_factory=dict)

    @property
    def approval(self) -> Record | None:
        return self.shared.get((APPROVAL, self.project["id"]))

    @property
    def live(self) -> list[dict]:
        return [s for s in self.stories if s["state"] not in DROPPED]

    @property
    def approved_once(self) -> bool:
        return self.approval is not None

    @property
    def reapproval_due(self) -> bool:
        return self.version is not None and self.approval is not None and self.approval.version != self.version


# Linear's state stays as Linear wrote it; a merge GitHub reports that Linear lags on counts as Done too.
def done(story: dict) -> bool:
    return story["state"] == DONE or MERGED in story


def finished(story: dict) -> bool:
    return story["state"] in FINISHED or MERGED in story


def phase(feature: Feature) -> Phase:
    if not feature.project["start_date"]:
        return Phase.PARKED
    stories = feature.stories
    if stories and all(finished(s) for s in stories):
        return Phase.RELEASED
    return Phase.BUILDING if feature.approved_once else Phase.PLANNING


def replanning(feature: Feature) -> bool:
    current = phase(feature)
    return current is Phase.PLANNING or (current is Phase.BUILDING and feature.reapproval_due)


def undecided(feature: Feature, story: dict) -> list[str]:
    records = feature.records.get(story["id"], [])
    person = [r for r in records if r.author.startswith(review.PERSON)]
    found = []
    for item, draft in versions.drafts(records).items():
        held = versions.held(person, "decision-item", versions.item_subject(item))
        if held is None or not versions.settles(held, item, draft):
            found.append(item)
    return found


def needs_draft(feature: Feature, story: dict) -> bool:
    from deckhand import drafts

    records = feature.records.get(story["id"], [])
    unstarted = not drafts.built(records) and not drafts.drafted(records)
    return feature.reapproval_due and not finished(story) and story["state"] not in drafts.PUSHED and unstarted


def story(store: Store, feature: Feature, ref: str) -> dict:
    found = ops.issue_id_or_none(store, ref)
    held = next((s for s in feature.live if s["id"] == found), None)
    if held is None:
        raise Refusal(f"{ref} is not a story of {feature.project['name']}")
    return held


def owning(store: Store, team: str, ref: str) -> Feature:
    found = ops.issue_id_or_none(store, ref)
    issue = store.issue(found) if found else None
    held = issue is not None and issue["project"] and issue["team"] == team
    project = store.project(issue["project"]) if held else None
    if project is None or not is_feature(project):
        raise Refusal(f"{ref} is not a story of any feature of {team}")
    return load(store, project)


def of_project(store: Store, team: str, project: str) -> Feature:
    held = next((p for p in team_features(store, team) if p["id"] == project), None)
    if held is None:
        raise Refusal(f"{project} is not a feature of {team}")
    return load(store, held)


def _newest(record: Record) -> tuple[int, float, str]:
    return record.seq, (epoch(record.at) if record.at else 0.0), str(record.data.get("by", ""))


def feature_records(held: list[list[Record]]) -> dict[tuple[str, str], Record]:
    found: dict[tuple[str, str], Record] = {}
    for record in (r for records in held for r in records if r.kind in shared.FEATURE_KINDS):
        if record.kind == APPROVAL and not record.author.startswith(review.PERSON):
            continue
        key = (record.kind, record.subject)
        if key not in found or _newest(record) > _newest(found[key]):
            found[key] = record
    return found


# A story reassigned mid-build starts its plan, review and sign-off again; a finished one keeps those its merge used.
def owned(story: dict, records: list[Record], approval: Record | None = None) -> list[Record]:
    if finished(story):
        return records
    held = claims.of_tenure(implplan.owned(signoff.by_owner(records, story["assignee"]), story["assignee"]))
    return implplan.of_approval(held, story["id"], approval)


def refreshed(feature: Feature, records: dict[str, list[Record]]) -> Feature:
    stories = {s["id"]: s for s in feature.stories}
    held = feature_records([list(feature.shared.values()), *(found for id, found in records.items() if id in stories)])
    approval = held.get((APPROVAL, feature.project["id"]))
    records = {id: owned(stories[id], found, approval) if id in stories else found for id, found in records.items()}
    return replace(feature, records=records, shared=held)


def read_stories(store: Store, issues: list[dict]) -> tuple[list[dict], dict[str, list[Record]]]:
    from deckhand import merged

    raw = {s["id"]: store.records(s["id"]) for s in issues}
    stories = [merged.view(s, raw[s["id"]]) for s in issues]
    return stories, {s["id"]: owned(s, raw[s["id"]]) for s in stories}


def viewed(store: Store, project: str) -> list[dict]:
    return read_stories(store, store.project_issues(project))[0]


# Linear finishes a project only once it finishes every story, so a merge it lags on is read from the stories.
def finished_project(store: Store, project: dict) -> bool:
    if project["finished"]:
        return True
    stories = viewed(store, project["id"])
    return bool(stories) and all(finished(s) for s in stories)


def load(store: Store, project: dict) -> Feature:
    stories, records = read_stories(store, store.project_issues(project["id"]))
    archived = [id for id in store.archived_issues(project["id"]) if id not in records]
    held = feature_records([*records.values(), *(store.records(id) for id in archived)])
    records = {s["id"]: owned(s, records[s["id"]], held.get((APPROVAL, project["id"]))) for s in stories}
    feature = Feature(project, stories, records, shared=held, issues=frozenset([*records, *archived]))
    if phase(feature) is not Phase.RELEASED:
        feature.version = versions.feature_version(store, feature)
        feature.sections = planning.digests(store, feature)
    return feature


def key(team: str, name: str) -> str:
    return f"{team}:{name}"


def is_feature(project: dict) -> bool:
    return FEATURE_LABEL in project["labels"]


def team_features(store: Store, team: str) -> list[dict]:
    return [p for p in store.team_projects(team) if is_feature(p)]


# The started features still open, and those named in also, are all a read asks Linear for.
def started_features(store: Store, team: str, also: Iterable[str] = ()) -> list[dict]:
    return [p for p in store.feature_projects(team, tuple(sorted(set(also)))) if is_feature(p)]


def _open(feature: Feature) -> bool:
    return phase(feature) in (Phase.PLANNING, Phase.BUILDING)


def open_features(
    store: Store, team: str, me: str | None = None, limit: int | None = None, also: Iterable[str] = ()
) -> tuple[list[Feature], list[str]]:
    held = [p for p in started_features(store, team, also) if p["start_date"] and not p["finished"]]
    if limit is None or len(held) <= limit:
        return [f for f in (load(store, p) for p in held) if _open(f)], []
    held = sorted(held, key=lambda p: (p["lead"] != me, p["id"]))
    found: list[Feature] = []
    for n, project in enumerate(held):
        if len(found) >= limit:
            return found, [p["name"] for p in held[n:]]
        loaded = load(store, project)
        if _open(loaded):
            found.append(loaded)
    return found, []


def open_feature(store: Store, team: str, me: str | None = None) -> Feature | None:
    from deckhand import crew

    found, _ = open_features(store, team)
    held = crew.pick(found, me)
    if held is None and found:
        raise Refusal("more than one feature is open: " + ", ".join(describe(f.project) for f in found))
    return held


def owner(feature: Feature) -> tuple[str | None, str | None]:
    if feature.project.get("lead"):
        return feature.project["lead"], feature.project.get("lead_name")
    held = feature.approval.data if feature.approval is not None else {}
    for key, named in (("owner", "owner_name"), ("by", "name")):
        if held.get(key):
            return str(held[key]), held.get(named) or None
    return None, None


def owner_name(feature: Feature) -> str | None:
    lead, named = owner(feature)
    return named or ("a teammate" if lead else None)


def home(store: Store, project: str) -> str | None:
    found = store.project(project)
    feature = Feature(found, store.project_issues(project)) if found is not None else None
    return anchor(store, feature)["id"] if feature is not None and feature.live else None


def anchor(store: Store, feature: Feature) -> dict:
    from deckhand import order

    if not feature.live:
        raise Refusal(f"{describe(feature.project)} has no stories to hold the decision")
    placed, _ = order.build_order(feature.live, order.edges(store, feature))
    return placed[0]


def current(store: Store, team: str, me: Callable[[], str | None] = lambda: None) -> Feature | None:
    from deckhand import crew

    found, _ = open_features(store, team)
    if len(found) == 1:
        return found[0]
    if found:
        return (crew.ordered(found, me()) or found)[0]
    return released(store, team)


def released(store: Store, team: str) -> Feature | None:
    from deckhand import merged

    held = [p for p in team_features(store, team) if p["start_date"] and finished_project(store, p)]
    latest = max((_dates(p) for p in held), default=None)
    # Features released on the same dates are told apart by their last merge, so only those are loaded.
    tied = [p for p in held if _dates(p) == latest]
    merges = merged.last_merges(store, tied) if len(tied) > 1 else {}
    winner = max(tied, key=lambda p: (merges.get(p["id"], ""), p["id"]), default=None)
    return load(store, winner) if winner is not None else None


def _dates(project: dict) -> tuple[str, str]:
    return project["target_date"] or "", project["start_date"]


def parked(store: Store, team: str) -> list[dict]:
    held = [p for p in team_features(store, team) if not p["start_date"]]
    return sorted(held, key=lambda p: (p["sort_order"], p["name"], p["id"]))


def describe(project: dict) -> str:
    return f"{project['name']} ({project['id']})"
