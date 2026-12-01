from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from deckhand import chores, claims, config, features, fleet, git, order, queue, settings, stage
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

    @property
    def held(self) -> list[Feature]:
        return [*([self.feature] if self.feature is not None else []), *self.chores]


def read(
    store: Store,
    person: Callable[[], Store],
    team: str,
    fleet_read: fleet.Fleet,
    local: config.LocalConfig,
    today: date,
    quiet: frozenset[str] = frozenset(),
    notes: list[str] | None = None,
    restarts: Mapping[str, int] | None = None,
    idle: frozenset[str] = frozenset(),
    failures: Mapping[str, int] | None = None,
) -> Reading:
    if notes is None:
        notes = [fleet_read.note] if fleet_read.note else []
    feature = _current(store, team, notes)
    held = _settings(store, team, notes)
    elsewhere = _elsewhere(store, team, feature, fleet_read, notes)
    me = _me(person, notes)
    counts = (restarts, failures)
    waiting = _waiting(store, team, feature, elsewhere, me, fleet_read, local, notes, quiet, counts, idle, held)
    facts = _facts(store, feature, elsewhere, waiting, fleet_read, me, local, today, notes)
    return Reading(team, feature, me, waiting, facts, notes, elsewhere, settings=held)


def _current(store: Store, team: str, notes: list[str]) -> Feature | None:
    try:
        return features.current(store, team)
    except Refusal as error:
        notes.append(str(error))
    return None


def _settings(store: Store, team: str, notes: list[str]) -> Settings:
    held, note = settings.of(store, team)
    if note is not None:
        notes.append(note)
    return held


def _elsewhere(store: Store, team: str, feature: Feature | None, read: fleet.Fleet, notes: list[str]) -> list[Feature]:
    alive = frozenset(s.name for s in read.sessions if fleet.alive(s))
    try:
        held = features.open_features(store, team) or ([feature] if feature is not None else [])
        return chores.elsewhere(store, team, {s["id"] for f in held for s in f.stories}, alive)
    except Refusal as error:
        notes.append(str(error))
    return []


def _me(person: Callable[[], Store], notes: list[str]) -> str | None:
    try:
        return claims.me(person())
    except Refusal as error:
        notes.append(str(error))
    return None


def _budget(feature: Feature, today: date) -> dict | None:
    budget = features.budget_of(feature.project, today)
    if budget is None:
        return None
    note = features.phase(feature) is Phase.PLANNING and budget.planning_note
    return {
        "feature": feature.project["name"],
        "days_used": budget.days_used,
        "budget_days": budget.budget_days,
        "planning_note": note,
    }


def _blockers(story: dict, edges: list[tuple[str, str]], by_id: dict[str, dict]) -> list[str]:
    held = [by_id[blocker] for blocker, blocked in edges if blocked == story["id"] and blocker in by_id]
    return sorted(s["identifier"] for s in held if s["state"] != order.DONE)


def _draft_at(records: list[Record]) -> str | None:
    draft = features.untaken_draft(records)
    return draft.at if draft is not None else None


def _build_order(store: Store, feature: Feature, me: str | None) -> tuple[list[dict], list[str]]:
    edges = order.edges(store, feature)
    by_id = {s["id"]: s for s in feature.live}
    placed, cycle = order.build_order(feature.live, edges)
    rows = [
        {
            "ref": s["identifier"],
            "title": s["title"],
            "state": s["state"],
            "owner": s["assignee_name"],
            "mine": me is None or s["assignee"] in (None, me),
            "blocked_by": _blockers(s, edges, by_id),
            "stage": stage.as_data(stage.of(s, feature.records.get(s["id"], []), feature.approval)),
            "completed_at": s.get("completed_at"),
            "draft": _draft_at(feature.records.get(s["id"], [])),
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
    feature: Feature | None,
    elsewhere: list[Feature],
    me: str | None,
    read: fleet.Fleet,
    local: config.LocalConfig,
    notes: list[str],
    quiet: frozenset[str],
    counts: tuple[Mapping[str, int] | None, Mapping[str, int] | None],
    idle: frozenset[str],
    held: Settings,
) -> list[queue.Item]:
    if me is None:
        return []
    policy = policy_for(notes, local.clones, held=held)
    restarts, failures = counts
    return queue.items(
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
        elsewhere=elsewhere,
    )


def _facts(
    store: Store,
    feature: Feature | None,
    elsewhere: list[Feature],
    waiting: list[queue.Item],
    read: fleet.Fleet,
    me: str | None,
    local: config.LocalConfig,
    today: date,
    notes: list[str],
) -> dict:
    top = waiting[0] if waiting else None
    released = feature is not None and features.phase(feature) is Phase.RELEASED
    facts = empty(notes, read, local) | {
        "top": {"lines": top.lines, "next": top.next} if top else None,
        "feature": feature.project["name"] if feature is not None else None,
        "release": released and not any(chores.open_in(f) for f in [feature, *elsewhere]),
        "chores": sum(chores.unsettled(f) for f in elsewhere),
        "me": me,
    }
    if feature is not None:
        facts["budget"] = _budget(feature, today)
        facts["order"], facts["cycle"] = _build_order(store, feature, me)
    return facts


def empty(notes: list[str], read: fleet.Fleet, local: config.LocalConfig) -> dict:
    return {
        "notes": notes,
        "unreachable": False,
        "top": None,
        "slots": {"used": fleet.slots_used(read.sessions), "cap": local.slot_cap},
        "feature": None,
        "budget": None,
        "order": [],
        "cycle": [],
        "release": False,
        "chores": 0,
    }
