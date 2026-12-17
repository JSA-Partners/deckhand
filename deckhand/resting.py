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
PENDING = ("pendingBackgroundAgentCount", "pendingWorkflowCount")
UNREAD_AFTER = 600.0


def ended(row: HandRow) -> bool:
    if not row.turn_ended:
        return False
    return row.turn_started is None or epoch(row.turn_started) < epoch(row.turn_ended)


# The transcript's last turn row is before its last turn end only once the turn is over.
def closed(row: HandRow) -> bool:
    return _turn_end(row) is not None


def _turn_end(row: HandRow) -> dict | None:
    found = None
    if row.session:
        for path in (sandbox.claude_dir() / "projects").glob(f"*/{row.session}.jsonl"):
            found = _last_end(path)
    return found


def _last_end(path: os.PathLike) -> dict | None:
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, handle.seek(0, os.SEEK_END) - TAIL))
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    end = None
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        kind = entry.get("type") if isinstance(entry, dict) else None
        if kind == "system" and entry.get("subtype") == "turn_duration":
            end = entry
        elif kind in TURN_ROWS:
            end = None
    return end


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# A subagent or a background check outlives the turn that started it, and only the job file lists both.
# None when the file is gone or has another shape.
def _alone(short: str | None) -> bool | None:
    try:
        job = json.loads((sandbox.claude_dir() / "jobs" / (short or "") / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    flight, fan = (job.get("inFlight"), job.get("fan")) if isinstance(job, dict) else (None, None)
    if not isinstance(flight, dict) or not _count(flight.get("tasks")) or not _count(flight.get("queued")):
        return None
    fan = [] if fan is None and not flight["tasks"] else fan
    if not isinstance(fan, list) or not all(isinstance(task, dict) and "label" in task for task in fan):
        return None
    running = [task["label"] for task in fan if "doneAt" not in task]
    return not flight["queued"] and flight["tasks"] == len(running) and all(label == WATCHER for label in running)


# Whether the turn is over with nothing it started still running, and whether its job file went unread too long.
# The turn end counts the subagents left running too, so past the wait only a background command could be missed.
def rest(row: HandRow, now: float) -> tuple[bool, bool]:
    if not ended(row) or (row.resumed and epoch(row.resumed) >= epoch(row.turn_ended or "")):
        return False, False
    alone = _alone(row.short)
    if alone is not None:
        return alone and closed(row), False
    if now - epoch(row.turn_ended or "") <= UNREAD_AFTER:
        return False, False
    end = _turn_end(row)
    return end is not None and not any(end.get(key) for key in PENDING), True
