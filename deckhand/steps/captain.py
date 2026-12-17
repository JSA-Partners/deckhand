from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import time
from collections.abc import Callable

from deckhand import (
    answers,
    board,
    brief,
    chat,
    close,
    config,
    conversation,
    fleet,
    frame,
    git,
    later,
    launch,
    queue,
    signoff,
    stalls,
    standing,
    status,
    terminal,
    watch,
)
from deckhand.step import Refusal, register
from deckhand.steps import engine
from deckhand.store.local import default_path
from deckhand.store.state import LocalState, alive

USAGE = "captain takes context [--json] [--line [--color]] [--board [--no-color]], or apply hold"
FLAGS = ("--json", "--line", "--color", "--board", "--no-color")
RUNNING, STOPPED = "engine: running", "engine: not running"
UNREAD = "the engine has not read Linear yet"
SAY = "say once:"
RECURS = "recurring:{}"
OWN = "your own work, meanwhile:"
END = "end the turn with:"
END_DOWN = "Nothing is asked until the engine runs."
END_UNREAD = "Nothing is asked until the engine has read Linear."
PUT_OFF = "put off until the person gives words for it:"
OUTDATED = f"the captain's settings are out of date; {brief.SETUP}, then restart the captain"
RELAUNCH = "this session is not the captain: quit it and start the captain with its launch line"


TITLE, RELAUNCH_KEY = "deckhand captain", "relaunch"


def launch_argv() -> list[str]:
    settings = str(config.config_dir() / launch.CAPTAIN_SETTINGS)
    return [
        "claude",
        "--settings",
        settings,
        # Claude Code leaves both out of a session that has Bash, and an allow rule in settings does not restore them.
        "--allowedTools",
        "Grep,Glob",
        "--name",
        fleet.qualified(fleet.CAPTAIN, config.local().operator),
        "/deckhand:captain",
    ]


def heard(now: float) -> bool:
    try:
        with LocalState(default_path()) as rows:
            return alive(watch.heard(rows), now)
    except Refusal:
        return False


# A rerun of setup opens no second engine and no second captain.
def starts(now: float) -> list[tuple[list[str], str]]:
    found = [] if engine.running(now) or terminal.just_opened(engine.TITLE, now) else [(engine.start(), engine.TITLE)]
    return found + ([] if heard(now) or terminal.just_opened(TITLE, now) else [(launch_argv(), TITLE)])


def ahead(now: float) -> str:
    titles, where = [title for _, title in starts(now)], terminal.here()
    if not titles:
        return "tabs to open when setup applies: none; the engine and the captain run or just opened"
    return f"tabs to open when setup applies: {', '.join(titles)}" + ("" if where is None else f", in {where}")


def say_again(found: answers.Answer | None, rule: str = signoff.AGAIN) -> None:
    if found is not None and found.answer == signoff.LATER:
        print(f"{SAY} {rule}")


def _parse(args: list[str]) -> dict:
    found: dict = {flag[2:]: False for flag in FLAGS} | {"words": []}
    for arg in args:
        if arg in FLAGS:
            found[arg[2:]] = True
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    if found["color"] and not found["line"]:
        raise Refusal(f"--color goes with --line; {USAGE}")
    if found["line"] and found["json"]:
        raise Refusal(f"--line cannot join --json; {USAGE}")
    if found["no-color"] and not found["board"]:
        raise Refusal(f"--no-color goes with --board; {USAGE}")
    if found["board"] and (found["json"] or found["line"]):
        raise Refusal(f"--board cannot join --json or --line; {USAGE}")
    return found


def _read() -> tuple[dict | None, float | None, frozenset[str]]:
    with LocalState(default_path()) as rows:
        beat = rows.heartbeat()
        return status.get(rows), beat[1] if beat is not None else None, later.held(rows)


@register("captain")
class Captain:
    def __init__(self, runner: git.Runner = git.run, *, clock: Callable[[], float] = time.time) -> None:
        self._runner = runner
        self._clock = clock

    def context(self, args: list[str], tell: bool = True) -> None:
        parsed = _parse(args)
        if parsed["words"]:
            raise Refusal(f"unknown argument {parsed['words'][0]}; {USAGE}")
        if parsed["line"]:
            self._line(parsed["color"])
            return
        if parsed["board"]:
            self._board(not parsed["no-color"] and brief.colored(os.environ))
            return
        if not parsed["json"] and not chat.captain():
            running = heard(self._clock())
            where = terminal.here()
            said = (
                f"copy this: {terminal.shown(launch_argv(), where)}"
                if running
                else terminal.open_once(launch_argv(), where, TITLE, RELAUNCH_KEY, self._runner)
            )
            print(f"{RELAUNCH}; {said}")
            return
        now = self._clock()
        if chat.captain():
            later.dismissed(answers.state_dir(), now)
        # A captain heard running is the relaunch done, so the next session outside it opens a tab again.
        if chat.captain() and heard(now):
            terminal.forget(RELAUNCH_KEY)
        shown, beat, held = _read()
        facts = _facts(shown, alive(beat, now), now, held) | {"settings": _outdated()}
        if parsed["json"]:
            print(json.dumps(facts, indent=2))
            return
        _print(facts)
        if tell and facts["brief"] is not None:
            _tell(shown)

    def _line(self, color: bool) -> None:
        try:
            found = status.read(answers.state_dir())
            shown = brief.line(found, self._clock(), brief.glyphs(_encoding()), color and brief.colored(os.environ))
            if shown:
                print(shown)
        except Exception:
            return

    def _board(self, color: bool) -> None:
        g, terminal = brief.glyphs(_encoding()), sys.stdout.isatty()
        read, now = fleet.read(self._runner), self._clock()
        found = board.build(status.read(answers.state_dir()), read, now, board.midnight(now), g)
        cols = min(shutil.get_terminal_size((frame.WIDTH, 24)).columns, frame.WIDTH) if terminal else frame.WIDTH
        print(frame.text(frame.render(found, g, cols), color and terminal))

    def apply(self, args: list[str]) -> None:
        if args != ["hold"]:
            raise Refusal(f"captain apply takes hold; {USAGE}")
        with LocalState(default_path()) as rows:
            rows.put(watch.HOLD, {"at": self._clock()})
        print("done")


# The watcher rings a note to wake the captain; this line, printed once, is what the captain says.
def _tell(shown: dict) -> None:
    try:
        with LocalState(default_path()) as rows:
            body = rows.get(watch.TOLD)
            told = [key for key in body.get("keys", []) if isinstance(key, str)] if isinstance(body, dict) else []
            fresh = [(key, line) for key, line in watch.notes(shown) if key not in told]
            # What recurs is said with the close and never rung, so it stays out of the watcher's notes.
            again = {c: n for c, n in shown.get("recurring", {}).items() if RECURS.format(c) not in told}
            if fresh or again:
                rows.put(watch.TOLD, {"keys": told + [key for key, _ in fresh] + [RECURS.format(c) for c in again]})
    except Refusal:
        return
    for _, line in fresh:
        print(f"{SAY} {brief.clean(line.removeprefix('deckhand: '))}")
    if again:
        print(f"{SAY} {brief.clean(close.keeps(again))}")
        print(close.MAKE)


def _encoding() -> str | None:
    return getattr(sys.stdout, "encoding", None) or getattr(sys.__stdout__, "encoding", None)


# A frozen snapshot would ask an answered item again, so a stopped engine shows no item.
def _facts(shown: dict | None, running: bool, now: float, held: frozenset[str] = frozenset()) -> dict:
    facts: dict = {"engine": RUNNING if running else STOPPED, "brief": None, "top": None, "own": None, "put_off": []}
    facts["talked"], facts["cycle"], facts["end"] = [], [], END_UNREAD if running else END_DOWN
    if not running or shown is None:
        return facts
    items = shown["items"]
    facts["brief"] = brief.text(shown, now, brief.glyphs(_encoding()))
    facts["end"] = brief.closing(shown, now)
    top = standing.asked(items, held)
    facts["top"], facts["own"] = _shown(top), _shown(standing.behind(items, top))
    # A prompt answered Later waits on its hand, not on the person's words.
    worded = [item for item in items if item.get("put_off") is True and item.get("kind") != queue.PROMPT]
    facts["put_off"] = [command for item in worded for command in item["next"]]
    facts["talked"] = [
        {
            "ref": i["ref"],
            "at": i["lines"][-1],
            "ready": i["lines"][0] in (queue.READY, queue.REAPPROVE) and i["key"] not in held,
        }
        for i in items
        if i.get("talked") is True and i.get("lines")
    ]
    facts["cycle"] = shown.get("cycle", [])
    return facts


# The engine may run under another $TMPDIR, so the captain's own process names its input folder.
def _shown(item: dict | None) -> dict | None:
    if item is None:
        return None
    try:
        path = shlex.quote(str(launch.input_folder() / stalls.ANSWER_FILE))
    except OSError:
        path = stalls.ANSWER_FILE
    next = [line.replace(f"--file {stalls.ANSWER_FILE}", f"--file {path}") for line in item["next"]]
    return {"key": item["key"], "lines": item["lines"], "next": next}


def _outdated() -> str | None:
    path = config.config_dir() / launch.CAPTAIN_SETTINGS
    try:
        installed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        installed = None
    try:
        protected = launch.protected(config.config_dir(), answers.state_dir())
        return None if launch.captain_current(installed, protected, config.local().clones.values()) else OUTDATED
    except (Refusal, OSError, ValueError):
        return None


def _print(facts: dict) -> None:
    if facts["brief"] is not None:
        print(facts["brief"])
        print()
    print(facts["engine"])
    if facts["engine"] == RUNNING and facts["brief"] is None:
        print(UNREAD)
    if facts["top"] is not None:
        for line in facts["top"]["lines"]:
            print(brief.clean(line))
        for command in facts["top"]["next"]:
            print(f"next: {command}")
        print(f"item: {facts['top']['key']}")
    if facts["own"] is not None:
        for line in facts["own"]["lines"]:
            print(f"{OWN} {brief.clean(line)}")
        for command in facts["own"]["next"]:
            print(f"{OWN} run {command}")
    for plan in facts["talked"]:
        print(conversation.SHOWN.format(brief.clean(plan["ref"]), brief.clean(plan["at"])))
        if plan["ready"] and facts["top"] is None:
            print(f"next: {queue.FEATURE_SKILL}")
    for command in facts["put_off"]:
        print(f"{PUT_OFF} {command}")
    if facts["cycle"]:
        print(status.cycle_line(facts["cycle"]))
    if facts["settings"]:
        print(facts["settings"])
    if facts["end"]:
        print(f"{END} {facts['end']}")
