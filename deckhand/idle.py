from __future__ import annotations

from collections.abc import Mapping

from deckhand import fleet, wakes
from deckhand.records import epoch
from deckhand.store.state import HandRow, Message

IDLE_AFTER = 120.0
# A turn can start without a prompt hook and so without a stamp, so a working hand gets a longer window.
WORKING_IDLE_AFTER = 600.0


def began(row: HandRow) -> bool:
    return bool(row.turn_started or row.turn_ended)


def _launched(session: fleet.Session, row: HandRow) -> float:
    return max(epoch(session.started_at), epoch(row.resumed) if row.resumed else 0.0)


# A hand whose first turn never starts runs no hook, so only its launch and the absent turn stamps say so.
def unstarted(sessions: list[fleet.Session], hands: Mapping[str, HandRow], now: float, woke: float) -> dict[str, str]:
    found = {}
    for name, row in hands.items():
        for session in sessions:
            if (session.id, session.session_id) != (row.short, row.session) or not session.started_at:
                continue
            if session.state != fleet.WORKING or session.waiting_for or session.starting:
                continue
            launched = _launched(session, row)
            stamps = [epoch(stamp) for stamp in (row.turn_started, row.turn_ended) if stamp]
            if any(stamp >= launched for stamp in stamps):
                continue
            if not fleet.alive(session) or now - max(launched, woke) > WORKING_IDLE_AFTER:
                found[name] = session.id
    return found


def ended(row: HandRow) -> bool:
    if not row.turn_ended:
        return False
    return row.turn_started is None or epoch(row.turn_started) < epoch(row.turn_ended)


def over(session: fleet.Session, row: HandRow | None) -> bool:
    return session.state != fleet.WORKING or (row is not None and ended(row))


# A hand's own nudge does not end its idleness, so it still reads as idle while the nudge goes unheard.
def idle(
    read: fleet.Fleet, hands: Mapping[str, HandRow], pending: list[Message], now: float, woke: float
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
        working = session.state == fleet.WORKING
        if working and not ended(row):
            continue
        if now - max(epoch(row.turn_ended), woke) > (WORKING_IDLE_AFTER if working else IDLE_AFTER):
            found.add(name)
    return frozenset(found)


# A nudge the hand has not heard yet still has its unheard window to run before anyone asks the person.
def nudged(pending: list[Message], now: float, woke: float) -> frozenset[str]:
    return frozenset(
        m.hand
        for m in pending
        if m.kind == wakes.NUDGE and m.delivered is None and now - max(epoch(m.written), woke) <= IDLE_AFTER
    )
