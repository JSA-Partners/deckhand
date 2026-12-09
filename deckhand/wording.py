from __future__ import annotations

import re
from typing import TYPE_CHECKING

from deckhand import asks, chores, clock, close, crew, deadline, queue, review, signoff, stalls, timebox

if TYPE_CHECKING:
    from deckhand.decisions import Pin

QUESTION_LIMIT = 80
ITEM = "decision-item"
_MARKUP = re.compile(r"[`|\\*]+")
_SPACE = re.compile(r"\s+")
CAP_NEXT = {"plan": "the build", "branch": "sign-off", "feature": "approval"}


def plain(text: str) -> str:
    return _SPACE.sub(" ", _MARKUP.sub("", text)).strip().rstrip("?.!:;, ")


# A name too long for its line keeps the words that fit, with no marker, so the line still reads as a question.
def fit(name: str, room: int) -> str:
    words, kept = name.split(), ""
    for word in words:
        longer = f"{kept} {word}" if kept else word
        if len(longer) > room:
            break
        kept = longer
    return kept or (words[0][: max(room, 0)] if words else "")


def _fits(template: str, value: str) -> str:
    room = QUESTION_LIMIT - len(template.format(""))
    return template.format(fit(plain(value), room))


def where(item: dict) -> str:
    path, line = str(item.get("path") or ""), item.get("line")
    if path == "plan":
        return f"the plan, line {line}" if line else "the plan"
    place = f"{path}:{line}" if line else path
    repo = str(item.get("repo") or "")
    return f"{repo} {place}" if repo else place


def _short(place: str) -> str:
    repo, _, path = place.rpartition(" ") if " " in place else ("", "", place)
    kept = "/".join(path.split("/")[-2:])
    return f"{repo} {kept}" if repo else kept


def _finding(pin: Pin) -> str:
    title = plain(pin.name) or "the finding"
    for place in (pin.detail, _short(pin.detail)):
        template = f"Fix {{}} in {place}?" if place else "Fix {}?"
        room = QUESTION_LIMIT - len(template.format(""))
        first = title.split()[0]
        if len(first) <= room:
            return template.format(fit(title, room))
    return template.format(fit(title, room))


def stories_line(count: int, repos: list[str]) -> str:
    stories = "1 story" if count == 1 else f"{count} stories"
    if not repos:
        return stories
    if len(repos) == 1:
        return f"{stories} in {repos[0]}"
    if len(repos) > 3:
        return f"{stories} across {len(repos)} repositories"
    return f"{stories} across {', '.join(repos[:-1])} and {repos[-1]}"


def _approval(pin: Pin) -> str:
    tail = f": {pin.detail}?" if pin.detail else "?"
    room = QUESTION_LIMIT - len(f"Approve {tail}")
    return f"Approve {fit(plain(pin.key), room)}{tail}"


def _cap(pin: Pin) -> str:
    stage = "feature" if pin.stage == "feature" else review.cap_prefix(pin.subject).rpartition(":")[2]
    return _fits(f"Three review rounds left a P1 open on {{}}: go on to {CAP_NEXT.get(stage, 'the build')}?", pin.key)


def _hand(pin: Pin) -> str:
    asked = plain(pin.name) + "?"
    return f"{pin.key} asks: {asked}"


def _story_or_spike(story: str, spike: str, pin: Pin) -> str:
    return _fits(story, pin.key) if pin.key else _fits(spike, pin.name)


def question(kind: str, pin: Pin) -> str:
    if kind == ITEM:
        return _fits("{}?", pin.name)
    if kind == "finding":
        return _finding(pin)
    if kind == "feature-approval":
        return _approval(pin)
    if kind == review.CAP_DECISION:
        return _cap(pin)
    if kind == asks.ANSWER:
        return _hand(pin)
    if kind == signoff.KIND and pin.options == [signoff.NOT_YET, signoff.BACK]:
        return _fits("Hold {} for a change from its hand?", pin.key)
    if kind == chores.AFTER:
        return _fits(f"Is after-merge item {pin.subject.rpartition(':')[2]} of {{}} done?", pin.key)
    if kind == stalls.STALLED:
        story = "Restart the hand of {}, which has written nothing since it started?"
        return _story_or_spike(story, "Restart the {} spike, which has written nothing since it started?", pin)
    if kind == queue.PROMPT:
        story = "Answered the permission prompt in the session of {}?"
        return _story_or_spike(story, "Answered the permission prompt of the {} spike?", pin)
    if kind == deadline.KIND and pin.options == deadline.OPTIONS_EARLY:
        return _fits("Cut or reshape the open stories of {}?", pin.key)
    if kind == timebox.KIND:
        return _fits("Give the {} spike another box?", pin.name)
    if kind == close.OFFER:
        return _fits("Make a check for {}, seen in two features?", pin.name)
    return _fits(LINES[kind], pin.key)


LINES = {
    "lean": "Prove the algorithm of {} in Lean?",
    signoff.KIND: "Sign off {}?",
    signoff.SECOND: "Second sign-off on {}?",
    signoff.IN_TUICR: "Finished reviewing {} in tuicr?",
    asks.EDIT: "Made the Claude Code config change {} asks for?",
    crew.JOIN: "Join {} and start its unassigned stories?",
    clock.BUDGET: "Give {} one week or two?",
    deadline.KIND: "{} is past its budget: cut or reshape its open stories?",
    close.KIND: "Read the close report of {}?",
}


def chat(kind: str, pin: Pin) -> list[str]:
    named = [pin.label] if pin.label and pin.label not in (pin.key, pin.name) else []
    return [*named, *pin.chat]
