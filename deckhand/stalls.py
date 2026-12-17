from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

from deckhand import asks, chores, features, fleet, queue, sandbox
from deckhand.records import Record

if TYPE_CHECKING:
    from deckhand.decisions import Pin
    from deckhand.store.state import HandRow

STALLED, UNREAD = "stalled", "unread"
ANSWER_FILE = "ANSWER.md"
RESTART, LEAVE = "Restart", "Leave it stopped"
STUCK = "its hand never started its first turn and is still listed working though the engine stopped it"


def waiting(story: dict, records: list[Record], second: bool, approved: queue.Approved = None) -> bool:
    found = queue.for_person(story, records, 2, approved=approved)
    asked = [i for i in found if i.state == queue.ASKS] or asks.open_proposals(records)
    if second or asked or (asks.telling(records) is not None and not features.done(story)):
        return True
    return asks.wake_due(records, story["id"], queue.merged_at(story)) is not None


def stalled(
    story: dict,
    records: list[Record],
    session: fleet.Session | None,
    launch: str,
    second: bool = False,
    idle: bool = False,
    approved: queue.Approved = None,
) -> bool:
    start = queue.last_start(records, launch)
    if start is None or (session is not None and fleet.alive(session) and not idle):
        return False
    return not waiting(story, records, second, approved) and not chores.finished(story, records, start)


def _new_since_start(records: list[Record], launch: str) -> bool:
    start = queue.last_start(records, launch)
    quiet = (asks.HAND_START, *asks.QUIET)
    return start is not None and any(r.at > start.at and r.kind not in quiet for r in records)


def auto_restart(records: list[Record], launch: str, restarts: int | None) -> bool:
    return restarts == 0 or _new_since_start(records, launch)


# One restart by the captain, until the hand records work again; past it the person is asked, so nothing loops.
def captain_restarted(records: list[Record]) -> bool:
    said = max((r.at for r in records if r.kind == asks.REPLIED), default=None)
    no_work = (asks.HAND_START, asks.WAKE, asks.REPLIED, asks.UNBLOCKED, *asks.QUIET)
    return said is not None and not any(r.at > said and r.kind not in no_work for r in records)


def stall_answer(records: list[Record], launch: str) -> str | None:
    start = queue.last_start(records, launch)
    if start is None:
        return None
    found = [r for r in records if r.kind == STALLED and r.version == start.at]
    return str(found[-1].data.get("answer")) if found else None


def items(
    story: dict,
    records: list[Record],
    session: fleet.Session | None,
    rank: int,
    launch: str,
    second: bool,
    restarts: int | None,
    idle: bool = False,
    failures: int = 0,
    approved: queue.Approved = None,
) -> list[queue.Item]:
    from deckhand import turns

    if features.done(story) or not stalled(story, records, session, launch, second, idle, approved):
        return []
    stuck = session is not None and not session.turned and session.state == fleet.WORKING
    restarting = restarts == 0 if stuck else auto_restart(records, launch, restarts)
    if restarting or (idle and turns.failed_turn(failures)):
        return []
    start = queue.last_start(records, launch)
    if start is None or stall_answer(records, launch) is not None:
        return []
    state = "idle" if idle else session.state if session is not None else "gone"
    lines = [f"its hand is {state}, and no record is new since it last started"]
    ref = story["identifier"]
    next = [f"decide context {STALLED} {ref}"]
    if stuck:
        return [queue.story_item(STALLED, rank, story, start.at, [STUCK], next)]
    if not captain_restarted(records):
        next = [f"ask apply {ref} --say --file {ANSWER_FILE}"]
        item = queue.story_item(STALLED, rank, story, start.at, [*lines, RESTART_IT], next)
        return [replace(item, state=queue.PLANNING)]
    return [queue.story_item(STALLED, rank, story, start.at, [*lines, "the captain's restart changed nothing"], next)]


RESTART_IT = "restart it by telling it how to go on, then tell the person in one sentence"
SAYS = "{ref}'s hand says: {text}"
ANSWER_IT = (
    "add the story with blocks naming {ref}, or send the hand on with your answer;"
    " ask the person first only for a product choice or a change to the approved Contract"
)


UNREAD_LINE = "cannot read Claude Code's job file for {}, so what it left running is unknown"
FREED = "its turn is over, so its slot was freed for the story it waits on"
KEPT = "its slot stays taken, so the story it waits on may never start; claude attach {} shows what it does"
TELL = "tell the person once, in one sentence: Claude Code may have changed the file"


# A waiting hand with an unread job file may hold the slot its blocker needs, and nothing else would say so.
def unread(story: dict, session: fleet.Session) -> queue.Item:
    lines = [UNREAD_LINE.format(session.name), FREED if session.resting else KEPT.format(session.id), TELL]
    return replace(queue.story_item(UNREAD, queue.WORDS_RANK, story, "", lines, []), state=queue.PLANNING)


# What a hand told the captain is the captain's own work, never a question for the person.
def told(story: dict, records: list[Record], rank: int) -> list[queue.Item]:
    said, ref = asks.telling(records), story["identifier"]
    if said is None or said.at < queue.merged_at(story):
        return []
    lines = [SAYS.format(ref=ref, text=said.data.get("text", "")), ANSWER_IT.format(ref=ref)]
    next = ["stories context", f"ask apply {ref} --say --file {ANSWER_FILE}"]
    return [replace(queue.story_item(asks.SAID, rank, story, said.at, lines, next), state=queue.PLANNING)]


def last_said(session_id: str) -> str:
    said = ""
    if not session_id:
        return said
    for path in (sandbox.claude_dir() / "projects").glob(f"*/{session_id}.jsonl"):
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    said = _assistant_text(line) or said
        except OSError:
            continue
    return said.strip()


def _assistant_text(line: str) -> str:
    try:
        row = json.loads(line)
    except ValueError:
        return ""
    if not isinstance(row, dict) or row.get("type") != "assistant":
        return ""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return ""
    return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")


def spike_version(row: HandRow) -> str:
    return f"{row.short or ''}:{row.restarts}"


def spike_pin(key: str, row: HandRow, asked: str, name: str) -> Pin:
    from deckhand.decisions import Pin

    said = last_said(row.session or "")
    chat = [*([f"spike question: {asked}"] if asked else []), *([f"its last message: {said}"] if said else [])]
    version = spike_version(row)
    return Pin(key, version, [], label=f"{name} spike", name=name, chat=chat)
