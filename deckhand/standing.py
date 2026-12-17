from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from deckhand import fleet, queue, stalls

DONE = "Done"
DRIFT = "{} merged on GitHub; Linear still shows {}, which is Linear's to move"
NEEDS, WORKING, STOPPED, QUEUED, MERGED = "needs you", "working", "stopped", "queued", "done today"
TEAM, WAITS = "team", "waiting"
ORDER = (NEEDS, WORKING, WAITS, STOPPED, QUEUED, TEAM, MERGED)
NOT_STARTED = ("drafting", "planning")
FAILED = "failed"


@dataclass(frozen=True)
class Hand:
    ref: str
    state: str
    spike: bool
    id: str = ""
    status: str = ""
    waiting_for: str = ""
    started_at: str = ""
    idle: bool = False
    resuming: bool = False
    alive: bool = True
    resting: bool = False

    @property
    def live(self) -> bool:
        return self.state in fleet.LIVE

    @property
    def retrying(self) -> bool:
        waiting = self.waiting_for or None
        return not self.resting and fleet.retries(self.state, self.status or None, waiting, self.alive)

    @property
    def holds(self) -> bool:
        held = fleet.holds(self.state, self.status or None, self.waiting_for or None, self.alive)
        return self.resuming or (held and not self.idle and not self.resting)


@dataclass(frozen=True)
class Entry:
    kind: str
    ref: str
    story: dict
    item: dict | None = None
    hand: Hand | None = None


def text(found: object, key: str) -> str:
    value = found.get(key) if isinstance(found, dict) else None
    return value if isinstance(value, str) else ""


def dicts(found: object, key: str) -> list[dict]:
    value = found.get(key) if isinstance(found, dict) else None
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def needs(items: list[dict]) -> list[dict]:
    return [item for item in items if text(item, "state") == queue.ASKS]


# A sign-off held with a bare Not yet is asked again only once a head or words change it.
# An item with no next line is fixed outside the session, so it is said in chat and never asked.
# A held item was put off in a dialog and comes back with the person's next message.
# A plan talked through with the person moves in that talk, so it is never the next item.
def asked(items: list[dict], held: frozenset[str] = frozenset()) -> dict | None:
    items = [item for item in items if item.get("talked") is not True]
    waiting = (item for item in needs(items) if item.get("put_off") is not True and item.get("next"))
    ready = (item for item in waiting if text(item, "key") not in held)
    planning = (item for item in items if text(item, "state") == queue.PLANNING)
    return next(ready, None) or next(planning, None)


# The captain's own first work, when a question for the person outranks it.
def behind(items: list[dict], top: dict | None) -> dict | None:
    if top is None or text(top, "state") != queue.ASKS:
        return None
    own = (item for item in items if text(item, "state") == queue.PLANNING and item.get("talked") is not True)
    return next(own, None)


def strings(found: object, key: str) -> list[str]:
    value = found.get(key) if isinstance(found, dict) else None
    return [entry for entry in value if isinstance(entry, str)] if isinstance(value, list) else []


def timestamp(at: str) -> float | None:
    try:
        stamp = datetime.fromisoformat(at).timestamp() if at else None
        return stamp if stamp is None or datetime.fromtimestamp(stamp) else None
    except (ValueError, OverflowError, OSError):
        return None


def filed(status: dict) -> dict[str, Hand]:
    return {
        text(h, "ref"): Hand(
            text(h, "ref"),
            text(h, "state"),
            text(h, "name").startswith(fleet.SPIKE),
            status=text(h, "status"),
            waiting_for=text(h, "waiting_for"),
            started_at=text(h, "started_at"),
            idle=h.get("idle") is True,
            resuming=h.get("resuming") is True,
            alive=h.get("alive") is not False,
            resting=h.get("resting") is True,
        )
        for h in dicts(status, "hands")
    }


def flagged(status: dict, flag: str) -> frozenset[str]:
    return frozenset(text(h, "ref") for h in dicts(status, "hands") if h.get(flag) is True)


def live(
    sessions: list[fleet.Session], idle: frozenset[str] = frozenset(), resuming: frozenset[str] = frozenset()
) -> dict[str, Hand]:
    held = [(ref, s, False) for ref, s in fleet.hands(sessions).items()]
    held += [(ref, s, True) for ref, s in fleet.spikes(sessions).items()]
    return {
        ref: Hand(
            ref,
            s.state,
            spike,
            s.id,
            s.status or "",
            s.waiting_for or "",
            s.started_at,
            ref in idle,
            ref in resuming,
            fleet.alive(s),
            s.resting,
        )
        for ref, s, spike in held
    }


def started(story: dict) -> bool:
    name = text(story.get("stage"), "name")
    return bool(name) and name not in NOT_STARTED


# A hand whose story waits on another starts again by itself, unless it failed or waits for an answer.
def _resting(story: dict, hand: Hand | None) -> str:
    held = hand is not None and (hand.state == FAILED or bool(hand.waiting_for))
    return WAITS if strings(story, "blocked_by") and started(story) and not held else STOPPED


# Once a story's draft is in and no story hand has started, a hand that holds no slot is its finished draft hand.
def _story(story: dict, hand: Hand | None) -> str:
    if hand is not None and not hand.holds and story.get("drafted") is True:
        hand = None
    if hand is not None and (hand.holds or story.get("mine") is not False):
        return WORKING if hand.holds else _resting(story, hand)
    if story.get("mine") is False:
        return TEAM
    return _resting(story, hand) if started(story) else QUEUED


def classify(status: dict, hands: dict[str, Hand], today: float | None = None) -> list[Entry]:
    items = sorted(dicts(status, "items"), key=lambda i: (not text(i, "since"), text(i, "since")))
    stories = dicts(status, "stories")
    by_ref = {text(s, "ref"): s for s in stories}
    waiting = {text(i, "ref") for i in items}
    found = {kind: [] for kind in ORDER}
    for i in items:
        own = STOPPED if text(i, "kind") in (stalls.STALLED, stalls.UNREAD) else WORKING
        kind = NEEDS if text(i, "state") == queue.ASKS else own
        found[kind].append(Entry(kind, text(i, "ref"), by_ref.get(text(i, "ref"), {}), i, hands.get(text(i, "ref"))))
    for story in [*stories, *dicts(status, "team_stories")]:
        ref, hand = text(story, "ref"), hands.get(text(story, "ref"))
        if text(story, "state") == DONE:
            done = timestamp(text(story, "completed_at"))
            if today is not None and done is not None and done >= today:
                found[MERGED].append(Entry(MERGED, ref, story))
        elif ref not in waiting:
            found[_story(story, hand)].append(Entry(_story(story, hand), ref, story, None, hand))
    for ref, hand in hands.items():
        if hand.spike and ref not in waiting and ref not in by_ref and (hand.live or hand.state == FAILED):
            kind = WORKING if hand.holds else STOPPED
            found[kind].append(Entry(kind, ref, {}, None, hand))
    return [entry for kind in ORDER for entry in found[kind]]


def counts(entries: list[Entry]) -> dict[str, int]:
    return {kind: sum(entry.kind == kind for entry in entries) for kind in ORDER}


def drift(story: dict) -> str:
    state = text(story, "linear_state")
    return DRIFT.format(text(story, "ref"), state) if state else ""
