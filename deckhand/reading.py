from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from deckhand import (
    asks,
    chores,
    claims,
    clock,
    close,
    config,
    crew,
    cuts,
    drafts,
    features,
    fleet,
    git,
    merged,
    order,
    queue,
    settings,
    spikes,
    stage,
    strays,
)
from deckhand.features import Feature, Phase
from deckhand.policy import Policy
from deckhand.records import Record
from deckhand.settings import Settings
from deckhand.step import Refusal
from deckhand.store import Store


@dataclass(frozen=True)
class Reading:
    team: str
    feature: Feature | None
    me: str | None
    waiting: list[queue.Item]
    facts: dict
    notes: list[str]
    chores: list[Feature] = field(default_factory=list)
    leaving: list[Feature] = field(default_factory=list)
    settings: Settings = field(default_factory=Settings)
    crewed: list[Feature] = field(default_factory=list)
    others: list[Feature] = field(default_factory=list)
    assigned: list[Feature] = field(default_factory=list)
    team_records: dict[tuple[str, str], Record] = field(default_factory=dict)
    closed_pulls: frozenset[str] = frozenset()
    closing: list[Feature] = field(default_factory=list)
    answered: frozenset[str] = frozenset()

    @property
    def worked(self) -> list[Feature]:
        return [*self.crewed, *self.assigned]

    @property
    def held(self) -> list[Feature]:
        return [*self.worked, *self.chores]

    def mapped(self, change: Callable[[Feature], Feature]) -> Reading:
        primary = [self.feature] if self.feature is not None else []
        held = {f.project["id"]: f for f in [*primary, *self.held]}
        kept = {id: change(f) for id, f in held.items()}

        def each(found: list[Feature]) -> list[Feature]:
            return [kept[f.project["id"]] for f in found]

        feature = kept[self.feature.project["id"]] if self.feature is not None else None
        return replace(
            self, feature=feature, crewed=each(self.crewed), assigned=each(self.assigned), chores=each(self.chores)
        )


def read(
    store: Store,
    person: Callable[[], Store],
    team: str,
    fleet_read: fleet.Fleet,
    local: config.LocalConfig,
    now: datetime,
    quiet: frozenset[str] = frozenset(),
    notes: list[str] | None = None,
    restarts: Mapping[str, int] | None = None,
    idle: frozenset[str] = frozenset(),
    failures: Mapping[str, int] | None = None,
) -> Reading:
    if notes is None:
        notes = [fleet_read.note] if fleet_read.note else []
    me = _me(person, notes)
    unclosed = features.unclosed(store, team)
    limits = _settings(store, team, notes)
    found = _open(store, team, me, (limits.features_in_progress, unclosed), notes)
    notes += [line for f in found for line in strays.notes(store, f, me)]
    crewed = crew.ordered(found, me)
    opened = [*crewed, *[f for f in found if f not in crewed]]
    others = [f for f in found if not any(f is held for held in crewed)]
    feature = _primary(store, (team, unclosed, me), crewed, found, notes)
    crewed = crewed or ([feature] if feature is not None and not found else [])
    live = frozenset(ref for ref, s in fleet.hands(fleet_read.sessions).items() if fleet.alive(s))
    assigned = [f for f in others if me is not None and crew.holds(f, me, live)]
    elsewhere = _elsewhere(store, team, [*found, *crewed], fleet_read, notes)
    counts = (restarts, failures)
    worked = ([*crewed, *assigned], others, elsewhere)
    team_records = {(r.kind, r.subject): r for r in store.records(settings.issue_id(team))}
    notes += [line for f in found for line in cuts.returned(f, team_records)]
    waiting = _waiting(store, team, worked, me, fleet_read, local, notes, quiet, counts, idle, limits, now)
    waiting = queue.ranked([*waiting, *_closes(list(team_records.values()), me)])
    held = (team, now)
    facts = _facts(store, held, feature, opened, elsewhere, fleet_read, me, local, notes)
    groups = {"crewed": crewed, "others": others, "assigned": assigned}
    closed = frozenset(store.recorded(cuts.PULL_CLOSED))
    closing = _closing(store, (team, unclosed), feature, me, list(team_records.values()))
    closes = {"team_records": team_records, "closed_pulls": closed, "closing": closing}
    closes["answered"] = answered(store, [*crewed, *assigned], fleet_read)
    return Reading(team, feature, me, waiting, facts, notes, elsewhere, settings=limits, **groups, **closes)


# Only a listed spike session can be stopped or resumed, so the answers are read only then.
def answered(store: Store, worked: list[Feature], read: fleet.Fleet) -> frozenset[str]:
    if not fleet.spikes(read.sessions):
        return frozenset()
    found = {spikes.key_of(f.project["id"], document) for f in worked for document in spikes.answered(store, f)}
    return frozenset(key for key in found if key)


def _closes(team_records: list[Record], me: str | None) -> list[queue.Item]:
    return [*close.items(team_records, me), *close.offers(team_records, me)] if me is not None else []


# Only the owner's engine writes the report, so a feature led by someone else is never loaded for it.
def _closing(
    store: Store, asked: tuple[str, list[str]], primary: Feature | None, me: str | None, held: list[Record]
) -> list[Feature]:
    if me is None:
        return []
    loaded = {primary.project["id"]: primary} if primary is not None else {}
    started = features.started_features(store, *asked)
    # A tally Linear refused waits in the outbox, and the close it ends is not sent again while it waits.
    queued = store.queued_records(settings.issue_id(asked[0]))
    projects = [p for p in close.closing(store, started, [*held, *queued]) if p["lead"] in (None, me)]
    found = [loaded.get(p["id"]) or features.load(store, p) for p in projects]
    return [f for f in found if features.owner(f)[0] == me]


# The close check asks for the same features, so it costs no request of its own.
def _open(store: Store, team: str, me: str | None, asked: tuple[int, list[str]], notes: list[str]) -> list[Feature]:
    limit, unclosed = asked
    try:
        found, left = features.open_features(store, team, me, limit, unclosed)
    except Refusal as error:
        notes.append(str(error))
        return []
    if left:
        notes.append(f"more features are open than the team's limit of {limit}: {', '.join(left)}")
    return found


# With no person to read, the first open feature is shown, though nothing is crewed or started.
def _primary(
    store: Store,
    asked: tuple[str, list[str], str | None],
    crewed: list[Feature],
    found: list[Feature],
    notes: list[str],
) -> Feature | None:
    if not found:
        return _released(store, asked, notes)
    return crewed[0] if crewed else found[0] if asked[2] is None else None


def _released(store: Store, asked: tuple[str, list[str], str | None], notes: list[str]) -> Feature | None:
    try:
        return features.released(store, *asked)
    except Refusal as error:
        notes.append(str(error))
    return None


def _settings(store: Store, team: str, notes: list[str]) -> Settings:
    held, note = settings.of(store, team)
    if note is not None:
        notes.append(note)
    return held


def _elsewhere(store: Store, team: str, seen: list[Feature], read: fleet.Fleet, notes: list[str]) -> list[Feature]:
    alive = frozenset(s.name for s in read.sessions if fleet.alive(s))
    try:
        return chores.elsewhere(store, team, {s["id"] for f in seen for s in f.stories}, alive)
    except Refusal as error:
        notes.append(str(error))
    return []


def _me(person: Callable[[], Store], notes: list[str]) -> str | None:
    try:
        return claims.me(person())
    except Refusal as error:
        notes.append(str(error))
    return None


def _budget(store: Store, held: tuple[str, datetime], feature: Feature) -> dict | None:
    team, now = held
    found = clock.of(store, team, feature.project, now)
    if found is None or features.phase(feature) is Phase.RELEASED:
        return None
    return {
        "feature": feature.project["name"],
        "project": feature.project["id"],
        "days_used": found.days_used,
        "budget_days": found.budget_days,
        "half": found.half,
        "over": found.over,
        "recorded": found.recorded,
    }


def _blockers(story: dict, edges: list[tuple[str, str]], by_id: dict[str, dict]) -> list[str]:
    held = [by_id[blocker] for blocker, blocked in edges if blocked == story["id"] and blocker in by_id]
    return sorted(s["identifier"] for s in held if not features.done(s))


def _draft_at(records: list[Record]) -> str | None:
    draft = drafts.untaken(records)
    return draft.at if draft is not None else None


def _drafted(records: list[Record]) -> bool:
    return drafts.drafted(records) and not drafts.built(records)


def _build_order(store: Store, feature: Feature, me: str | None) -> tuple[list[dict], list[str]]:
    edges = order.edges(store, feature)
    by_id = {s["id"]: s for s in feature.live}
    placed, cycle = order.build_order(feature.live, edges)
    rows = [
        {
            "ref": s["identifier"],
            "title": s["title"],
            **merged.row(s),
            "owner": s["assignee_name"],
            "mine": me is None or s["assignee"] in (None, me),
            "blocked_by": _blockers(s, edges, by_id),
            "stage": stage.as_data(stage.of(s, feature.records.get(s["id"], []), feature.approval)),
            "draft": _draft_at(feature.records.get(s["id"], [])),
            "drafted": _drafted(feature.records.get(s["id"], [])),
            "said": asks.said(feature.records.get(s["id"], [])),
            "approved": not features.replanning(feature),
        }
        for s in placed
    ]
    return rows, cycle


def policy_for(
    notes: list[str],
    clones: dict[str, Path] | None = None,
    runner: git.Runner = git.run,
    held: Settings | None = None,
) -> Callable[[dict], Policy]:
    clones = clones if clones is not None else {}
    held = held if held is not None else Settings()
    loaded: dict[Path, Policy | Refusal] = {}

    def load(clone: Path) -> Policy | Refusal:
        if clone not in loaded:
            try:
                loaded[clone] = Policy.load(clone, runner)
            except Refusal as error:
                loaded[clone] = error
        return loaded[clone]

    def policy(story: dict) -> Policy:
        clone = next((clones[label] for label in story["labels"] if label in clones), None)
        found = load(clone) if clone is not None else None
        if isinstance(found, Policy):
            return settings.policy(found, held)
        error = found or Refusal(f"no clone for {', '.join(story['labels'])} in {config.config_dir() / config.FILE}")
        if str(error) not in notes:
            notes.append(str(error))
        return Policy("")

    return policy


def _waiting(
    store: Store,
    team: str,
    held: tuple[list[Feature], list[Feature], list[Feature]],
    me: str | None,
    read: fleet.Fleet,
    local: config.LocalConfig,
    notes: list[str],
    quiet: frozenset[str],
    counts: tuple[Mapping[str, int] | None, Mapping[str, int] | None],
    idle: frozenset[str],
    kept: Settings,
    now: datetime,
) -> list[queue.Item]:
    if me is None:
        return []
    policy = policy_for(notes, local.clones, held=kept)
    restarts, failures = counts
    worked, others, elsewhere = held
    found: list[queue.Item] = []
    for n, feature in enumerate(worked or [None]):
        found += queue.items(
            store,
            team,
            feature,
            me,
            read,
            policy,
            quiet=quiet,
            restarts=restarts,
            failures=failures,
            idle=idle,
            elsewhere=elsewhere if n == 0 else (),
            now=now,
        )
    return queue.ranked([*found, *crew.join_items(store, others, me)])


def _team_stories(store: Store, feature: Feature, me: str | None) -> list[dict]:
    mine = crew.crews(feature, me)
    edges = order.edges(store, feature)
    by_id = {s["id"]: s for s in feature.live}
    return [
        {
            "ref": s["identifier"],
            "title": s["title"],
            **merged.row(s),
            "owner": s["assignee_name"] or features.owner_name(feature),
            "mine": me is not None and (s["assignee"] == me or (mine and s["assignee"] is None)),
            "blocked_by": _blockers(s, edges, by_id),
            "stage": _visible(s, feature),
        }
        for s in sorted(feature.live, key=lambda s: s["number"])
    ]


def _visible(story: dict, feature: Feature) -> dict | None:
    seen = stage.visible(story, feature.records.get(story["id"], []))
    return stage.as_data(seen) if seen is not None else None


def _listed(store: Store, held: tuple[str, datetime], feature: Feature, me: str | None) -> dict:
    return {
        "name": feature.project["name"],
        "owner": features.owner_name(feature),
        "phase": features.phase(feature).value,
        "mine": crew.crews(feature, me),
        "waiting_on": crew.waiting_on(feature, me),
        "budget": _budget(store, held, feature),
    }


def _facts(
    store: Store,
    held: tuple[str, datetime],
    feature: Feature | None,
    opened: list[Feature],
    elsewhere: list[Feature],
    read: fleet.Fleet,
    me: str | None,
    local: config.LocalConfig,
    notes: list[str],
) -> dict:
    facts = empty(notes, read, local) | {
        "feature": feature.project["name"] if feature is not None else None,
        "chores": sum(chores.unsettled(f) for f in elsewhere),
        "me": me,
        "features": [_listed(store, held, f, me) for f in opened],
        "team_stories": [row for f in opened if f is not feature for row in _team_stories(store, f, me)],
    }
    if feature is not None:
        facts["budget"] = _budget(store, held, feature)
        facts["order"], facts["cycle"] = _build_order(store, feature, me)
    return facts


def empty(notes: list[str], read: fleet.Fleet, local: config.LocalConfig) -> dict:
    return {
        "notes": notes,
        "unreachable": False,
        "slots": {"used": fleet.slots_used(read.sessions), "cap": local.slot_cap},
        "feature": None,
        "budget": None,
        "order": [],
        "cycle": [],
        "chores": 0,
        "features": [],
        "team_stories": [],
    }
