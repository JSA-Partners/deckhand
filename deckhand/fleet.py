from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace

from deckhand import config, git, resting
from deckhand.records import epoch, iso
from deckhand.step import Refusal
from deckhand.store.local import default_path
from deckhand.store.state import HandRow, LocalState

COMMAND = ["claude", "agents", "--json", "--all"]
HAND, SPIKE, CAPTAIN = "hand-", "spike-", "captain"
WORKING, BLOCKED, BUSY = "working", "blocked", "busy"
LIVE = (WORKING, BLOCKED)
FAILED = ("failed", "stopped")
PERMISSION = "permission prompt"
LATER = "later:"
LATER_FOR = 30 * 60.0
LAUNCH_GRACE = 60.0
PREFIXED = re.compile(rf"{config.OPERATOR.pattern}\.(?:{HAND}|{SPIKE}|{CAPTAIN})")


@dataclass(frozen=True)
class Session:
    id: str
    name: str
    session_id: str
    cwd: str
    started_at: str
    state: str
    status: str | None
    waiting_for: str | None
    starting: bool = False
    # When the engine first saw its current wait or idle, so a wait that comes back reads as new.
    since: str = ""
    # False once the hand's row shows no turn since this session's launch or resume.
    turned: bool = True
    # Its turn is over and nothing it started still runs, whatever state Claude Code reads from its last words.
    resting: bool = False
    # Its turn ended a while ago, and its job file cannot say what it left running.
    unread: bool = False


@dataclass(frozen=True)
class Fleet:
    sessions: list[Session] = field(default_factory=list)
    note: str = ""
    read_at: float = 0.0
    # The operator whose names it holds once claimed, so a second claim drops nothing it kept.
    operator: str | None = None


def _text(row: dict, name: str) -> str:
    value = row.get(name)
    return value if isinstance(value, str) else ""


def _optional(row: dict, name: str) -> str | None:
    value = row.get(name)
    return value if isinstance(value, str) else None


# A launched or resumed session lists as working with no status until it attaches.
def _session(row: dict, read_at: float) -> Session:
    started = row.get("startedAt")
    stamped = isinstance(started, int) and not isinstance(started, bool)
    status, state = _optional(row, "status"), _text(row, "state")
    return Session(
        id=_text(row, "id"),
        name=_text(row, "name"),
        session_id=_text(row, "sessionId"),
        cwd=_text(row, "cwd"),
        started_at=iso(started) if stamped else "",
        state=state,
        status=status,
        waiting_for=_optional(row, "waitingFor"),
        starting=stamped and status is None and state == WORKING and read_at - started / 1000 < LAUNCH_GRACE,
    )


def sessions(runner: git.Runner = git.run, clock: Callable[[], float] = time.time) -> Fleet:
    try:
        rows = json.loads(git.call(COMMAND, None, runner))
    except git.GitError as error:
        return Fleet([], f"the fleet read failed: {error}")
    except ValueError:
        return Fleet([], "the fleet read failed: claude agents printed no JSON")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return Fleet([], "the fleet read failed: claude agents printed no list of sessions")
    read_at = clock()
    return Fleet([_session(row, read_at) for row in rows], read_at=read_at)


# A continued session keeps its first start time, so the engine's resume stamp says it is still attaching.
def _attaching(session: Session, row: HandRow | None, read_at: float) -> bool:
    if row is None or not row.resumed or session.id != row.short:
        return False
    return session.status is None and session.state == WORKING and 0 <= read_at - epoch(row.resumed) < LAUNCH_GRACE


def launched_at(session: Session, row: HandRow) -> float:
    return max(epoch(session.started_at), epoch(row.resumed) if row.resumed else 0.0)


def turned(session: Session, row: HandRow) -> bool:
    if not session.started_at:
        return True
    stamps = [epoch(stamp) for stamp in (row.turn_started, row.turn_ended) if stamp]
    return any(stamp >= launched_at(session, row) for stamp in stamps)


def qualified(name: str, operator: str) -> str:
    return f"{operator}.{name}" if operator else name


# A hand started before the operator was set keeps its unprefixed name, which its row knows.
def _own(name: str, operator: str, rows: Mapping[str, HandRow]) -> str | None:
    if operator and name.startswith(f"{operator}."):
        return name.removeprefix(f"{operator}.")
    if PREFIXED.match(name) or (operator and name not in rows):
        return None
    return name


# A session may list under a title of its own, so the hand rows say whose it is.
def claimed(read: Fleet, rows: Mapping[str, HandRow], operator: str) -> Fleet:
    if read.note:
        return read
    shorts = {row.short: row for row in rows.values() if row.short}
    recorded = {row.session: row for row in rows.values() if row.session}
    owned = read.operator is not None
    named = []
    for session in read.sessions:
        row = shorts.get(session.id) or recorded.get(session.session_id)
        name = row.name if row else session.name if owned else _own(session.name, operator, rows)
        if name is None:
            continue
        starting = session.starting or _attaching(session, row, read.read_at)
        mine = row is not None and session.id == row.short
        # Read from the raw state, since the engine claims a read that was claimed before.
        held = holds(session.state, session.status, session.waiting_for, alive(session))
        rests, unread = resting.rest(row, read.read_at) if mine and not starting and held else (False, False)
        own = replace(session, name=name, starting=starting, turned=not mine or turned(session, row))
        named.append(replace(own, resting=rests, unread=unread))
    return replace(read, sessions=named, operator=read.operator if owned else operator)


def _claimed(found: Fleet, rows: Mapping[str, HandRow]) -> Fleet:
    try:
        operator = config.local().operator
    except Refusal as error:
        return Fleet([], f"the config could not be read: {error.rule}")
    return claimed(found, rows, operator)


def read_with(runner: git.Runner, rows: Mapping[str, HandRow]) -> Fleet:
    found = sessions(runner)
    return found if found.note else _claimed(found, rows)


def read(runner: git.Runner = git.run, clock: Callable[[], float] = time.time) -> Fleet:
    found = sessions(runner, clock)
    if found.note:
        return found
    try:
        with LocalState(default_path()) as rows:
            hands = rows.hands()
    except Refusal as error:
        return Fleet([], f"the hand rows could not be read: {error.rule}")
    return _claimed(found, hands)


def hand_name(ref: str) -> str:
    return HAND + ref


def spike_name(key: str) -> str:
    return SPIKE + key


def session_of(ref: str) -> str:
    return spike_name(ref) if ref and ref == os.environ.get("DECKHAND_SPIKE") else hand_name(ref)


def ref_of(name: str) -> str:
    return name.removeprefix(SPIKE) if name.startswith(SPIKE) else name.removeprefix(HAND)


def _rank(session: Session) -> tuple[bool, str]:
    return alive(session), session.started_at


def _newest(sessions: list[Session], prefix: str) -> dict[str, Session]:
    found: dict[str, Session] = {}
    for session in sessions:
        if not session.name.startswith(prefix):
            continue
        name = session.name.removeprefix(prefix)
        if name not in found or _rank(session) > _rank(found[name]):
            found[name] = session
    return found


def hands(sessions: list[Session]) -> dict[str, Session]:
    return _newest(sessions, HAND)


def spikes(sessions: list[Session]) -> dict[str, Session]:
    return _newest(sessions, SPIKE)


def captain(sessions: list[Session]) -> Session | None:
    held = [s for s in sessions if s.name == CAPTAIN and s.status is not None]
    return max(held, key=lambda s: s.started_at, default=None)


def alive(session: Session) -> bool:
    return session.status is not None or session.starting


def live(session: Session) -> bool:
    return alive(session) and session.state in LIVE


def failed(session: Session) -> bool:
    return session.state in FAILED


# Claude Code lists a session retrying a failed API call as busy and blocked on nothing.
def retries(state: str, status: str | None, waiting_for: str | None, alive: bool) -> bool:
    return alive and state == BLOCKED and status == BUSY and not waiting_for


def holds(state: str, status: str | None, waiting_for: str | None, alive: bool) -> bool:
    working = state == WORKING or (state in LIVE and waiting_for == PERMISSION)
    return (alive and working) or retries(state, status, waiting_for, alive)


def retrying(session: Session) -> bool:
    return not session.resting and retries(session.state, session.status, session.waiting_for, alive(session))


def holds_slot(session: Session) -> bool:
    return not session.resting and holds(session.state, session.status, session.waiting_for, alive(session))


def slots_used(sessions: list[Session]) -> int:
    held = [*hands(sessions).values(), *spikes(sessions).values()]
    return sum(holds_slot(session) for session in held)


# A prompt answered Later leaves the top for a while, and comes back at once for a newer wait or gap.
def put_off(session: Session, at: str, now: float | None = None) -> bool:
    with LocalState(default_path()) as rows:
        held = (rows.get(f"{LATER}{session.id}") or {}).get("at")
    if not isinstance(held, str) or not at:
        return False
    answered = epoch(held)
    return answered >= epoch(at) and (time.time() if now is None else now) - answered < LATER_FOR
