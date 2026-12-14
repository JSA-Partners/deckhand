from __future__ import annotations

import time

from deckhand import brief, fleet, gaps, idle, queue
from deckhand.records import Record, epoch
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

RETRYING = "retrying"
LIKELY = "likely the network or the API"
STOP_ERROR = "stop-error:"
PROMPTS = ("PermissionRequest", "Notification")
# A request's gap lands as its prompt shows, and the fleet read sees the block up to one read later.
SLACK = 30.0


# A blocked hand with no wait is on a prompt only when a prompt's gap landed since the block began.
def prompt_gap(session: fleet.Session, records: list[Record]) -> Record | None:
    gap = gaps.latest(records)
    if gap is None or session.waiting_for == fleet.PERMISSION:
        return gap
    if session.state != fleet.BLOCKED or session.waiting_for or gap.data.get("event") not in PROMPTS:
        return None
    since = session.since or session.started_at
    return gap if since and epoch(gap.at) >= epoch(since) - SLACK else None


def gap_line(gap: Record) -> str:
    tool, command = gap.data.get("tool"), gap.data.get("command")
    return f"{tool}: {command}" if tool else str(gap.data.get("reason") or "")


def error(name: str, since: str) -> str:
    with LocalState(default_path()) as rows:
        held = rows.get(f"{STOP_ERROR}{name}") or {}
    at, found = held.get("at"), held.get("error")
    if not isinstance(at, str) or not isinstance(found, str) or not since:
        return ""
    return found if epoch(at) >= epoch(since) - idle.WORKING_IDLE_AFTER else ""


def reason(session: fleet.Session) -> str:
    found = error(session.name, session.since or session.started_at)
    return f"{RETRYING}, {LIKELY}" + (f" ({found})" if found else "")


# A hand retrying on its own is left alone for the window a working hand gets before it counts as idle.
def items(story: dict, session: fleet.Session, rank: int, now: float | None = None) -> list[queue.Item]:
    if not fleet.retrying(session) or not session.since:
        return []
    held = (time.time() if now is None else now) - epoch(session.since)
    if held <= idle.WORKING_IDLE_AFTER:
        return []
    lines = [f"{session.name} is {reason(session)}, for {brief.age(held)}", f"claude attach {session.id}"]
    return [queue.story_item(RETRYING, rank, story, session.since, lines, [])]
