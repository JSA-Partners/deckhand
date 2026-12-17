from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from typing import NamedTuple

from deckhand import answers, fleet, later, queue, stage, standing, status, watch
from deckhand.step import Refusal, own_ref, register
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

USAGE = "watch apply captain|hand blocks and prints one line per event"
POLL = 1.0


Rings = tuple[tuple[str, str], ...]


def _ring(item: dict, stuck: str) -> tuple[str, str]:
    next = item.get("next")
    attach = [line for line in next if isinstance(line, str)] if isinstance(next, list) else []
    return item["key"], " ".join([stuck + ":", *attach]) if attach else stuck


# A spike's prompt or stall is queued under the spike's key, which its session's name carries.
def _spikes(read: dict) -> Rings:
    hands = read.get("hands")
    named = [(h.get("name"), h.get("ref")) for h in hands if isinstance(h, dict)] if isinstance(hands, list) else []
    keys = {ref for name, ref in named if isinstance(ref, str) and name == fleet.spike_name(ref)}
    found = []
    for item in read.get("items") or []:
        if item["kind"] == queue.SPIKE:
            found.append((item["key"], watch.SPIKE))
        elif item["ref"] in keys:
            found.append(_ring(item, watch.STUCK))
    return tuple(found)


# A draft rings under its story and save time, so a redraft rings again; a draft hand's ask rings under its item.
def _drafts(read: dict) -> Rings:
    stories = [s for s in read.get("stories") or [] if isinstance(s, dict)]
    found = [(f"{s['ref']}@{s['draft']}", watch.DRAFT) for s in stories if isinstance(s.get("draft"), str)]
    drafting = {s["ref"] for s in stories if (s.get("stage") or {}).get("name") == stage.DRAFTING}
    found += [_ring(item, watch.DRAFT_STUCK) for item in read.get("items") or [] if item["ref"] in drafting]
    return tuple(found)


# The top rings again when its lines change, so a planning item whose draft lands wakes an unheld captain.
# The captain's own planning also rings when a hand stops, since what it waited on may now be its work.
def _state(item: dict | None, stops: int) -> str:
    if item is None:
        return ""
    return json.dumps([item["key"], item.get("lines", []), *([stops] if _planning(item) else [])])


# A launch past its grace reads as not alive, so a stop is a hand whose state left the live ones.
def _live(read: dict) -> frozenset[str]:
    return frozenset(standing.text(h, "name") for h in standing.dicts(read, "hands") if h.get("state") in fleet.LIVE)


def _planning(item: dict | None) -> bool:
    return item is not None and item.get("state") == queue.PLANNING


def _said(rows: LocalState) -> tuple[str, ...]:
    body = rows.get(watch.SAID)
    keys = body.get("keys") if isinstance(body, dict) else None
    return tuple(key for key in keys if isinstance(key, str)) if isinstance(keys, list) else ()


class Facts(NamedTuple):
    top: str | None
    hold: dict | None
    beat: float | None
    stale: bool
    spikes: Rings
    drafts: Rings
    notes: Rings
    planning: bool
    live: frozenset[str]
    stops: int
    talked: str = ""


def _captain_facts(rows: LocalState, before: Facts | None = None) -> Facts:
    read, top, spikes, drafts, notes = status.read(answers.state_dir()), None, (), (), ()
    plans = [i for i in (read or {}).get("items") or [] if i.get("talked") is True]
    talked = json.dumps([[i["key"], i.get("lines", [])] for i in plans]) if plans else ""
    planning, live, stops = False, before.live if before else frozenset(), before.stops if before else 0
    if read is not None:
        live = _live(read)
        stops += len(before.live - live) if before else 0
        found = standing.asked(read.get("items") or [], later.held(rows))
        top, planning = _state(found, stops), _planning(found)
        spikes, drafts, notes = _spikes(read), _drafts(read), watch.notes(read)
    beat = rows.heartbeat()
    stale = read is not None and bool(read.get("stale_since"))
    hold, at = rows.get(watch.HOLD), beat[1] if beat else None
    return Facts(top, hold, at, stale, spikes, drafts, notes, planning, live, stops, talked)


def _newest(rows: LocalState, hand: str) -> int:
    return max((m.seq for m in rows.pending(hand) if m.delivered is None), default=0)


# A beat that fails is retried on the next poll; the engine shows a watcher that stays silent.
def _beat(rows: LocalState, now: float) -> float:
    try:
        rows.put(watch.WATCHER, {"at": now})
    except Refusal:
        return float("-inf")
    return now


def _say(lines: list[str]) -> None:
    for line in lines:
        print(line, flush=True)


@register("watch")
class Watch:
    def __init__(self, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time) -> None:
        self._sleep = sleep
        self._clock = clock

    def context(self, args: list[str]) -> None:
        print(json.dumps({"usage": USAGE}, indent=2) if "--json" in args else USAGE)

    def apply(self, args: list[str]) -> None:
        if args == ["captain"]:
            self._captain()
        elif args == ["hand"]:
            self._hand(own_ref())
        else:
            raise Refusal(USAGE)

    def _captain(self) -> None:
        with LocalState(default_path()) as rows:
            rows.changed()
            facts = _captain_facts(rows)
            keys = tuple(key for key, _ in facts.spikes), tuple(key for key, _ in facts.drafts)
            seen = watch.Seen(facts.top or "", None, 0, self._clock(), facts.stale, spikes=keys[0], drafts=keys[1])
            seen = replace(seen, notes=_said(rows))
            beaten = _beat(rows, self._clock())
            while True:
                self._sleep(POLL)
                if self._clock() - beaten >= watch.BEAT_EVERY:
                    beaten = _beat(rows, self._clock())
                if rows.changed():
                    facts = _captain_facts(rows, facts)
                before = seen.notes
                held = watch.holding(facts.hold, self._clock())
                rings = (facts.stale, facts.spikes, facts.drafts, facts.notes, facts.planning, facts.talked)
                seen, lines = watch.captain(seen, facts.top, held, facts.beat, self._clock(), *rings)
                if seen.notes != before:
                    rows.put(watch.SAID, {"keys": list(seen.notes)})
                _say(lines)

    def _hand(self, ref: str) -> None:
        if not ref:
            while True:
                self._sleep(POLL)
        name = fleet.session_of(ref)
        with LocalState(default_path()) as rows:
            seen, newest = watch.Seen("", None, 0, self._clock()), 0
            while True:
                self._sleep(POLL)
                if rows.changed():
                    newest = _newest(rows, name)
                seen, lines = watch.hand(seen, newest, self._clock())
                _say(lines)
