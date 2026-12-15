from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from deckhand import fleet
from deckhand.actions import (
    Action,
    Attach,
    CheckFloor,
    Close,
    ClosePull,
    Flush,
    Launch,
    MarkApproved,
    ProjectStatus,
    PutDocument,
    Remove,
    Resume,
    RetireMerge,
    Seed,
    SettleMerge,
    Stop,
)
from deckhand.retry import RETRY_AFTER, wait

START, STOP, REMOVE, FINISHED_STOP = "start", "Stop", "Remove", "Stop:finished"
SAID = "said"
LAUNCH = f"{START}:Launch"
START_RETRY = "{} starting, retrying"
# A failed mirror clears when it lands, or when a good Linear read no longer has it due.
# A flush backs off per issue inside the store.
MIRRORS = (Attach.__name__, PutDocument.__name__, MarkApproved.__name__, ProjectStatus.__name__)
FLUSH = Flush.__name__
CLOSES = (ClosePull.__name__, Close.__name__)
SETTLE, RETIRE = SettleMerge.__name__, RetireMerge.__name__


# A line an action that landed has for the person, so it is shown a while and never backs off.
class Said(str):
    pass


# A start refused for an old Claude Code: its line names the hand, and rule is what every start shares.
class Floor(str):
    rule: str

    def __new__(cls, line: str, rule: str) -> Floor:
        found = super().__new__(cls, line)
        found.rule = rule
        return found


# A launch whose claim Linear has not taken yet is no failure: it is unshown and retried at the first backoff's pace.
class Waiting(Enum):
    CLAIM = "claim"


Heard = str | Waiting | None


@dataclass(frozen=True)
class Stories:
    finished: frozenset[str]
    mine: frozenset[str]
    wanted: frozenset[str]
    owing: frozenset[str] = frozenset()
    spikes_done: frozenset[str] = frozenset()


def _key(action: Action) -> tuple[str, str, str]:
    if isinstance(action, Launch | Resume):
        return f"{START}:{type(action).__name__}", action.name, ""
    if isinstance(action, Stop):
        return f"{STOP}:{action.why}", action.name, action.short
    if isinstance(action, Remove):
        return REMOVE, action.name, action.short
    if isinstance(action, Attach | PutDocument | MarkApproved | ProjectStatus):
        return type(action).__name__, action.name, action.key
    if isinstance(action, SettleMerge | RetireMerge):
        return type(action).__name__, action.name, action.ref
    return type(action).__name__, action.name, ""


class Lines:
    def __init__(self) -> None:
        self._held: dict[tuple[str, str, str], tuple[str, float]] = {}
        self._tries: dict[tuple[str, str, str], tuple[int, float]] = {}
        self._waits: dict[str, float] = {}
        self._checked = float("-inf")

    def say(self, key: str, line: str) -> None:
        self._held.pop((key, "", ""), None)
        self._held[(key, "", "")] = (line, 0.0)

    def clear(self, key: str) -> None:
        self._held.pop((key, "", ""), None)

    def heard(self, action: Action, line: Heard, now: float) -> None:
        if isinstance(action, CheckFloor):
            if line is None:
                self._met()
            return
        key = _key(action)
        self._waits.pop(action.name, None)
        # A start that landed or waits on its claim proves the floor met; a failure may be the version read itself.
        if key[0].startswith(START) and (line is None or isinstance(line, Said | Waiting)):
            self._met()
        if isinstance(line, Waiting):
            self._forget(key)
            self._waits[action.name] = now
            return
        if line is None or isinstance(line, Said):
            self._forget(key)
            if isinstance(line, Said):
                self._held[(SAID, action.name, "")] = (line, now)
            if isinstance(action, Stop | Launch) and action.say:
                short = action.short if isinstance(action, Stop) else ""
                self._held[(SAID, action.name, short)] = (action.say, now)
            return
        self._tries[key] = (self._tries.get(key, (0, now))[0] + 1, now)
        self._held.pop(key, None)
        self._held[key] = (line, now)

    def _forget(self, key: tuple[str, str, str]) -> None:
        self._held.pop(key, None)
        self._tries.pop(key, None)

    def rewind(self, now: float) -> None:
        self._held = {key: (line, min(at, now)) for key, (line, at) in self._held.items()}
        self._tries = {key: (tries, min(at, now)) for key, (tries, at) in self._tries.items()}
        self._waits = {name: min(at, now) for name, at in self._waits.items()}
        self._checked = min(self._checked, now)

    def backoff(self) -> dict[str, tuple[int, float]]:
        found = {name: (1, at) for name, at in self._waits.items()}
        for (kind, name, _), (tries, last) in self._tries.items():
            if kind.startswith(START):
                held = found.get(name, (0, last))
                found[name] = (max(held[0], tries), max(held[1], last))
        return found

    def backing_off(self, action: Action, now: float) -> bool:
        mirrors = Attach | PutDocument | MarkApproved | ProjectStatus
        backs = Stop | Remove | mirrors | ClosePull | Close | SettleMerge | RetireMerge | Seed
        if not isinstance(action, backs):
            return False
        tries, last = self._tries.get(_key(action), (0, now))
        return bool(tries) and now - last < wait(tries)

    # Only a good fleet read, or a good Linear read, that shows the cause gone clears a failure.
    # mirrors holds the keys of the mirrors still due, and is None while Linear cannot be read.
    def settle(
        self,
        read: fleet.Fleet,
        stories: Stories | None,
        outbox: int = 0,
        now: float = 0.0,
        mirrors: frozenset[str] | None = None,
    ) -> None:
        # Once nothing waits, a flush's last line stays a while, so a dropped record is seen before it clears.
        tried = self._tries.get(_key(Flush()))
        if not outbox and tried is not None and now - tried[1] >= RETRY_AFTER:
            self._forget(_key(Flush()))
        for key, (_, said) in list(self._held.items()):
            if key[0] == SAID and now - said >= RETRY_AFTER:
                self._held.pop(key)
        if read.note:
            return
        alive = {s.name for s in read.sessions if fleet.alive(s)}
        # A session listed working with no status is not alive yet still runs, so a failed stop of it is kept.
        running = {s.id for s in read.sessions if fleet.alive(s) or s.state == fleet.WORKING}
        listed = {s.id for s in read.sessions}
        for key in list(self._tries.keys() | self._held.keys()):
            kind, name, short = key
            if not name:
                continue
            if kind.startswith(START):
                gone = name in alive
            elif kind.startswith(STOP):
                gone = short not in running
            elif kind in MIRRORS:
                gone = mirrors is not None and short not in mirrors
            else:
                gone = kind == REMOVE and short not in listed
            if gone or (stories is not None and _settled(kind, name, stories, short)):
                self._forget(key)
        for name in list(self._waits):
            if name in alive or (stories is not None and _settled(LAUNCH, name, stories)):
                del self._waits[name]

    # A floor with no start left to prove it met is read again on its own, at the first backoff's pace.
    def recheck(self, now: float) -> bool:
        if self.floor() is None or now - self._checked < RETRY_AFTER:
            return False
        self._checked = now
        return True

    def _met(self) -> None:
        for refused in [key for key, (held, _) in self._held.items() if isinstance(held, Floor)]:
            self._forget(refused)

    def floor(self) -> str | None:
        return next((line.rule for line, _ in self._held.values() if isinstance(line, Floor)), None)

    def newest(self) -> str:
        return next(reversed(self._held.values()))[0] if self._held else ""


def _settled(kind: str, name: str, stories: Stories, short: str = "") -> bool:
    # A merge check's failure stays until its story finishes or leaves, a retire's until Linear reopens the story.
    if kind == SETTLE:
        return fleet.hand_name(short) in stories.finished or fleet.hand_name(short) not in stories.wanted
    if kind == RETIRE:
        return fleet.hand_name(short) not in stories.finished
    # A finished story that still owes its after-merge chores keeps its hand's launch failure.
    ended = name in stories.finished and name not in stories.owing
    if name.startswith(fleet.SPIKE) and kind.startswith(START):
        return name in stories.spikes_done
    if kind == LAUNCH:
        return name.startswith(fleet.HAND) and (ended or name not in stories.mine)
    if kind.startswith(START):
        return ended
    if kind == FINISHED_STOP:
        return name not in stories.finished
    if kind.startswith(STOP) or kind in (REMOVE, FLUSH, SAID, *CLOSES, *MIRRORS):
        return False
    return name in stories.finished or name not in stories.wanted
