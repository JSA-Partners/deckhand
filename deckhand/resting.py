from __future__ import annotations

import json
import os

from deckhand import sandbox
from deckhand.records import epoch
from deckhand.store.state import HandRow

# The description in monitors/monitors.json, the one background task a hand at rest still runs.
WATCHER = "deckhand rows for this session"
# Rows Claude Code writes only inside a turn; a stamp-less turn, such as one a task notice opens, still writes them.
TURN_ROWS = frozenset({"user", "assistant", "attachment", "queue-operation"})
TAIL = 256 * 1024


def ended(row: HandRow) -> bool:
    if not row.turn_ended:
        return False
    return row.turn_started is None or epoch(row.turn_started) < epoch(row.turn_ended)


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


# A subagent or a background check outlives the turn that started it, and only the job file lists both.
def _alone(short: str | None) -> bool:
    if not short:
        return False
    try:
        job = json.loads((sandbox.claude_dir() / "jobs" / short / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    flight, fan = (job.get("inFlight"), job.get("fan") or []) if isinstance(job, dict) else (None, [])
    if not isinstance(flight, dict) or not isinstance(fan, list) or flight.get("queued") != 0:
        return False
    running = [
        t.get("label") if isinstance(t, dict) else None for t in fan if not isinstance(t, dict) or "doneAt" not in t
    ]
    return flight.get("tasks") == len(running) and all(label == WATCHER for label in running)


# Anything unreadable counts as a turn still open, so a hand at work is never taken for one at rest.
def resting(row: HandRow) -> bool:
    if not ended(row) or (row.resumed and epoch(row.resumed) >= epoch(row.turn_ended or "")):
        return False
    return closed(row) and _alone(row.short)
