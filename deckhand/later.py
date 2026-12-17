from __future__ import annotations

from pathlib import Path

from deckhand import (
    answers,
    conversation,
    decisions,
    features,
    fleet,
    queue,
    review,
    signoff,
    status,
    watch,
)
from deckhand.decisions import Pin
from deckhand.records import iso
from deckhand.step import Refusal
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

ITEM = f"{fleet.LATER}item:"
PASTED = "<pasted_content"
# A bare Change on an approval waits for the person to say in chat what to change.
CHANGE = "Change"
HOLDS = (signoff.LATER, signoff.BACK, CHANGE)
PLANNED = (
    features.APPROVAL,
    "finding",
    review.CAP_DECISION,
)
# A finding or a review cap belongs to the planning item only when it is the feature's own; pin.key names it.
REVIEWED = ("finding", review.CAP_DECISION)


def held(rows: LocalState) -> frozenset[str]:
    return frozenset(key.removeprefix(ITEM) for key in rows.keyed(ITEM))


def _plain(args: list[str]) -> list[str]:
    found, skip = [], False
    for arg in args:
        if not skip and arg != "--json" and arg != "--team-key":
            found.append(arg)
        skip = arg == "--team-key"
    return found


# A dialog asked from a decide line belongs to that line's item, and one asked in a skill to the skill's item.
def about(kind: str, args: list[str], pin: Pin) -> str:
    found = status.read(answers.state_dir()) if kind != queue.PROMPT else None
    items = [i for i in found["items"] if i.get("state") == queue.ASKS] if found is not None else []
    line = ["decide", "context", *_plain(args)]
    named = [i for i in items if any(n.split() == line for n in i.get("next") or [])]
    if not named and kind in (signoff.KIND, signoff.IN_TUICR):
        named = [i for i in items if i.get("next") == [f"{queue.SIGNOFF_SKILL} {pin.key}"]]
    if not named and kind in PLANNED:
        planning = [i for i in items if i.get("next") == [queue.FEATURE_SKILL]]
        named = [i for i in planning if i.get("ref") == found.get("feature")] or planning[:1] if found else []
        named = [i for i in named if kind not in REVIEWED or i.get("ref") == pin.key]
    return named[0]["key"] if named else ""


def _hold(rows: LocalState, key: str, at: float) -> None:
    if key:
        rows.put(f"{ITEM}{key}", {"at": iso(int(at * 1000))})


def answered(found: answers.Answer | None, key: str) -> None:
    if found is not None and found.answer in HOLDS:
        with LocalState(default_path()) as rows:
            _hold(rows, key, found.at)


def _asked(state: Path) -> set[str]:
    try:
        paths = list((state / answers.ASKED).iterdir())
    except OSError:
        return set()
    return {nonce for path in paths for nonce in answers.bindings(path.name, state)}


# A dismissed dialog leaves its pending file bound and unanswered, so dropping the file counts it only once.
def _dismissed(state: Path) -> list[str]:
    pendings = list((state / decisions.PENDING).glob("*.json"))
    asked = _asked(state) if pendings else set()
    gone = []
    for path in (p for p in pendings if p.stem in asked):
        try:
            pending = decisions.load_pending(path.stem, state)
        except Refusal:
            path.unlink(missing_ok=True)
            continue
        if answers.find(pending.nonce, pending.question, state) is None:
            path.unlink(missing_ok=True)
            gone.append(pending.item)
    return gone


def dismissed(state: Path, now: float) -> None:
    try:
        keys = _dismissed(state)
        with LocalState(default_path()) as rows:
            for key in keys:
                _hold(rows, key, now)
    except (Refusal, OSError):
        return


def ended(rows: LocalState) -> None:
    rows.drop(watch.HOLD)
    conversation.turn(rows, True)


# A dismissal often ends the turn, so a message after it lifts it too; only a paste may open with a tag.
def lift(hook_input: dict) -> None:
    prompt = hook_input.get("prompt")
    typed = prompt.lstrip() if isinstance(prompt, str) else ""
    if not typed or (typed.startswith("<") and not typed.startswith(PASTED)):
        return
    try:
        _dismissed(answers.state_dir())
    except (Refusal, OSError):
        pass
    with LocalState(default_path()) as rows:
        conversation.turn(rows, False)
        for key in rows.keyed(ITEM):
            rows.drop(key)
