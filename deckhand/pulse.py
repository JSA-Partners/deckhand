from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from deckhand import brief, budget, decisions, engine, gaps, learning, standing, status
from deckhand.step import Refusal
from deckhand.store.cache import SharedCache
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState, alive
from deckhand.transcripts import redact

DB = "deckhand.db"
ITEMS = 8
GAPS = 5
QUOTE = 160
DAY = 86400.0


def _ago(at: object, now: float) -> str:
    stamp = standing.timestamp(at) if isinstance(at, str) else None
    return brief.age(max(0.0, now - stamp)) if stamp is not None else "unknown"


def _engine(state: Path, now: float) -> list[str]:
    with LocalState(state / DB) as rows:
        beat = rows.heartbeat()
    if beat is None:
        return ["engine: not running"]
    pid, at = beat
    if not alive(at, now):
        return [f"engine: not running; last beat {brief.age(max(0.0, now - at))} ago"]
    try:
        started = (state / engine.LOCK).stat().st_mtime
    except OSError:
        return [f"engine: running (pid {pid})"]
    return [f"engine: running for {brief.age(max(0.0, now - started))} (pid {pid})"]


def _waiting(state: Path, now: float) -> list[str]:
    found = status.read(state)
    if found is None:
        return ["waiting: no snapshot"]
    items = sorted(found["items"], key=lambda item: standing.timestamp(item.get("since") or "") or now)
    out = [f"waiting: {len(items)} item{'s' if len(items) != 1 else ''}, oldest first" if items else "waiting: nothing"]
    for item in items[:ITEMS]:
        words = " ".join(part for part in (item["kind"], item["ref"], item.get("title") or "") if part)
        out.append(f"  {words}, {_ago(item.get('since'), now)}")
    if len(items) > ITEMS:
        out.append(f"  and {len(items) - ITEMS} more")
    if found.get("stale_since"):
        out.append(
            f"snapshot: stale for {_ago(found['stale_since'], now)}: {found.get('stale_why') or 'no reason kept'}"
        )
    return out


def _hands(state: Path, now: float) -> list[str]:
    with LocalState(state / DB) as rows:
        held = rows.hands()
    out = []
    for name, row in held.items():
        words = []
        if row.restarts:
            words.append(f"restarted {row.restarts} time{'s' if row.restarts != 1 else ''}")
        if row.turn_failures:
            words.append(f"{row.turn_failures} failed turn{'s' if row.turn_failures != 1 else ''}")
        if words:
            out.append(f"hands: {name} {', '.join(words)}")
    return out


def _linear(state: Path, now: float) -> list[str]:
    with LocalState(state / DB) as rows:
        said = budget.phrase(budget.held(rows, now), now)
    held = SharedCache(state / DB).waiting()
    out = [f"linear: {said}"] if said else []
    return out + ([f"held writes: {held} Linear has not taken"] if held else [])


def _gaps(state: Path, now: float, hours: float) -> list[str]:
    store = LocalRecords(state / DB)
    cutoff = now - hours * 3600
    found = [
        r
        for issue in store.recorded(gaps.KIND)
        for r in store.records(issue)
        if r.kind == gaps.KIND and (standing.timestamp(r.at) or 0.0) >= cutoff
    ]
    if not found:
        return []
    found.sort(key=lambda r: r.at, reverse=True)
    out = [f"permission gaps: {len(found)} in the last {hours:g}h"]
    for r in found[:GAPS]:
        reason = f" ({r.data.get('reason')})" if r.data.get("reason") else ""
        out.append(redact(f"  {r.data.get('tool')}: {r.data.get('command')}{reason}")[:QUOTE])
    return out


def _queue(state: Path, now: float, hours: float) -> list[str]:
    store = LocalRecords(state / DB)
    cutoff = now - hours * 3600
    waits: dict[str, list[float]] = defaultdict(list)
    unrecorded: dict[str, int] = defaultdict(int)
    for issue in store.recorded(learning.QUEUE_TIME):
        for r in store.records(issue):
            shown, answered = (standing.timestamp(str(r.data.get(key) or "")) for key in ("shown", "answered"))
            if r.kind != learning.QUEUE_TIME or shown is None or answered is None or shown < cutoff:
                continue
            kind = str(r.data.get("kind") or "unknown")
            waits[kind].append(answered - shown)
            unrecorded[kind] += 0 if r.data.get("recorded") else 1
    out = []
    for kind, found in sorted(waits.items()):
        found.sort()
        ninetieth = found[math.ceil(0.9 * len(found)) - 1]
        out.append(
            f"queue: {kind} {len(found)} answered, median {brief.age(statistics.median(found))}, "
            f"90th percentile {brief.age(ninetieth)}, {unrecorded[kind]} with no record"
        )
    folder = state / decisions.PENDING
    stale = [(p.name, now - p.stat().st_mtime) for p in sorted(folder.glob("*.json")) if p.is_file()]
    return out + [f"queue: shown, never answered: {name}, {brief.age(age)}" for name, age in stale if age > DAY]


def _stderr(state: Path, now: float, hours: float) -> list[str]:
    file = state / engine.STDERR
    try:
        if file.stat().st_mtime < now - hours * 3600:
            return []
        kept = [line for line in file.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
    except OSError:
        return []
    return [f"engine stderr: {redact(kept[-1].strip())[:QUOTE]}"] if kept else []


def _section(name: str, read: Callable[[], list[str]]) -> list[str]:
    try:
        return read()
    except Refusal as refusal:
        return [f"{name}: could not be read: {refusal.rule}"]
    except Exception as problem:
        return [f"{name}: could not be read: {type(problem).__name__}"]


def lines(state: Path, now: float, hours: float) -> list[str]:
    if not (state / DB).exists():
        return [f"state: no {DB} in {state}; deckhand has not run here"]
    return [
        *_section("engine", lambda: _engine(state, now)),
        *_section("waiting", lambda: _waiting(state, now)),
        *_section("hands", lambda: _hands(state, now)),
        *_section("linear", lambda: _linear(state, now)),
        *_section("queue", lambda: _queue(state, now, hours)),
        *_section("permission gaps", lambda: _gaps(state, now, hours)),
        *_section("engine stderr", lambda: _stderr(state, now, hours)),
    ]
