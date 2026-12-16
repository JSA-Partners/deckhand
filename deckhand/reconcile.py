from __future__ import annotations

from collections.abc import Callable, Mapping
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
    projects,
    queue,
    retry,
    review_gaps,
    seeding,
    stalls,
    startable,
    strays,
    timebox,
    turns,
    wakes,
)
from deckhand.actions import Action, Adopt, Close, Flush, Launch, Leave, Mirror, Post, Remove, Resume, Stop
from deckhand.features import Feature, Phase, phase
from deckhand.idle import began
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
    # Read only where a held change could lift, so a tick runs git for few worktrees.
    heads: Callable[[Path], str | None] = lambda worktree: None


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

    # A live hand starts its turn as soon as it reads a message, so its slot is taken with the post.
    def wake(self, name: str) -> bool:
        session = self.alive(name)
        if session is None or fleet.holds_slot(session) or name in self.reserved:
            return True
        if not self.free():
            return False
        self.used += 1
        self.reserved.add(name)
        return True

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
        tick = _Tick(facts, sessions, reading.me, used(facts), set(facts.busy), set(reserved(facts) | woken(facts)))
        hands = fleet.hands(sessions)
        stopped = [s for held in reading.held for s in stops(held, tick.me, hands)]
        stopped += cuts.actions(reading.team_records, tick.me, hands, facts.clones, reading.closed_pulls)
        stopped += timebox.stops(facts.boxes, fleet.spikes(sessions))
        tick.acted.update(stop.name for stop in stopped)
        left = [m for held in reading.held for m in marks(held, tick.me, facts.hands, hands, facts.launching)]
        read = (reading.held, reading.worked, reading.team_records)
        left += gone(*read, facts.hands, hands, facts.launching) if facts.readable else []
        found += stopped + left
        found += turns.answered(tick) + turns.never_started(tick)
        for feature in reading.worked:
            found += turns.finished(tick, feature) + turns.answers(tick, feature) + turns.changes_ended(tick, feature)
            synced = turns.sync(tick, store, feature)
            found += turns.replies(tick, feature) + turns.nudges(tick, store, feature, unblocked(synced))
            found += synced + turns.approvals(tick, feature)
        for chore in reading.chores:
            found += turns.finished(tick, chore) + turns.answers(tick, chore) + turns.nudges(tick, store, chore)
        found += turns.prompted(tick) + delivery.deliver(tick, reading.held)
        for feature in projects.ordered(reading.worked):
            works = strays.guarded(store, feature, startable.startable(store, feature, tick.me, facts.clones))
            found += _start(tick, store, feature, crew.reach(feature, tick.me, works))
        for chore in reading.chores:
            found += _start(tick, store, chore, startable.after_merge(chore, tick.me, facts.clones))
        for held in reading.held if facts.configured else []:
            found += _cloneless(tick, store, held)
        found += _mirrors(facts, reading) if facts.readable else []
        closing = [f for f in reading.closing if facts.readable and _closes(f, tick.me, reading)]
        found += [Close(f.project["id"], reading.team, f) for f in closing]
        found += turns.wanted_spikes(tick) + turns.stalled_spikes(tick, store, reading.feature)
        found += merged.checks(store, reading.held, tick.me, facts.clones) if facts.readable else []
        found += seeding.due(reading.held, tick.me, facts.clones)
    return [action for action in found if action.name not in facts.busy]


def unblocked(synced: list[Action]) -> frozenset[str]:
    return frozenset(a.name for a in synced if isinstance(a, Post) and a.kind == wakes.UNBLOCKED)


def _closes(feature: Feature, me: str, reading: Reading) -> bool:
    loaded = [reading.feature, *reading.crewed, *reading.others, *reading.chores]
    return close.due(feature, loaded) and features.owner(feature)[0] == me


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
def _mirrors(facts: Facts, reading: Reading) -> list[Mirror]:
    if reading.me is None:
        return []
    held = [(f, facts.contracts.get(f.project["id"], "")) for f in [*reading.held, *reading.leaving]]
    due = [action for feature, contract in held for action in mirror.due(feature, contract, facts.mirrored, reading.me)]
    due += [action for feature in reading.held for action in mirror.marks(feature, facts.mirrored, reading.me)]
    return due + mirror.statuses([*reading.held, *reading.leaving, *reading.closing], facts.mirrored, reading.me)


# The keys of the mirrors still due, known only while Linear reads well and names me.
def mirrors_due(facts: Facts) -> frozenset[str] | None:
    reading = facts.reading
    if not facts.readable or reading is None or reading.me is None:
        return None
    return frozenset(action.key for action in _mirrors(facts, reading))


def _holding(facts: Facts) -> set[str]:
    return {s.name for s in facts.read.sessions if fleet.holds_slot(s)}


# A hand stopped as unheard keeps its slot until the Resume that carries its mail.
def reserved(facts: Facts) -> frozenset[str]:
    stopped = {m.hand for m in facts.pending if m.delivered is None and m.seq in facts.unheard}
    return frozenset(name for name in stopped - _holding(facts) - facts.busy if _resumable(facts, name))


def _resumable(facts: Facts, name: str) -> bool:
    sessions = [s for s in facts.read.sessions if s.name == name]
    return not any(fleet.alive(s) for s in sessions) and delivery.resumable_session(facts, name) is not None


# A fleet read can lag the turn that heard the message, so a message just heard still counts for a while.
def _coming(facts: Facts, message: Message) -> bool:
    if message.delivered is None:
        return True
    heard, row = epoch(message.delivered), facts.hands.get(message.hand)
    over = row is not None and row.turn_ended is not None and epoch(row.turn_ended) > heard
    return not over and facts.now - heard < fleet.LAUNCH_GRACE


# A live hand the engine woke took its slot with the post, so it counts until its turn shows.
def woken(facts: Facts) -> frozenset[str]:
    waking = [m for m in facts.pending if m.kind in (wakes.NUDGE, wakes.UNBLOCKED) and m.seq not in facts.unheard]
    mailed = {m.hand for m in waking if _coming(facts, m) and not m.key.startswith(wakes.PROMPTED)} | facts.busy
    ready = {s.name for s in facts.read.sessions if fleet.alive(s) and not s.waiting_for}
    return frozenset((mailed & ready) - _holding(facts) - facts.holds)


def used(facts: Facts) -> int:
    taken = len(facts.holds - _holding(facts)) + len(reserved(facts)) + len(woken(facts))
    return fleet.slots_used(facts.read.sessions) + taken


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
        # A hand with no turn since its last launch or resume never ran its prompt there, so it starts fresh too.
        held = row if not chore and not back and restart else None
        if held is not None and held.session and held.kind == launch and tick.listed(held.session) and began(held):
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
