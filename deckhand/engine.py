from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import IO

from deckhand import (
    __version__,
    acts,
    answers,
    budget,
    claiming,
    config,
    features,
    fleet,
    git,
    idle,
    mirror,
    reading,
    resting,
    shown,
    spikes,
    startable,
    status,
    timebox,
    upgrade,
    wakes,
    watch,
)
from deckhand.actions import Action, CheckFloor, Launch, Post, Remove, Resume, Stop
from deckhand.linear.client import LinearError
from deckhand.lines import Lines, Stories
from deckhand.linker import Linked
from deckhand.poller import Polled, stop_all
from deckhand.reading import Reading
from deckhand.reconcile import Facts, mirrors_due, reconcile
from deckhand.records import Record, epoch, iso
from deckhand.step import Refusal
from deckhand.store.state import HEARTBEAT, SLEEP_GAP, HandRow, LocalState
from deckhand.worker import Works, problem

FLEET_EVERY, LINEAR_EVERY, RECONCILE_EVERY, HEARTBEAT_EVERY = 5.0, 60.0, 1.0, 5.0
LOCK = "engine.lock"
STDERR = "engine.stderr"
READING = "reading Linear"
HOLDS = Launch | Resume | Stop
SESSIONS = Launch | Resume | Stop | Remove


def lock(state_dir: Path) -> IO[str] | None:
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = (state_dir / LOCK).open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    handle.truncate(0)
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def _stories(facts: Facts) -> Stories | None:
    found = facts.reading
    if found is None or not found.held or found.me is None:
        return None
    live = [s for feature in found.held for s in feature.live]
    names = {s["id"]: fleet.hand_name(s["identifier"]) for s in live}
    finished = frozenset(names[s["id"]] for s in live if features.finished(s))
    mine = frozenset(names[s["id"]] for s in live if s["assignee"] in (None, found.me))
    owing = frozenset(names[s["id"]] for feature in found.held for s in startable.owing(feature, found.me))
    spikes_done = frozenset(fleet.spike_name(key) for key in found.answered | timebox.stopped(facts.boxes))
    return Stories(finished, mine, frozenset(names.values()) | frozenset(facts.hands), owing, spikes_done)


class Engine:
    def __init__(
        self,
        team: str,
        state: LocalState,
        fleets: Polled[fleet.Fleet],
        linear: Polled[Linked],
        worker: Works,
        clock: Callable[[], float] = time.time,
        pid: int | None = None,
        runner: git.Runner = git.run,
        copies: Polled[None] | None = None,
    ) -> None:
        self._state, self._fleets, self._linear, self._worker = state, fleets, linear, worker
        self._copies = (copies,) if copies is not None else ()
        self._clock, self._pid = clock, pid if pid is not None else os.getpid()
        self._runner = runner
        self._first, self._legacy = upgrade.start(state, self._iso(clock()), runner)
        self._woke = clock()
        self._slept: float | None = None
        self._ticked: float | None = None
        self._beat = self._reconciled = float("-inf")
        self._newest: Linked | None = None
        self._newer: str | None = None
        self._good: Linked | None = None
        self._reading: reading.Reading | None = None
        self._lines = Lines()
        self._shown = shown.Shown(team, state, self._lines)
        self._settling: dict[str, tuple[float, bool]] = {}
        self._flying: list[Action] = []
        self._poked_for = 0.0
        self._poked_at: float | None = None
        self._turn_poked = float("-inf")
        self._budget = budget.Budget()
        self._idle: frozenset[str] = frozenset()

    def tick(self) -> None:
        now = self._clock()
        gap, self._ticked = (now - self._ticked if self._ticked is not None else 0.0), now
        if gap < -SLEEP_GAP:
            self._rewind(now)
        if abs(gap) > SLEEP_GAP:
            self._woke = self._slept = now
            self.refresh()
            self._heartbeat(now)
            return
        if now - self._beat >= HEARTBEAT_EVERY:
            self._heartbeat(now)
        try:
            self._step(now)
        except Refusal as error:
            self._lines.say("state", f"cannot read the state: {error.rule}")
        else:
            self._lines.clear("state")

    # A clock stepped back leaves each mark in the future, holding its gate shut until the clock catches up.
    def _rewind(self, now: float) -> None:
        self._beat = self._reconciled = self._turn_poked = float("-inf")
        self._settling = {name: (now, holds) for name, (_, holds) in self._settling.items()}
        self._lines.rewind(now)

    def _step(self, now: float) -> None:
        changed = self._state.changed()
        self._budget = budget.held(self._state, now)
        hands = self._state.hands()
        # Any link landing after a wake counts, a budget-gated one included; read first so it matches the link taken.
        answered = self._linear.began()
        linked = self._take_link(now)
        self._poke_on_turn_end(hands, now)
        busy = self._collect(now)
        if self._lines.recheck(now) and CheckFloor().name not in busy:
            self._worker.submit(CheckFloor())
        self._shown.engine(self._limit(now))
        read, good = self._fleets.latest(), self._good
        if read is None or good is None or good.stores is None:
            return
        read = fleet.claimed(read, hands, good.local.operator)
        due = now - self._reconciled >= RECONCILE_EVERY
        self._idle = idle.idle(read, hands, self._state.pending(), now, self._woke, resting.closed)
        read = self._shown.stamp(read, self._idle)
        fresh = self._fresh_records(good) if due else None
        if fresh is not None:
            self._keep_records(fresh)
        now_facts = self._facts(now, read, hands, busy)
        # Reconcile before the snapshot, so a stop decided this tick already holds its story's stalled item.
        began = self._fleets.began()
        # A read that began past now did so before the clock stepped back, so it is no read since the wake.
        linked_since = self._slept is None or (answered is not None and self._slept < answered <= now)
        if due and began is not None and self._woke < began <= now and linked_since and self._reading is not None:
            self._reconciled = now
            self._reconcile(good, now_facts)
        quiet, slots, resuming = shown.held(now_facts, self._holding())
        if changed or linked or fresh is not None or self._shown.moved(read, quiet, self._idle, slots):
            stale = (self._iso(now), self._newest.code) if self._newest is not None and self._newest.error else None
            found = self._shown.read(good, read, hands, self._idle, quiet, (slots, resuming), self._limit(now), stale)
            if found is not None:
                self._reading = self._held(found, good)

    def _heartbeat(self, now: float) -> None:
        try:
            self._state.beat(self._pid, now)
        except Refusal as error:
            self._lines.say("heartbeat", f"cannot write the heartbeat: {error.rule}")
        else:
            self._beat = now
            self._lines.clear("heartbeat")

    def _take_link(self, now: float) -> bool:
        newest = self._linear.latest()
        if newest is None or newest is self._newest:
            return False
        self._newest, self._newer = newest, upgrade.newer(upgrade.ROOT, __version__)
        if not newest.error:
            self._good, self._reading = newest, self._held(newest.reading, newest)
            return True
        self._shown.stale(self._iso(now), newest.code)
        return False

    def _limit(self, now: float) -> str | None:
        until = self._budget.until
        return self._iso(until) if until is not None and self._budget.limited(now) else None

    def _poke_on_turn_end(self, hands: dict[str, HandRow], now: float) -> None:
        ended = max((epoch(row.turn_ended) for row in hands.values() if row.turn_ended), default=0.0)
        last = self._newest.at if self._newest is not None else float("-inf")
        spare = not self._budget.low(now) and not self._budget.limited(now)
        if ended > last and ended > self._poked_for and spare and now - self._turn_poked >= budget.POKE_GAP:
            self._poked_for, self._poked_at, self._turn_poked = ended, now, now
            self._linear.poke()

    def _collect(self, now: float) -> frozenset[str]:
        busy = self._worker.busy()
        for action, line in self._worker.results():
            self._flying = [flown for flown in self._flying if flown != action]
            self._lines.heard(action, line, now)
            if isinstance(action, SESSIONS):
                self._settling[action.name] = (now, isinstance(action, HOLDS))
                self._fleets.poke()
        began = self._fleets.began()
        self._settling = {n: kept for n, kept in self._settling.items() if began is None or began <= kept[0]}
        return busy | frozenset(self._settling)

    def _holding(self) -> frozenset[str]:
        settled = {name for name, (_, holds) in self._settling.items() if holds}
        return frozenset(settled | {action.name for action in self._flying if isinstance(action, HOLDS)})

    def _facts(self, now: float, read: fleet.Fleet, hands: dict[str, HandRow], busy: frozenset[str]) -> Facts:
        good = self._good
        local = good.local if good is not None else config.LocalConfig()
        return Facts(
            now=now,
            woke=self._woke,
            read=read,
            hands=hands,
            pending=self._state.pending(),
            reading=self._reading,
            cap=local.slot_cap,
            busy=busy,
            holds=self._holding(),
            waking=frozenset(a.name for a in self._flying if isinstance(a, Post) and a.clash is None),
            backoff=self._lines.backoff(),
            clones=local.clones,
            policies=good.policies if good is not None else {},
            unheard=acts.unheard(self._state),
            labels=good.labels if good is not None else {},
            contracts=good.contracts if good is not None else {},
            configured=good is not None and good.configured,
            idle=self._idle,
            readable=self._newest is not None and not self._newest.error and not self._budget.limited(now),
            posted=self._state.posted(hands),
            mirrored=self._mirrored(),
            asked=_asked(self._reading),
            prompted=self._state.keyed(wakes.PROMPTED),
            boxes=timebox.read(self._state),
            heads=lambda worktree: git.known_head(worktree, self._runner),
            launching=claiming.launching(self._state),
            outbox=good.stores("app").waiting() if good is not None and good.stores is not None else 0,
        )

    def _mirrored(self) -> dict[str, str]:
        return {key: str(body.get("digest")) for key, body in self._state.keyed(mirror.PREFIX).items()}

    def _held(self, found: Reading | None, good: Linked) -> Reading | None:
        before = self._reading
        if found is None or before is None or good.stores is None or found.me is None:
            return found
        try:
            kept = mirror.leaving(
                [*before.held, *before.leaving], found.held, good.stores("app").records, self._mirrored(), found.me
            )
        except Refusal:
            return found
        return replace(found, leaving=kept) if kept else found

    def _fresh_records(self, good: Linked) -> dict[str, list[Record]] | None:
        held = self._reading.held if self._reading is not None else []
        stories = [s for feature in held for s in feature.stories]
        if not stories or good.stores is None:
            return None
        try:
            app = good.stores("app")
            read = [features.refreshed(f, {s["id"]: app.records(s["id"]) for s in f.stories}) for f in held]
            fresh = {id: found for f in read for id, found in f.records.items()}
        except Refusal:
            return None
        kept = {s["id"]: feature.records.get(s["id"], []) for feature in held for s in feature.stories}
        return None if fresh == kept else fresh

    # A read that misses the memo while Linear is down still hands reconcile the records written since.
    def _keep_records(self, fresh: dict[str, list[Record]]) -> None:
        held = self._reading
        if held is None:
            return
        self._reading = held.mapped(lambda feature: features.refreshed(feature, fresh))

    def _reconcile(self, good: Linked, facts: Facts) -> None:
        assert good.stores is not None
        store = good.stores("app")
        try:
            self._reading = upgrade.settle(store, self._reading, self._first)
            facts = replace(facts, reading=self._reading)
            found = reconcile(facts, store)
        except (LinearError, Refusal) as error:
            self._lines.say("reconcile", f"cannot reconcile: {problem(error)}")
            return
        self._lines.clear("reconcile")
        self._lines.settle(facts.read, _stories(facts), facts.outbox, facts.now, mirrors_due(facts))
        for action in found:
            if self._lines.backing_off(action, facts.now) or (self._newer and isinstance(action, Launch | Resume)):
                continue
            self._flying.append(action)
            self._worker.submit(action)

    def refresh(self) -> None:
        self._poked_at = self._clock()
        self._fleets.poke()
        self._linear.poke()

    # A deaf captain asks the person nothing, so it comes before any line the engine retries on its own.
    def note(self) -> str:
        deaf = watch.deaf(self._fleets.latest(), watch.heard(self._state), self._clock(), self._woke)
        restart = upgrade.RESTART.format(new=self._newer, old=__version__) if self._newer else ""
        return "; ".join(line for line in (watch.DEAF if deaf else "", restart, self._note(), *self._legacy) if line)

    def _note(self) -> str:
        newest = self._newest
        paused = budget.phrase(self._budget, self._clock())
        if paused:
            return self._lines.newest() or paused
        if self._poked_at is not None and (newest is None or newest.at < self._poked_at):
            return READING
        if self._lines.newest():
            return self._lines.newest()
        if self._reading is not None and self._reading.facts.get("cycle"):
            return status.cycle_line(self._reading.facts["cycle"])
        if newest is not None and newest.error:
            return f"cannot read Linear: {newest.error}"
        good = self._good
        return "; ".join(good.problems) if good is not None else ""

    def finishing(self) -> bool:
        return self._worker.working()

    # Ctrl-C while stopping still says which hands stopped, since the screen is gone after it.
    def stop_all(self, runner: git.Runner | None = None) -> list[str]:
        runner = runner or self._runner
        stopped: list[str] = []
        left: list[fleet.Session] | None = None
        said: list[str] = []
        try:
            self._worker.stop()
            read = fleet.read_with(runner, self._state.hands())
            if read.note:
                said = [f"cannot stop the hands: {read.note}"]
            else:
                left = [s for s in read.sessions if fleet.alive(s) and s.name.startswith((fleet.HAND, fleet.SPIKE))]
            while left:
                line = self._stop(left[0], runner)
                ref = fleet.ref_of(left.pop(0).name)
                if line:
                    said.append(line)
                else:
                    stopped.append(ref)
        except KeyboardInterrupt:
            named = ", ".join(fleet.ref_of(s.name) for s in left) if left else ""
            said.append(f"stopped: {', '.join(stopped) or 'none'}")
            if named or left is None:
                said.append(f"not stopped: {named or 'every hand still running'}")
        for line in said:
            self._lines.say("stop", line)
        return said

    def _stop(self, session: fleet.Session, runner: git.Runner) -> str:
        try:
            git.call(["claude", "stop", session.id], None, runner)
        except git.GitError as error:
            return f"{fleet.ref_of(session.name)}: {error.stderr_tail}"
        return ""

    def close(self) -> None:
        with ExitStack() as closing:
            closing.callback(self._state.close)
            closing.callback(self._worker.stop)
            # Fleets halt first: the first Linear read waits on the first fleet read until that halt frees it.
            closing.callback(stop_all, self._fleets, self._linear, *self._copies)
            self._state.drop(HEARTBEAT)

    def _iso(self, at: float) -> str:
        return iso(int(at * 1000))


# Hand rows outlive their feature, so only a spike asked in the feature being planned may be restarted.
def _asked(held: Reading | None) -> frozenset[str]:
    feature = held.feature if held is not None else None
    if feature is None or feature.stories:
        return frozenset()
    return frozenset(spikes.keys(answers.state_dir(), feature.project["id"]))
