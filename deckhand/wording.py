from __future__ import annotations

import re
from typing import TYPE_CHECKING

from deckhand import (
    asks,
    chores,
    close,
    crew,
    deadline,
    places,
    queue,
    review,
    screen,
    signoff,
    stalls,
    timebox,
)

if TYPE_CHECKING:
    from deckhand.decisions import Pin

QUESTION_LIMIT = 80
_MARKUP = re.compile(r"[`|\\*]+")
_SPACE = re.compile(r"\s+")
CAP_NEXT = {"plan": "the build", "branch": "sign-off", "feature": "approval"}
STOP_WORDS = frozenset({"a", "an", "the", "of", "on", "in", "for", "to", "and", "or", "with"})
_TRAILING = ",;:.-/"


def plain(text: str) -> str:
    return _SPACE.sub(" ", _MARKUP.sub("", text)).strip().rstrip("?.!:;, ")


# A name too long for its line keeps the whole words that fit, with no marker and no dangling stop word.
def fit(name: str, room: int) -> str:
    words, kept = name.split(), []
    for word in words:
        if len(" ".join([*kept, word])) > room:
            break
        kept.append(word)
    if len(kept) == len(words):
        return " ".join(kept)
    while kept and (kept[-1].casefold() in STOP_WORDS or not kept[-1].rstrip(_TRAILING)):
        kept.pop()
    if kept:
        kept[-1] = kept[-1].rstrip(_TRAILING)
    return " ".join(kept)


# A name with no whole word that fits gives way to a plain word, so the line stays single-spaced.
def _fits(template: str, value: str, empty: str = "this") -> str:
    room = QUESTION_LIMIT - len(template.format(""))
    return template.format(fit(plain(value), room) or empty)


SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[^a-z\s])")
BRIEF = 160


def count(n: int, thing: str) -> str:
    return f"{n} {thing}{'' if n == 1 else 's'}"


# The first sentence stands for the text, and the dots say that more of it was left out.
def brief(text: str) -> str:
    said = " ".join(text.split())
    first = SENTENCE.split(said, maxsplit=1)[0]
    kept = first if len(first) <= BRIEF else fit(first, BRIEF) or first[:BRIEF]
    return said if kept == said else f"{kept.rstrip('.')} ..."


# The person types no command, so the line says what to ask for, and more() gives the captain the command.
def left_out(counted: list[tuple[int, str]], cut: int) -> list[str]:
    parts = [count(n, thing) for n, thing in counted if n > 0]
    parts += [f"the rest of {count(cut, 'line')} cut short above"] if cut else []
    said = " and ".join(filter(None, [", ".join(parts[:-1]), *parts[-1:]]))
    return [f"Left out here: {said}. Ask to see them."] if parts else []


def more(kind: str, pin: Pin) -> dict[str, str]:
    if kind in (signoff.KIND, signoff.SECOND, signoff.IN_TUICR):
        return {"if_asked_for_more": f"deckhand signoff context {pin.key} --screen 1, or --screen 3 for the findings"}
    if kind == "feature-approval":
        return {"if_asked_for_more": f"deckhand plan context approval --project {pin.subject}"}
    return {}


def _lowered(title: str) -> str:
    first, _, rest = title.partition(" ")
    kept = (len(first) > 1 and first.isupper()) or any(c.isdigit() or c == "." for c in first)
    return title if kept or not first else f"{first[0].lower()}{first[1:]}{' ' if rest else ''}{rest}"


def where(item: dict) -> str:
    path, line = str(item.get("path") or ""), item.get("line")
    if path == "plan":
        return f"the plan, line {line}" if line else "the plan"
    if path == "change":
        return "the change"
    label, path = places.shown(path)
    place = f"{path}:{line}" if line else path
    repo = str(item.get("repo") or label)
    return f"{repo} {place}" if repo else place


def _short(place: str) -> str:
    repo, _, path = place.rpartition(" ") if " " in place else ("", "", place)
    kept = "/".join(path.split("/")[-2:])
    return f"{repo} {kept}" if repo else kept


# The title yields first, then the path keeps its last two parts, then the title goes, then the place.
def _finding(pin: Pin) -> str:
    title = _lowered(plain(pin.name)) or "the finding"
    short = _short(pin.detail)
    tries = [(title, pin.detail), (title, short), ("the finding", short), ("the finding", "")]
    for name, place in tries:
        template = f"Fix {{}} in {place}?" if place else "Fix {}?"
        named = fit(name, QUESTION_LIMIT - len(template.format("")))
        if named:
            return template.format(named)
    return "Fix the finding?"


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
    return f"Approve {fit(plain(pin.key), room) or 'the feature'}{tail}"


def _cap(pin: Pin) -> str:
    stage = "feature" if pin.stage == "feature" else review.cap_prefix(pin.subject).rpartition(":")[2]
    rounds = f"{review.CAP} review rounds left a P1 open on {{}}"
    return _fits(f"{rounds}: go on to {CAP_NEXT.get(stage, 'the build')}?", pin.key)


def _hand(pin: Pin) -> str:
    asked = fit(plain(pin.name), QUESTION_LIMIT - len(f"{pin.key} asks: ?"))
    return f"{pin.key} asks: {asked}?" if asked else _fits("{} asks a question?", pin.key, "A hand")


def _story_or_spike(story: str, spike: str, pin: Pin) -> str:
    return _fits(story, pin.key) if pin.key else _fits(spike, pin.name)


def question(kind: str, pin: Pin) -> str:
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
    return _fits(LINES[kind], pin.key)


LINES = {
    signoff.KIND: "Sign off {}?",
    signoff.SECOND: "Second sign-off on {}?",
    signoff.IN_TUICR: "Finished reviewing {} in tuicr?",
    asks.EDIT: "Made the Claude Code config change {} asks for?",
    crew.JOIN: "Join {} and start its unassigned stories?",
    deadline.KIND: "{} is past its budget: cut or reshape its open stories?",
    close.KIND: "Read the close report of {}?",
}


# A sign-off's chat names its story in the reminder's first line, so the label is not repeated.
def chat(kind: str, pin: Pin) -> list[str]:
    signing = kind in (signoff.KIND, signoff.SECOND, signoff.IN_TUICR)
    named = screen.kept([pin.label]) if pin.label and pin.label not in (pin.key, pin.name) and not signing else []
    said = ["You said in chat:", *pin.words.splitlines()] if pin.words else []
    return [*named, *pin.chat, *said]
