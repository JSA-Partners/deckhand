from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime

from deckhand import clone_items, fleet, idle, queue, reading, slots, stalls, starts, status
from deckhand.linear.client import LinearError
from deckhand.lines import Lines
from deckhand.linker import Linked
from deckhand.reading import Reading
from deckhand.reconcile import Facts
from deckhand.records import iso
from deckhand.step import Refusal
from deckhand.store.state import HandRow, LocalState
from deckhand.worker import problem


# Only a launch, resume or stop in flight holds a story; a posted message or an adoption does not.
def held(facts: Facts, holding: frozenset[str]) -> tuple[frozenset[str], int, frozenset[str]]:
    resuming = slots.reserved(replace(facts, busy=frozenset()))
    nudged = idle.nudged(facts.pending, facts.now, facts.woke)
    quiet = frozenset(fleet.ref_of(name) for name in resuming | nudged | holding)
    return quiet, slots.used(replace(facts, busy=holding, holds=holding)), resuming


Seen = dict[str, tuple[str, str]]
LIMITED, FLOOR = "limited_until", "floor"


# A hand blocked on no named wait is on a prompt or retrying, and either is timed from when it began.
def _blocked(session: fleet.Session) -> str:
    held = fleet.alive(session) and session.state == fleet.BLOCKED and session.status != "idle"
    return fleet.BLOCKED if held else ""


# A failed fleet read saw nothing clear, so it keeps every wait it had.
def stamped(read: fleet.Fleet, idle: frozenset[str], seen: Mapping[str, tuple[str, str]]) -> tuple[fleet.Fleet, Seen]:
    if read.note:
        return read, dict(seen)
    at, kept = iso(int(read.read_at * 1000)), {}
    for s in read.sessions:
        wait = s.waiting_for if fleet.alive(s) and s.waiting_for else "idle" if s.name in idle else _blocked(s)
        prior = seen.get(s.id)
        if wait:
            kept[s.id] = prior if prior is not None and prior[0] == wait else (wait, at)
    sessions = [replace(s, since=kept[s.id][1]) if s.id in kept else s for s in read.sessions]
    return replace(read, sessions=sessions), kept


class Shown:
    def __init__(self, team: str, state: LocalState, lines: Lines) -> None:
        self._team, self._state, self._lines = team, state, lines
        self._fleet: fleet.Fleet | None = None
        self._quiet: frozenset[str] = frozenset()
        self._idle: frozenset[str] = frozenset()
        self._used: int | None = None
        self._unread = ""
        # None until the first patch, so a restart clears what the last run left.
        self._kept: dict[str, str | None] | None = None
        self._seen: Seen = {}

    def stamp(self, read: fleet.Fleet, idle: frozenset[str]) -> fleet.Fleet:
        read, self._seen = stamped(read, idle, self._seen)
        return read

    def moved(self, read: fleet.Fleet, quiet: frozenset[str], idle: frozenset[str], slots: int) -> bool:
        return read != self._fleet or quiet != self._quiet or idle != self._idle or slots != self._used

    def stale(self, at: str, why: str) -> None:
        previous = status.get(self._state)
        if previous is not None:
            self._write(status.stale(previous, at, why), previous)

    # A limit or a floor shows between reads, since neither waits on Linear.
    def engine(self, limit: str | None) -> None:
        kept = {LIMITED: limit, FLOOR: self._lines.floor()}
        previous = status.get(self._state) if kept != self._kept else None
        if previous is not None:
            self._write(previous | kept, previous)
            self._kept = kept

    # Said only when it changes, so it never hides a newer line.
    def _say_unread(self, read: fleet.Fleet, waiting: list[queue.Item]) -> None:
        refs = {item.ref for item in waiting if item.kind == stalls.UNREAD}
        names = ", ".join(sorted(s.name for s in read.sessions if s.unread and fleet.ref_of(s.name) in refs))
        if names == self._unread:
            return
        self._unread = names
        if names:
            self._lines.say(stalls.UNREAD, stalls.UNREAD_LINE.format(names))
        else:
            self._lines.clear(stalls.UNREAD)

    def read(
        self,
        good: Linked,
        read: fleet.Fleet,
        hands: dict[str, HandRow],
        idle: frozenset[str],
        quiet: frozenset[str],
        slots: tuple[int, frozenset[str]],
        limit: str | None,
        stale: tuple[str, str] | None,
    ) -> Reading | None:
        stores = good.stores
        assert stores is not None
        restarts = {row.ref: row.restarts for row in hands.values()}
        failures = {row.ref: row.turn_failures for row in hands.values()}
        try:
            found = reading.read(
                stores("app"),
                lambda: stores("person"),
                self._team,
                read,
                good.local,
                datetime.fromtimestamp(good.at, UTC),
                quiet=quiet,
                restarts=restarts,
                failures=failures,
                idle=frozenset(fleet.ref_of(name) for name in idle),
            )
        except (LinearError, Refusal) as error:
            self._lines.say("read", f"cannot read: {problem(error)}")
            return None
        self._fleet, self._quiet, self._idle, self._used = read, quiet, idle, slots[0]
        self._lines.clear("read")
        self._say_unread(read, found.waiting)
        previous = status.get(self._state)
        held = found.crewed or [found.feature]
        broken = {i.ref: i for f in held for i in clone_items.policy_items(f, good.local.clones, good.broken)}
        missing = [i for f in held for i in clone_items.missing_items(stores("app"), f, found.me, good.local.clones)]
        untrusted = clone_items.trust_items(self._state.keyed(clone_items.UNTRUSTED), good.local.clones)
        failing = starts.items(self._state.keyed(starts.FAILED), self._state.hands())
        waiting = queue.ranked([*broken.values(), *missing, *untrusted, *failing, *found.waiting])
        at = iso(int(good.at * 1000))
        shown = status.snapshot(at, self._team, found.facts, waiting, read.sessions, found.me is None, idle, *slots)
        self._kept = {LIMITED: limit, FLOOR: self._lines.floor()}
        shown |= self._kept
        if stale is not None:
            shown["stale_since"] = (previous or {}).get("stale_since") or stale[0]
            shown["stale_why"] = stale[1]
        self._write(shown, previous)
        return found

    def _write(self, shown: dict, previous: dict | None) -> None:
        if shown == previous:
            return
        try:
            status.put(self._state, shown)
        except Refusal as error:
            self._lines.say("snapshot", f"cannot write the snapshot: {error.rule}")
        else:
            self._lines.clear("snapshot")
