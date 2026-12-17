from __future__ import annotations

from collections.abc import Callable

from deckhand import answers, features, fleet, launch, spikes, stalls, timebox
from deckhand.decisions import Pin
from deckhand.records import Record
from deckhand.screen import act
from deckhand.step import Refusal
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.state import LocalState


def box_pin(store: Store, feature: features.Feature, key: str) -> Pin:
    timebox.unanswered(store, feature, key)
    body = timebox.held().get(key)
    if body is None:
        raise Refusal(f"no time box is recorded for spike {key}")
    if body.get("stopped"):
        raise Refusal(f"spike {key} is already stopped")
    state = answers.state_dir()
    asked = spikes.asked(state, key)
    name = spikes.name(state, key)
    return Pin(key, f"{key}:{body['boxes']}", [], label=f"{name} spike", name=name, chat=[asked] if asked else [])


# A Notification names no tool, so its own message says what the prompt asks.
def _gap_line(tool: object, command: object, reason: object) -> str:
    if not tool:
        return str(reason or "")
    return f"{tool}: {command}" if command else str(tool)


def prompt_pin(
    short: str,
    usage: str,
    story_gap: Callable[[str], Record | None],
    attach: Callable[[str], str] = "claude attach {}".format,
) -> Pin:
    with LocalState(default_path()) as rows:
        hand = next((row for row in rows.hands().values() if row.short == short), None)
        spiked = hand is not None and hand.kind == launch.SPIKE
        held = (rows.get(f"spike-gap:{hand.ref}") or [{}])[-1] if hand is not None and spiked else {}
    if hand is None:
        raise Refusal(f"no hand runs as session {short}; {usage}")
    found = held if spiked else (story_gap(hand.ref) or Record("", "", "", "", {})).data
    asked = _gap_line(found.get("tool"), found.get("command"), found.get("reason"))
    chat = [*([asked] if asked else []), *act([attach(short)])]
    shown = {"name": spikes.name(answers.state_dir(), hand.ref)} if spiked else {"key": hand.ref}
    return Pin(hand.name, short, [], "", hand.ref, [hand.ref], chat=chat, **shown)


def stalled_spike(key: str) -> Pin:
    with LocalState(default_path()) as rows:
        row = rows.hands().get(fleet.spike_name(key))
    if row is None:
        raise Refusal(f"no hand runs spike {key}")
    state = answers.state_dir()
    return stalls.spike_pin(key, row, spikes.asked(state, key), spikes.name(state, key))
