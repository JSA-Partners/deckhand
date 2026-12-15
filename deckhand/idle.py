from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping

from deckhand import fleet, sandbox, wakes
from deckhand.records import epoch
from deckhand.store.state import HandRow, Message

IDLE_AFTER = 120.0
# A turn can start without a prompt hook and so without a stamp, so a working hand gets a longer window.
WORKING_IDLE_AFTER = 600.0
UNSTARTED = "unstarted"
# Rows Claude Code writes only inside a turn; a stamp-less turn, such as one a task notice opens, still writes them.
TURN_ROWS = frozenset({"user", "assistant", "attachment", "queue-operation"})
TAIL = 256 * 1024


def began(row: HandRow) -> bool:
    return bool(row.turn_started or row.turn_ended)


# A hand whose first turn never starts runs no hook, so only its launch and the absent turn stamps say so.
def unstarted(sessions: list[fleet.Session], hands: Mapping[str, HandRow], now: float, woke: float) -> dict[str, str]:
    found = {}
    for name, row in hands.items():
        for session in sessions:
            if (session.id, session.session_id) != (row.short, row.session) or fleet.turned(session, row):
                continue
            if session.state != fleet.WORKING or session.waiting_for or session.starting:
                continue
            since = now - max(fleet.launched_at(session, row), woke)
            # A sleep can outlast the attach grace, so a session read after a wake gets the grace again.
            if since > WORKING_IDLE_AFTER or (not fleet.alive(session) and now - woke >= fleet.LAUNCH_GRACE):
                found[name] = session.id
    return found


def ended(row: HandRow) -> bool:
    if not row.turn_ended:
        return False
    return row.turn_started is None or epoch(row.turn_started) < epoch(row.turn_ended)


def over(session: fleet.Session, row: HandRow | None) -> bool:
    return session.state != fleet.WORKING or (row is not None and ended(row))


# The transcript's last turn row is before its last turn end only once the turn is over.
def closed(row: HandRow) -> bool:
    if not row.session:
        return False
    found = False
    for path in (sandbox.claude_dir() / "projects").glob(f"*/{row.session}.jsonl"):
        found = _closed(path)
    return found


def _closed(path: os.PathLike) -> bool:
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - TAIL))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return False
    over = False
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        kind = entry.get("type") if isinstance(entry, dict) else None
        if kind == "system" and entry.get("subtype") == "turn_duration":
            over = True
        elif kind in TURN_ROWS:
            over = False
    return over


# A hand's own nudge does not end its idleness, so it still reads as idle while the nudge goes unheard.
def idle(
    read: fleet.Fleet,
    hands: Mapping[str, HandRow],
    pending: list[Message],
    now: float,
    woke: float,
    turn_over: Callable[[HandRow], bool] = lambda row: False,
) -> frozenset[str]:
    if read.note:
        return frozenset()
    mailed = {m.hand for m in pending if m.kind != wakes.NUDGE}
    found = set()
    for name, row in hands.items():
        alive = [s for s in read.sessions if s.name == name and fleet.alive(s)]
        session = max(alive, key=lambda s: s.started_at, default=None)
        if session is None or session.waiting_for or name in mailed or not row.turn_ended:
            continue
        # A hand retrying an API call mid-turn is still in its turn, so only a finished turn counts.
        working = session.state == fleet.WORKING or fleet.retrying(session)
        if working and not ended(row):
            continue
        since = now - max(epoch(row.turn_ended), woke)
        # Claude Code can list a hand that ended its turn as busy and blocked, the shape of a retry.
        if working and session.state != fleet.WORKING and IDLE_AFTER < since <= WORKING_IDLE_AFTER:
            working = not turn_over(row)
        if since > (WORKING_IDLE_AFTER if working else IDLE_AFTER):
            found.add(name)
    # A hand that never started and could not be stopped has spent its restart, so it waits on the person.
    stuck = unstarted(read.sessions, hands, now, woke)
    return frozenset(found | {name for name in stuck if hands[name].restarts})


# A nudge the hand has not heard yet still has its unheard window to run before anyone asks the person.
def nudged(pending: list[Message], now: float, woke: float) -> frozenset[str]:
    return frozenset(
        m.hand
        for m in pending
        if m.kind == wakes.NUDGE and m.delivered is None and now - max(epoch(m.written), woke) <= IDLE_AFTER
    )
