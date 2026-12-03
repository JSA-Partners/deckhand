from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from deckhand import (
    asks,
    chores,
    close,
    crew,
    cuts,
    delivery,
    features,
    fleet,
    merged,
    mirror,
    queue,
    retry,
    review_gaps,
    spikes,
    stalls,
    startable,
    strays,
    timebox,
    turns,
    wakes,
)
from deckhand.actions import Action, Adopt, Close, Flush, Launch, Leave, Post, Remove, Resume, Stop
from deckhand.features import Feature, Phase, phase
from deckhand.launch import SPIKE
from deckhand.policy import Policy
from deckhand.reading import Reading
from deckhand.reassign import came_back, gone, handed_back, held_elsewhere, marks, retired, stops
from deckhand.records import Record, epoch
from deckhand.store import Store
from deckhand.store.state import HandRow, Message


@dataclass(frozen=True)
class Facts:
    now: float
    woke: float
    read: fleet.Fleet
    hands: dict[str, HandRow]
    pending: list[Message]
    reading: Reading | None
    cap: int
    busy: frozenset[str] = frozenset()
    holds: frozenset[str] = frozenset()
    backoff: Mapping[str, tuple[int, float]] = field(default_factory=dict)
    clones: Mapping[str, Path] = field(default_factory=dict)
    policies: Mapping[Path, Policy] = field(default_factory=dict)
    unheard: frozenset[int] = frozenset()
    labels: Mapping[str, list[str]] = field(default_factory=dict)
    idle: frozenset[str] = frozenset()
    readable: bool = True
    posted: frozenset[str] = frozenset()
    mirrored: Mapping[str, str] = field(default_factory=dict)
    asked: frozenset[str] = frozenset()
    prompted: Mapping[str, dict] = field(default_factory=dict)
    launching: Mapping[str, dict] = field(default_factory=dict)
    contracts: Mapping[str, str] = field(default_factory=dict)
    configured: bool = True
    outbox: int = 0
    boxes: Mapping[str, dict] = field(default_factory=dict)


@dataclass
class _Tick:
    facts: Facts
    sessions: list[fleet.Session]
    me: str
    used: int
    acted: set[str] = field(default_factory=set)
    reserved: set[str] = field(default_factory=set)

    def free(self) -> bool:
        return self.used < self.facts.cap

    def room(self, name: str) -> bool:
        return name in self.reserved or self.free()

    def alive(self, name: str) -> fleet.Session | None:
        return max((s for s in self.sessions if s.name == name and fleet.alive(s)), key=_started, default=None)

    def listed(self, session: str | None) -> bool:
        return bool(session) and any(s.session_id == session for s in self.sessions)

    def backing_off(self, name: str) -> bool:
        held = self.facts.backoff.get(name)
        if held is None:
            return False
        tries, last = held
        return self.facts.now - last < retry.wait(tries)

    def mail(self, name: str) -> list[Message]:
        return [m for m in self.facts.pending if m.hand == name]

    def policy_for(self, story: dict) -> Policy:
        return self.facts.policies[startable.clone_of(story, self.facts.clones)]

    def take(self, action: Launch | Resume | Stop, slot: bool) -> Action:
        self.acted.add(action.name)
        if action.name in self.reserved:
            self.reserved.discard(action.name)
        else:
            self.used += slot
        return action


def _started(session: fleet.Session) -> str:
    return session.started_at


def reconcile(facts: Facts, store: Store) -> list[Action]:
    if facts.read.note:
        return []
    removed, sessions = _copies(facts)
    found: list[Action] = [*removed, *_adopt(facts, sessions), *_flush(facts, store)]
    reading = facts.reading
    if reading is not None and reading.me is not None:
        tick = _Tick(facts, sessions, reading.me, used(facts), set(facts.busy), set(reserved(facts)))
        hands = fleet.hands(sessions)
        stopped = [s for held in reading.held for s in stops(held, tick.me, hands)]
        stopped += cuts.actions(reading.team_records, tick.me, hands, facts.clones, reading.closed_pulls)
        stopped += timebox.stops(facts.boxes, fleet.spikes(sessions))
        tick.acted.update(stop.name for stop in stopped)
        left = [m for held in reading.held for m in marks(held, tick.me, facts.hands, hands, facts.launching)]
        read = (reading.held, reading.worked, reading.team_records)
        left += gone(*read, facts.hands, hands, facts.launching) if facts.readable else []
        found += stopped + left
        for feature in reading.worked:
            found += turns.finished(tick, feature) + turns.answered(tick, store, feature)
            found += turns.answers(tick, feature)
            found += turns.nudges(tick, store, feature) + turns.sync(tick, feature)
        for chore in reading.chores:
            found += turns.finished(tick, chore) + turns.answers(tick, chore) + turns.nudges(tick, store, chore)
        found += turns.prompted(tick) + delivery.deliver(tick, reading.held)
        for feature in reading.worked:
            works = strays.guarded(store, feature, startable.startable(store, feature, tick.me, facts.clones))
            found += _start(tick, store, feature, crew.reach(feature, tick.me, works))
        for chore in reading.chores:
            found += _start(tick, store, chore, startable.after_merge(chore, tick.me, facts.clones))
        for held in reading.held if facts.configured else []:
            found += _cloneless(tick, store, held)
        found += _mirrors(facts, reading) if facts.readable else []
        closing = [f for f in reading.closing if facts.readable and _closes(f, tick.me)]
        found += [Close(f.project["id"], reading.team, f) for f in closing]
        found += _spikes(tick) + _stalled_spikes(tick, store, reading.feature)
        found += merged.checks(reading.held, tick.me, facts.clones) if facts.readable else []
    return [action for action in found if action.name not in facts.busy]


def _closes(feature: Feature, me: str) -> bool:
    return close.due(feature) and features.owner(feature)[0] == me


def _flush(facts: Facts, store: Store) -> list[Flush]:
    if not facts.readable:
        return []
    reading = facts.reading
    held = reading.held if reading is not None else []
    me = reading.me if reading is not None else None
    loaded = [*reading.crewed, *reading.others] if reading is not None else []
    heals = tuple(heal for f in loaded for heal in strays.heals(store, f, me))
    healed = {heal.project for heal in heals if heal.record.kind == review_gaps.KIND}
    shares = tuple(
        found for f in held if f.project["id"] not in healed and (found := _unshared(store, f, me)) is not None
    )
    if not facts.outbox and not shares and not heals:
        return []
    leadless = [f for f in held if not f.project["lead"] and phase(f) is not Phase.RELEASED]
    projects = tuple((f.project["id"], f.project["name"]) for f in leadless)
    return [Flush(projects=projects, shares=shares, heals=heals)]


# A feature reviewed before its outcome was shared gets it from its owner's machine, the one holding the rounds.
def _unshared(store: Store, feature: Feature, me: str | None) -> tuple[str, Record] | None:
    project = feature.project["id"]
    if me is None or features.owner(feature)[0] != me or phase(feature) is Phase.RELEASED:
        return None
    if (review_gaps.KIND, project) in feature.shared:
        return None
    records = [r for s in feature.live for r in feature.records.get(s["id"], [])]
    if not feature.live or not review_gaps.outcome(project, records).reviewed:
        return None
    return features.anchor(store, feature)["id"], review_gaps.shared(project, records)


# The link reads only the Contracts of open features, so an older feature's approvals are not resent.
def _mirrors(facts: Facts, reading: Reading) -> list[Action]:
    if reading.me is None:
        return []
    held = [(f, facts.contracts.get(f.project["id"], "")) for f in [*reading.held, *reading.leaving]]
    due = [action for feature, contract in held for action in mirror.due(feature, contract, facts.mirrored, reading.me)]
    return due + [action for feature in reading.held for action in mirror.marks(feature, facts.mirrored, reading.me)]


def _holding(facts: Facts) -> set[str]:
    return {s.name for s in facts.read.sessions if fleet.holds_slot(s)}


# A hand stopped as unheard keeps its slot until the Resume that carries its mail.
def reserved(facts: Facts) -> frozenset[str]:
    stopped = {m.hand for m in facts.pending if m.delivered is None and m.seq in facts.unheard}
    return frozenset(name for name in stopped - _holding(facts) - facts.busy if _resumable(facts, name))


def _resumable(facts: Facts, name: str) -> bool:
    sessions = [s for s in facts.read.sessions if s.name == name]
    return not any(fleet.alive(s) for s in sessions) and delivery.resumable_session(facts, name) is not None


def used(facts: Facts) -> int:
    return fleet.slots_used(facts.read.sessions) + len(facts.holds - _holding(facts)) + len(reserved(facts))


def _copies(facts: Facts) -> tuple[list[Remove], list[fleet.Session]]:
    groups: dict[str, list[fleet.Session]] = {}
    for session in facts.read.sessions:
        if fleet.alive(session) and session.name.startswith((fleet.HAND, fleet.SPIKE)):
            groups.setdefault(session.name, []).append(session)
    removed: list[Remove] = []
    for name, group in sorted(groups.items()):
        row = facts.hands.get(name)
        launched = [s for s in group if row is not None and row.short and s.id == row.short]
        recorded = launched or [s for s in group if row is not None and row.session and s.session_id == row.session]
        kept = recorded[0] if recorded else max(group, key=_started)
        removed += [Remove(name, s.id) for s in group if s is not kept]
    removed += _stopped_copies(facts)
    gone = {r.short for r in removed}
    return removed, [s for s in facts.read.sessions if s.id not in gone]


# A stopped session of a hand's name that is not the recorded one is a copy a failed removal left behind.
def _stopped_copies(facts: Facts) -> list[Remove]:
    listed = {s.session_id for s in facts.read.sessions}
    found = []
    for row in sorted(facts.hands.values(), key=lambda held: held.name):
        if not row.session or row.session not in listed:
            continue
        stale = [
            s for s in facts.read.sessions if s.name == row.name and s.id != row.short and s.session_id != row.session
        ]
        found += [Remove(row.name, s.id, stop=False) for s in stale if not fleet.alive(s)]
    return found


def _adopt(facts: Facts, sessions: list[fleet.Session]) -> list[Action]:
    alive = [s for s in sessions if fleet.alive(s)]
    found: list[Action] = []
    listed = {s.id for s in facts.read.sessions}
    for row in facts.hands.values():
        named = [s for s in alive if s.name == row.name]
        if row.short and row.short in listed:
            match = [s for s in alive if s.id == row.short and s.session_id != row.session]
        elif row.short:
            match = named if len(named) == 1 else []
        else:
            match = named
        if match:
            session = max(match, key=_started)
            found.append(Adopt(row.name, session.id, session.session_id))
    return found


def _since_merge(story: dict, records: list[Record]) -> bool:
    start, merged = queue.last_start(records), queue.merged_at(story)
    return start is not None and (not merged or epoch(start.at) > epoch(merged))


# A launched session lists with no status until it attaches, so a hand not yet adopted counts as starting.
def _starting(tick: _Tick, row: HandRow | None, records: list[Record]) -> bool:
    start = queue.last_start(records)
    if row is None or start is None or tick.facts.now - epoch(start.at) >= fleet.LAUNCH_GRACE:
        return False
    if not row.short:
        return True
    listed = [s for s in tick.facts.read.sessions if s.id == row.short]
    return all(s.session_id != row.session and s.state == fleet.WORKING for s in listed)


def _start(tick: _Tick, store: Store, feature: Feature, works: list[startable.Work]) -> list[Action]:
    hands = fleet.hands(tick.sessions)
    found: list[Action] = []
    for work in works:
        story, records = work.story, turns.records_of(feature, work.story)
        name = fleet.hand_name(story["identifier"])
        row = tick.facts.hands.get(name)
        if name in tick.acted or tick.alive(name) is not None or held_elsewhere(story, records, tick.me):
            continue
        if not startable.launchable(feature, story, tick.facts.reading.team_records):
            continue
        chore = features.done(story)
        if chore and stalls.waiting(story, records, False, queue.approved_of(store, feature, story)):
            continue
        # A chore hand starts fresh once after the merge; once that hand is gone, its items go to the person.
        if chore and _since_merge(story, records):
            if _starting(tick, row, records):
                continue
            tick.acted.add(name)
            found.append(Leave(name, story["id"], chores.hand_over(story, records, row.session if row else "")))
            continue
        if not tick.free() or work.clone not in tick.facts.policies:
            continue
        back = not chore and row is not None and handed_back(records, tick.me)
        restarts = row.restarts if row is not None else None
        if not chore and not back and not startable.due(store, work, feature, hands, tick.policy_for, restarts):
            continue
        launch = startable.launch_of(work.kind)
        restart = queue.last_start(records, launch) is not None
        if tick.backing_off(name):
            continue
        # A story reshaped since its last hand starts a fresh one, so its old session is never resumed.
        held = row if not chore and not back and restart else None
        if held is not None and held.session and held.kind == launch and tick.listed(held.session):
            start = asks.hand_start(story, records, launch)
            nudge = Resume(name, held.session, held.cwd, wakes.nudge_body(), (), start, restart)
            found.append(tick.take(nudge, slot=True))
        else:
            fresh = Launch(name, story["identifier"], launch, work.clone, story, tick.me, restart)
            if back and row is not None:
                found += retired(tick.sessions, row)
                fresh = came_back(fresh, row, records)
            found.append(tick.take(fresh, slot=True))
    return found


# No hand can start without a clone, so the chore goes to the person rather than holding the release.
def _cloneless(tick: _Tick, store: Store, feature: Feature) -> list[Action]:
    found: list[Action] = []
    for story in startable.cloneless(feature, tick.me, tick.facts.clones):
        name, records = fleet.hand_name(story["identifier"]), turns.records_of(feature, story)
        approved = queue.approved_of(store, feature, story)
        if name in tick.acted or tick.alive(name) is not None or stalls.waiting(story, records, False, approved):
            continue
        tick.acted.add(name)
        found.append(Leave(name, story["id"], chores.hand_over(story, records, "", chores.NO_CLONE_WHY)))
    return found


def _spikes(tick: _Tick) -> list[Action]:
    found = []
    boxed = timebox.stopped(tick.facts.boxes)
    for row in tick.facts.hands.values():
        parents = Path(row.cwd).parents
        if row.kind != SPIKE or row.short or len(parents) < 2 or tick.alive(row.name) is not None:
            continue
        if tick.free() and row.name not in tick.acted and row.ref not in boxed and not tick.backing_off(row.name):
            restart = any(s.name == row.name for s in tick.sessions)
            spike = Launch(row.name, row.ref, SPIKE, parents[1], None, tick.me, restart)
            found.append(tick.take(spike, slot=True))
    return found


# A spike that died or idles with no answer gets one restart, and a failed turn a nudge that keeps it.
def _stalled_spikes(tick: _Tick, store: Store, feature: Feature | None) -> list[Action]:
    asked, hands = tick.facts.asked, tick.facts.hands.values()
    due = (r for r in hands if not r.restarts or turns.failed_turn(r.turn_failures))
    boxed = timebox.stopped(tick.facts.boxes)
    rows = [r for r in due if r.kind == SPIKE and r.short and r.ref in asked and r.ref not in boxed]
    if feature is None or feature.stories or not tick.facts.readable or not rows:
        return []
    project = feature.project["id"]
    answered = {spikes.key_of(project, document) for document in spikes.answered(store, feature)}
    found: list[Action] = []
    for row in sorted(rows, key=lambda held: held.name):
        if row.ref in answered or row.name in tick.acted:
            continue
        session = tick.alive(row.name)
        if session is not None and row.name in tick.facts.idle and row.turn_ended:
            key = f"nudge:{row.ref}:{row.turn_ended}"
            restart = not turns.failed_turn(row.turn_failures)
            found.append(Post(row.name, key, wakes.NUDGE, wakes.nudge_body(), row.issue, None, restart=restart))
        elif session is None and not row.restarts and tick.free() and not tick.backing_off(row.name):
            found += [tick.take(action, slot=True) for action in _restarted_spike(tick, row)]
    return found


def _restarted_spike(tick: _Tick, row: HandRow) -> list[Launch | Resume]:
    if row.session and tick.listed(row.session):
        return [Resume(row.name, row.session, row.cwd, wakes.nudge_body(), (), None, restart=True)]
    parents = Path(row.cwd).parents
    return [Launch(row.name, row.ref, SPIKE, parents[1], None, tick.me, restart=True)] if len(parents) > 1 else []
