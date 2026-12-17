from __future__ import annotations

from operator import attrgetter
from typing import TYPE_CHECKING

from deckhand import asks, chores, cuts, fleet, queue, reassign, stalls, startable, timebox, wakes
from deckhand.actions import Action, Resume, Stop
from deckhand.features import Feature
from deckhand.idle import WORKING_IDLE_AFTER, began, over
from deckhand.records import epoch
from deckhand.store.state import HandRow, Message

if TYPE_CHECKING:
    from deckhand.reading import Reading
    from deckhand.reconcile import Facts, _Tick

UNHEARD_AFTER = 120.0
_started = attrgetter("started_at")


def deliver(tick: _Tick, held: list[Feature]) -> list[Action]:
    waiting: dict[str, list[Message]] = {}
    for message in tick.facts.pending:
        waiting.setdefault(message.hand, []).append(message)
    found = []
    for name, messages in sorted(waiting.items()):
        if name in tick.acted:
            continue
        unheard = [m for m in messages if m.delivered is None and m.seq not in tick.facts.unheard]
        session, row = tick.alive(name), tick.facts.hands.get(name)
        if session is None:
            resume = _resume(tick, held, name, messages)
            if resume is not None:
                found.append(tick.take(resume, slot=True))
        elif (
            unheard and _over(session, row, unheard) and not session.waiting_for and _deaf(tick, session, row, unheard)
        ):
            if tick.room(name) or fleet.holds_slot(session):
                stop = Stop(name, session.id, "unheard", tuple(m.seq for m in unheard))
                found.append(tick.take(stop, slot=not fleet.holds_slot(session)))
    return found


# The person's recorded Done on a prompt is the typed fact that a turn is over when no Stop hook said so.
def _over(session: fleet.Session, row: HandRow | None, unheard: list[Message]) -> bool:
    return over(session, row) or any(m.key.startswith(wakes.PROMPTED) for m in unheard)


def _resume(tick: _Tick, held: list[Feature], name: str, messages: list[Message]) -> Resume | None:
    session = resumable_session(tick.facts, name)
    if session is None or not tick.room(name) or tick.backing_off(name):
        return None
    row = tick.facts.hands.get(name)
    # A session with no turn since its launch never ran its skill, so it starts fresh and fetches its mail then.
    if row is not None and not began(row):
        return None
    last = max((s for s in tick.sessions if s.name == name), key=_started, default=None)
    cwd = row.cwd if row is not None else last.cwd if last is not None else ""
    feature, story = story_of(held, name)
    records = feature.records.get(story["id"], []) if feature is not None and story is not None else []
    start = queue.last_start(records)
    text, seqs = wakes.prompt(messages), tuple(m.seq for m in messages)
    if any(m.seq in tick.facts.unheard and m.delivered is None for m in messages):
        return Resume(name, session, cwd, text, seqs)
    launch = row.kind if row is not None else str(start.data.get("kind")) if start is not None else queue.STORY_HAND
    restarts = row.restarts if row is not None else None
    if not stalls.auto_restart(records, launch, restarts) and stalls.stall_answer(records, launch) != stalls.RESTART:
        return None
    fresh = asks.hand_start(story, records, launch) if story is not None else None
    return Resume(name, session, cwd, text, seqs, fresh, restart=True)


def resumable_session(facts: Facts, name: str) -> str | None:
    sessions = [s for s in facts.read.sessions if s.name == name]
    row = facts.hands.get(name)
    newest = max(sessions, key=_started, default=None)
    session = row.session if row is not None else newest.session_id if newest is not None else None
    if not session or not any(s.session_id == session for s in facts.read.sessions):
        return None
    reading = facts.reading
    ended = (reading.answered if reading is not None else frozenset()) | timebox.stopped(facts.boxes)
    if name.startswith(fleet.SPIKE) and fleet.ref_of(name) in ended:
        return None
    feature, story = story_of(reading.held if reading is not None else [], name)
    if feature is None or story is None:
        return None if reading is not None and _cut_since(facts, reading, row, session) else session
    if reading is not None and not startable.launchable(feature, story, reading.team_records):
        return None
    me = facts.reading.me if facts.reading is not None else None
    records = feature.records.get(story["id"], [])
    if me is not None and (reassign.elsewhere_owned(story, me) or reassign.handed_back(records, me)):
        return None
    start = queue.last_start(records)
    return None if start is not None and chores.finished(story, records, start) else session


# A story out of every feature read may sit in one over the limit, so only its cut holds its hand back.
def _cut_since(facts: Facts, reading: Reading, row: HandRow | None, session: str) -> bool:
    started = max((s for s in facts.read.sessions if s.session_id == session), key=_started, default=None)
    if row is None or started is None:
        return False
    return cuts.left_since(reading.team_records, row.issue, started)


def story_of(held: list[Feature], name: str) -> tuple[Feature | None, dict | None]:
    if name.startswith(fleet.HAND):
        for feature in held:
            story = next((s for s in feature.live if fleet.hand_name(s["identifier"]) == name), None)
            if story is not None:
                return feature, story
    return None, None


# A turn can start with no stamp, so mail to a hand the fleet calls working waits out the long window.
def _deaf(tick: _Tick, session: fleet.Session, row: HandRow | None, messages: list[Message]) -> bool:
    last_end = epoch(row.turn_ended) if row is not None and row.turn_ended else 0.0
    oldest = min(epoch(m.written) for m in messages)
    window = WORKING_IDLE_AFTER if session.state == fleet.WORKING else UNHEARD_AFTER
    return tick.facts.now - max(oldest, last_end, tick.facts.woke) > window
