from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

from deckhand import __version__, answers, candidates, config, evidence, pulse, sandbox, sections, transcripts
from deckhand.step import Refusal, register

USAGE = (
    "improve takes context [--since HOURS] [--new] [--ship] [--session ID --around TEXT] [--width N], "
    "apply add --cost correctness|speed|wording --text TEXT, or apply drop N"
)
ACTIONS = ("add", "drop")
FLAGS = ("--since", "--session", "--around", "--width", "--cost", "--text")
SWITCHES = ("--new", "--ship")
SEEN = "seen.json"
SINCE, WIDTH = 24.0, 4
UNITS = {"since": "a number of hours", "width": "a count of lines"}


def _parse(args: list[str]) -> dict:
    found: dict = {"words": [], "new": False, "ship": False}
    rest = iter(args)
    for arg in rest:
        if arg in SWITCHES:
            found[arg[2:]] = True
        elif arg in FLAGS:
            found[arg[2:]] = next(rest, "")
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    return found


def _number(found: dict, name: str, default: float) -> float:
    raw = found.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value <= 0:
        raise Refusal(f"--{name} takes {UNITS[name]} above zero, not {raw!r}; {USAGE}")
    return value


def _source() -> Path | None:
    try:
        return config.local().source
    except Refusal:
        return None


# A session working on deckhand itself, a shipping one included, flags its own tests and probes.
def _inside(cwd: str, source: Path | None) -> bool:
    return source is not None and bool(cwd) and Path(cwd).is_relative_to(source)


def _file() -> Path:
    return candidates.path(answers.state_dir(), __version__)


def _seen(file: Path) -> set[str]:
    try:
        loaded = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(key) for key in loaded} if isinstance(loaded, list) else set()


def _remember(file: Path, keys: set[str]) -> None:
    try:
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        file.write_text(json.dumps(sorted(keys)), encoding="utf-8")
    except OSError as error:
        print(f"seen: not kept: {error.strerror or error}")


# A list named for a version that has since shipped still holds what that release left open.
def _older(file: Path) -> list[str]:
    try:
        found = sorted(p for p in file.parent.glob("candidates-*.md") if p != file)
    except OSError:
        return []
    return [f"older list: {path}" for path in found]


def _candidates() -> list[str]:
    file = _file()
    try:
        ledger = candidates.read(file)
    except Refusal as refusal:
        return [f"candidates: {refusal.rule}", *_older(file)]
    if not ledger.findings:
        return [f"candidates: none yet; apply add writes {file}", *_older(file)]
    body = sections.markdown(candidates.render(__version__, ledger))
    return [f"candidates: {file}", *body.splitlines()[2:], *_older(file)]


@register("improve")
class Improve:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock

    def context(self, args: list[str]) -> None:
        found = _parse(args)
        if found.get("session") or found.get("around"):
            if not (found.get("session") and found.get("around")):
                raise Refusal(f"--session and --around go together; {USAGE}")
            width = int(_number(found, "width", WIDTH))
            print("\n".join(transcripts.around(transcripts.projects(), found["session"], found["around"], width)))
            return
        if found["ship"]:
            source = config.local().source
            if source is None:
                raise Refusal("no source clone is set; run deckhand setup apply --team-key KEY --source PATH")
            print(f"source: {source}\ncandidates: {_file()}")
            return
        hours, now = _number(found, "since", SINCE), self._clock()
        source = _source()
        sessions = []
        for path in transcripts.recent(transcripts.projects(), now - hours * 3600):
            try:
                scanned = evidence.scan(path)
            except Exception as error:
                print(f"transcript {path.stem[:8]}: cannot be read: {type(error).__name__}")
                continue
            if scanned is not None and not _inside(scanned.cwd, source):
                sessions.append(scanned)
        newest = evidence.installed(sandbox.claude_dir())
        print("pulse:")
        print("\n".join([*pulse.lines(answers.state_dir(), now, hours), evidence.versions_line(sessions, newest)]))
        seen_file = answers.state_dir() / candidates.FOLDER / SEEN
        seen = _seen(seen_file) if found["new"] else None
        shown, keys = evidence.blocks(sessions, newest, now, seen)
        print(f"\nevidence, last {hours:g}h:")
        print("\n".join(shown) if shown else "Nothing found.")
        if seen is not None:
            _remember(seen_file, seen | keys)
        print()
        print("\n".join(_candidates()))

    def apply(self, args: list[str]) -> None:
        found = _parse(args)
        words = found["words"]
        if not words or words[0] not in ACTIONS:
            raise Refusal(f"improve apply takes add or drop; {USAGE}")
        file = _file()
        ledger = candidates.read(file)
        if words[0] == "add":
            if len(words) != 1 or found.get("cost") is None or found.get("text") is None:
                raise Refusal(f"add needs --cost and --text; {USAGE}")
            ledger = candidates.added(ledger, found["cost"], found["text"])
            said = f"done: added finding {ledger.findings[-1].number} ({ledger.findings[-1].cost})"
        else:
            if len(words) != 2 or not words[1].isdigit():
                raise Refusal(f"drop takes the number of a finding; {USAGE}")
            ledger = candidates.dropped(ledger, int(words[1]))
            said = f"done: dropped finding {words[1]}"
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        file.write_text(candidates.render(__version__, ledger), encoding="utf-8")
        print(said)
