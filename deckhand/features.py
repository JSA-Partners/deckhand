from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from enum import Enum

from deckhand import implplan, ops, planning, review_gaps, signoff, versions
from deckhand.records import Record, content_hash, epoch
from deckhand.step import Refusal
from deckhand.store import Store, shared

APPROVAL = "feature-approval"
PURPOSE = "feature"
FEATURE_LABEL = "deckhand"
FINISHED = ("Done", "Canceled", "Duplicate")
DROPPED = ("Canceled", "Duplicate")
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


def phase(feature: Feature) -> Phase:
    if not feature.project["start_date"]:
        return Phase.PARKED
    stories = feature.stories
    if stories and all(s["state"] in FINISHED for s in stories):
        return Phase.RELEASED
    return Phase.BUILDING if feature.approved_once else Phase.PLANNING


def replanning(feature: Feature) -> bool:
    current = phase(feature)
    return current is Phase.PLANNING or (current is Phase.BUILDING and feature.reapproval_due)


def undecided(feature: Feature, story: dict) -> list[str]:
    records = feature.records.get(story["id"], [])
    found = []
    for item, draft in versions.drafts(records).items():
        held = versions.held(records, "decision-item", versions.item_subject(item))
        if held is None or not versions.settles(held, item, draft):
            found.append(item)
    return found


def needs_draft(feature: Feature, story: dict) -> bool:
    from deckhand import asks, queue

    records = feature.records.get(story["id"], [])
    built = any(r.kind == asks.HAND_START and r.data.get("kind") == queue.STORY_HAND for r in records)
    drafted = any(r.kind in (queue.DRAFT, *queue.TAKEN_KINDS) for r in records)
    return feature.reapproval_due and story["state"] not in FINISHED and not built and not drafted


def untaken_draft(records: list[Record]) -> Record | None:
    from deckhand import queue

    if any(r.kind in queue.TAKEN_KINDS for r in records):
        return None
    return next((r for r in records if r.kind == queue.DRAFT), None)


def _draft_gaps(records: list[Record], ref: str, due: bool = False) -> list[str]:
    from deckhand import queue, stalls

    if untaken_draft(records) is not None:
        return [f"{ref}: its draft is not taken"]
    if any(r.kind in queue.TAKEN_KINDS for r in records):
        return []
    if stalls.stall_answer(records, queue.DRAFT_HAND) == stalls.LEAVE:
        return []
    if queue.last_start(records, queue.DRAFT_HAND):
        return [f"{ref}: its draft is being written"]
    return [f"{ref}: it has no draft yet"] if due else []


def _map_gaps(feature: Feature, story: dict) -> list[str]:
    records, ref = feature.records.get(story["id"], []), story["identifier"]
    level = versions.tier(records, story["id"])
    if level is None:
        found = [f"{ref}: the story map gives no tier; save the map again"]
    elif level.level in STATE_CHART_TIERS and not versions.chart(records, story["id"]).strip():
        found = [f"{ref}: tier {level.level} needs a state chart in the story map"]
    else:
        found = []
    return found + _draft_gaps(records, ref, needs_draft(feature, story))


def approval_gaps(store: Store, feature: Feature, captain: bool = False) -> list[str]:
    review = [gap.hand if captain else gap.person for gap in review_gap_list(store, feature)]
    return [*plain_gaps(store, feature), *review]


def plain_gaps(store: Store, feature: Feature) -> list[str]:
    gaps = [
        f"the {name} section is not saved"
        for name in planning.SECTIONS
        if planning.section(store, feature, name) is None
    ]
    live = feature.live
    if not live:
        return [*gaps, "the feature has no stories"]
    for story in live:
        gaps += _map_gaps(feature, story) + _undecided_lines(feature, story)
    return gaps + _open_items(feature)


def decision_gaps(feature: Feature) -> list[str]:
    if not feature.live:
        return []
    return [line for story in feature.live for line in _undecided_lines(feature, story)] + _open_items(feature)


def _undecided_lines(feature: Feature, story: dict) -> list[str]:
    return [f"{story['identifier']}: decision item {item} is not decided" for item in undecided(feature, story)]


def _open_items(feature: Feature) -> list[str]:
    live = feature.live
    items: dict[str, str] = {}
    settled: set[str] = set()
    for story in sorted(feature.stories, key=lambda s: s["id"]):
        records = feature.records.get(story["id"], [])
        drafts = {versions.item_subject(i): (i, d) for i, d in versions.drafts(records).items()}
        for record in records:
            if record.kind != "decision-item":
                continue
            items.setdefault(record.subject, str(record.data.get("item", record.subject)))
            drafted = drafts.get(record.subject)
            if story in live and (drafted is None or versions.settles(record, *drafted)):
                settled.add(record.subject)
    return [f"decision item {items[subject]} is open" for subject in sorted(items) if subject not in settled]


def review_gap_list(store: Store, feature: Feature) -> list[review_gaps.Gap]:
    if not feature.live:
        return []
    text = review_text(store, feature)
    at = content_hash(text) if text is not None else ""
    return review_gaps.outcome_gaps(review_outcome(feature), at, feature.project["id"])


# The planner's machine shares what its feature review rounds hold, so every machine reads that first.
def review_outcome(feature: Feature) -> review_gaps.Outcome:
    project = feature.project["id"]
    held = feature.shared.get((review_gaps.KIND, project))
    found = review_gaps.Outcome.read(held.data) if held is not None else None
    records = [r for s in feature.live for r in feature.records.get(s["id"], [])]
    return found if found is not None else review_gaps.outcome(project, records)


def share_review(store: Store, feature: Feature, records: list[Record]) -> None:
    ops.ensure_record(store, anchor(store, feature)["id"], review_gaps.shared(feature.project["id"], records))


def review_text(store: Store, feature: Feature) -> str | None:
    contract = planning.section(store, feature, "Contract")
    if contract is None:
        return None
    parts = ["# Contract", contract]
    for story in sorted(feature.live, key=lambda s: s["id"]):
        parts += [f"# {story['identifier']} {story['title']}", story["description"] or ""]
    return "\n\n".join(parts) + "\n"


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


def crosses_repositories(store: Store, feature: Feature, story: dict) -> bool:
    group = set(store.repository_labels(story["team"]))
    edges = {end for pair in store.relations(story["id"]) for end in pair} - {story["id"]}
    mine = group & set(story["labels"])
    return any(group & set(other["labels"]) != mine for other in feature.live if other["id"] in edges)


def _newest(record: Record) -> tuple[int, float, str]:
    return record.seq, (epoch(record.at) if record.at else 0.0), str(record.data.get("by", ""))


def feature_records(held: list[list[Record]]) -> dict[tuple[str, str], Record]:
    found: dict[tuple[str, str], Record] = {}
    for record in (r for records in held for r in records if r.kind in shared.FEATURE_KINDS):
        key = (record.kind, record.subject)
        if key not in found or _newest(record) > _newest(found[key]):
            found[key] = record
    return found


# A story reassigned mid-build starts its plan and sign-off again; a finished one keeps those its merge used.
def owned(story: dict, records: list[Record]) -> list[Record]:
    if story["state"] in FINISHED:
        return records
    return implplan.owned(signoff.by_owner(records, story["assignee"]), story["assignee"])


def refreshed(feature: Feature, records: dict[str, list[Record]]) -> Feature:
    stories = {s["id"]: s for s in feature.stories}
    records = {id: owned(stories[id], found) if id in stories else found for id, found in records.items()}
    own = [found for id, found in records.items() if id in stories]
    return replace(feature, records=records, shared=feature_records([list(feature.shared.values()), *own]))


def load(store: Store, project: dict) -> Feature:
    stories = store.project_issues(project["id"])
    records = {s["id"]: owned(s, store.records(s["id"])) for s in stories}
    gone = [store.records(id) for id in store.archived_issues(project["id"]) if id not in records]
    feature = Feature(project, stories, records, shared=feature_records([*records.values(), *gone]))
    if phase(feature) is not Phase.RELEASED:
        feature.version = versions.feature_version(store, feature)
    return feature


def key(team: str, name: str) -> str:
    return f"{team}:{name}"


def is_feature(project: dict) -> bool:
    return FEATURE_LABEL in project["labels"]


def team_features(store: Store, team: str) -> list[dict]:
    return [p for p in store.team_projects(team) if is_feature(p)]


def _started(store: Store, team: str, finished: bool) -> list[Feature]:
    held = [p for p in team_features(store, team) if p["start_date"] and p["finished"] is finished]
    return [load(store, p) for p in held]


def _open(feature: Feature) -> bool:
    return phase(feature) in (Phase.PLANNING, Phase.BUILDING)


def open_features(
    store: Store, team: str, me: str | None = None, limit: int | None = None
) -> tuple[list[Feature], list[str]]:
    held = [p for p in team_features(store, team) if p["start_date"] and not p["finished"]]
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
    if feature.approval is not None and feature.approval.data.get("by"):
        return str(feature.approval.data["by"]), feature.approval.data.get("name")
    return None, None


def anchor(store: Store, feature: Feature) -> dict:
    from deckhand import order

    if not feature.live:
        raise Refusal(f"{describe(feature.project)} has no stories to hold the decision")
    placed, _ = order.build_order(feature.live, order.edges(store, feature))
    return placed[0]


def current(store: Store, team: str, me: str | None = None) -> Feature | None:
    from deckhand import crew

    found, _ = open_features(store, team)
    if found:
        return (crew.ordered(found, me) or found)[0]
    return released(store, team)


def released(store: Store, team: str) -> Feature | None:
    held = [p for p in team_features(store, team) if p["start_date"] and p["finished"]]
    latest = max((_dates(p) for p in held), default=None)
    # Features released on the same dates are told apart by their last merge, so only those are loaded.
    tied = [load(store, p) for p in held if _dates(p) == latest]
    return max(tied, key=_last_merge, default=None)


def _dates(project: dict) -> tuple[str, str]:
    return project["target_date"] or "", project["start_date"]


def _last_merge(feature: Feature) -> tuple[str, str]:
    return max((s.get("completed_at") or "" for s in feature.stories), default=""), feature.project["id"]


def parked(store: Store, team: str) -> list[dict]:
    held = [p for p in team_features(store, team) if not p["start_date"]]
    return sorted(held, key=lambda p: (p["name"], p["id"]))


def describe(project: dict) -> str:
    return f"{project['name']} ({project['id']})"


@dataclass(frozen=True)
class Budget:
    weeks: int
    start: date
    today: date

    @property
    def days_used(self) -> int:
        return (self.today - self.start).days

    @property
    def budget_days(self) -> int:
        return 7 * self.weeks

    @property
    def planning_note(self) -> bool:
        return self.days_used > 3.5

    @property
    def over(self) -> bool:
        return self.days_used > self.budget_days


def budget_of(project: dict, today: date) -> Budget | None:
    if not project["start_date"] or not project["target_date"]:
        return None
    start = date.fromisoformat(project["start_date"])
    days = (date.fromisoformat(project["target_date"]) - start).days
    return Budget(days // 7, start, today) if days in (7, 14) else None
