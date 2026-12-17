from __future__ import annotations

from typing import TYPE_CHECKING

from deckhand import delivery, fleet
from deckhand.records import epoch
from deckhand.store.state import Message

if TYPE_CHECKING:
    from deckhand.reconcile import Facts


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


# A live hand with a message counts until its turn shows, the person's answer and the captain's reply included.
def woken(facts: Facts) -> frozenset[str]:
    mailed = {m.hand for m in facts.pending if m.seq not in facts.unheard and _coming(facts, m)} | facts.waking
    ready = {s.name for s in facts.read.sessions if fleet.alive(s) and not s.waiting_for}
    return frozenset((mailed & ready) - _holding(facts) - facts.holds)


# An answer wakes its hand past the cap, so only the hands that fit may be stopped and resumed in their slot.
def fitting(facts: Facts) -> frozenset[str]:
    coming = woken(facts)
    unheard = {m.hand for m in facts.pending if m.delivered is None}
    first = sorted(coming, key=lambda name: (name in unheard, name))
    return frozenset(first[: max(0, facts.cap - used(facts) + len(coming))])


def used(facts: Facts) -> int:
    taken = len(facts.holds - _holding(facts)) + len(reserved(facts)) + len(woken(facts))
    return fleet.slots_used(facts.read.sessions) + taken
