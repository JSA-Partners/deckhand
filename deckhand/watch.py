from __future__ import annotations

from dataclasses import dataclass, replace

from deckhand import brief, fleet, stalls, standing
from deckhand.records import epoch
from deckhand.step import Refusal
from deckhand.store import state

QUEUE = "deckhand: something needs the person"
PLANNING = "deckhand: planning work waits for the captain"
STOPPED = "deckhand: the engine stopped"
RUNNING = "deckhand: the engine is running"
ANSWERS = "deckhand: Linear answers again"
MAIL = "deckhand: a message waits"
SPIKE = "deckhand: a spike was answered"
STUCK = "deckhand: a spike needs the person"
DRAFT = "deckhand: a draft was saved"
DRAFT_STUCK = "deckhand: a draft hand needs the person"
HALF = "deckhand: {feature} has passed half of one week in planning"
HALF_KEY = "half:{project}"
FLOOR_KEY = "floor:{floor}"
HOLD = "hold"
HOLD_FOR = 600.0
WATCHER = "watcher"
SAID = "said"
TOLD = "told"
BEAT_EVERY = 10.0
DEAF = "the captain cannot hear the engine; close the captain and open it again"


@dataclass(frozen=True)
class Seen:
    top: str
    engine: bool | None
    seq: int
    at: float
    stale: bool = False
    recovered: str = ""
    spikes: tuple[str, ...] = ()
    drafts: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


# A crewed feature's half-week note rings under its project, once, while the feature is still in planning.
# A Claude Code below the floor rings once per refusal, which names the version found.
def notes(read: dict) -> tuple[tuple[str, str], ...]:
    floor = read.get("floor")
    found = [(FLOOR_KEY.format(floor=floor), f"deckhand: {brief.floor(read)}")] if brief.floor(read) else []
    for feature in read.get("features") or []:
        if not isinstance(feature, dict) or feature.get("mine") is not True:
            continue
        budget = feature.get("budget")
        if feature.get("phase") == "planning" and isinstance(budget, dict) and budget.get("half"):
            found.append((HALF_KEY.format(project=budget["project"]), HALF.format(feature=budget["feature"])))
    return tuple(found) + _fixed_outside(read) + _said(read)


# A hand's plain message is told to the captain once, and asks nothing.
def _said(read: dict) -> tuple[tuple[str, str], ...]:
    stories = [s for name in ("stories", "team_stories") for s in standing.dicts(read, name)]
    said = [(standing.text(s, "ref"), line) for s in stories for line in standing.strings(s, "said")]
    return tuple((f"said:{ref}:{line}", f"deckhand: {ref}'s hand says: {line}") for ref, line in said)


# What is fixed outside the session, or is a job file nobody can read, is said, never asked.
# It rings again once its wording changes.
def _fixed_outside(read: dict) -> tuple[tuple[str, str], ...]:
    items = standing.dicts(read, "items")
    held = [item for item in standing.needs(items) if not item.get("next")]
    held += [item for item in items if item.get("kind") == stalls.UNREAD]
    said = [(standing.text(item, "key"), "; ".join(standing.strings(item, "lines"))) for item in held]
    return tuple((f"{key}:{line}", f"deckhand: {line}") for key, line in said)


# An interrupted turn fires no Stop hook, so a hold also lapses ten minutes after it was taken.
def holding(body: object, now: float) -> bool:
    at = body.get("at") if isinstance(body, dict) else None
    return isinstance(at, int | float) and not isinstance(at, bool) and now - at <= HOLD_FOR


def _fresh(heard: tuple[str, ...], found: tuple[tuple[str, str], ...], held: bool) -> list[str]:
    return [line for key, line in found if key not in heard] if held else []


# The captain withholds every item while the engine is down, so an item still on top rings when it returns.
# A top of None is a snapshot that could not be read: it neither rings nor clears what was shown.
# A top that is the captain's own planning rings as its work, never as something the person must do.
# spikes and drafts pair a key with its ring line; while held, only a key not seen before rings.
# While a plan is talked through it tops nothing, so a draft that lands for it rings by itself.
# A note rings once under its key, held or not, and its key stays said.
def captain(
    seen: Seen,
    top: str | None,
    held: bool,
    beat: float | None,
    now: float,
    stale: bool = False,
    spikes: tuple[tuple[str, str], ...] = (),
    drafts: tuple[tuple[str, str], ...] = (),
    notes: tuple[tuple[str, str], ...] = (),
    planning: bool = False,
    talked: str = "",
) -> tuple[Seen, list[str]]:
    if now - seen.at > state.SLEEP_GAP:
        return replace(seen, at=now), []
    lines = []
    engine = state.alive(beat, now)
    shown = "" if seen.engine is False and engine else seen.top
    # A Linear error ends the captain's turn unasked, so its top rings once more when Linear reads clean.
    recovered = seen.recovered
    back = seen.stale and not stale
    if top and back and top != recovered:
        shown, recovered = "", top
    # A talked plan is never the top, so its captain is told once, and again for an outage after the plan moved on.
    if top == "" and talked and talked != recovered:
        lines += [ANSWERS] if back else []
        recovered = talked if back else ""
    if top == "":
        shown = ""
    elif top is not None and top != shown and not held:
        lines.append(PLANNING if planning else QUEUE)
        shown = top
    heard, drafted = seen.spikes, seen.drafts
    if top is not None:
        landed = drafts if held else tuple(d for d in drafts if talked and d[1] == DRAFT)
        lines += _fresh(heard, spikes, held) + _fresh(drafted, landed, True)
        heard, drafted = tuple(key for key, _ in spikes), tuple(key for key, _ in drafts)
    if seen.engine is not None and engine != seen.engine:
        lines.append(RUNNING if engine else STOPPED)
    kept = seen.stale if top is None else stale
    told = tuple(dict.fromkeys(key for key, _ in notes if key not in seen.notes))
    lines += [line for key, line in notes if key in told]
    return Seen(shown, engine, seen.seq, now, kept, recovered, heard, drafted, seen.notes + told), lines


def hand(seen: Seen, newest: int, now: float) -> tuple[Seen, list[str]]:
    if newest > seen.seq:
        return replace(seen, seq=newest, at=now), [MAIL]
    return replace(seen, at=now), []


def heard(rows: state.LocalState) -> float | None:
    try:
        body = rows.get(WATCHER)
    except Refusal:
        return None
    at = body.get("at") if isinstance(body, dict) else None
    return float(at) if isinstance(at, int | float) and not isinstance(at, bool) else None


# A captain or an engine just started has had no time to hear its first beat.
def deaf(read: fleet.Fleet | None, beat: float | None, now: float, since: float) -> bool:
    captain = fleet.captain(read.sessions) if read is not None and not read.note else None
    if captain is None or state.alive(beat, now):
        return False
    started = epoch(captain.started_at) if captain.started_at else now
    return now - max(started, since) > state.STALE_AFTER
