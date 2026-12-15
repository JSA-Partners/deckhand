from __future__ import annotations

import json
import os
import shlex
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from deckhand import answers, brief, config, engine, fleet, git, hosts, linker, process, status, terminal
from deckhand.poller import Poller
from deckhand.step import Refusal, register, team_key
from deckhand.store.local import default_path
from deckhand.store.state import LocalState, alive
from deckhand.worker import Worker, opened_acts, problem

USAGE = "engine takes [--team-key KEY]; context [--json], apply run, or apply copy"
ACTIONS = ("run", "copy")
PLACES = ("DECKHAND_CONFIG_DIR", "DECKHAND_STATE_DIR")
TITLE = "deckhand engine"


def invocation(*words: str) -> list[str]:
    launcher = config.config_dir() / hosts.LAUNCHER
    program = launcher if os.access(launcher, os.X_OK) else Path(sys.argv[0]).resolve()
    places = [f"{name}={os.environ[name]}" for name in PLACES if os.environ.get(name)]
    prefix = ["env", *places] if places else []
    return [*prefix, str(program), *words]


def start() -> list[str]:
    return invocation("engine", "apply", "run")


def command() -> str:
    return shlex.join(start())


def _parse(args: list[str]) -> dict:
    found: dict = {"words": []}
    rest = iter(args)
    for arg in rest:
        if arg == "--team-key":
            found["team_key"] = next(rest, "")
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    return found


def running(now: float) -> int | None:
    try:
        with LocalState(default_path()) as rows:
            beat = rows.heartbeat()
    except Refusal:
        return None
    return beat[0] if beat is not None and alive(beat[1], now) else None


def _holder(state_dir: Path) -> str:
    try:
        with LocalState(default_path()) as rows:
            beat = rows.heartbeat()
    except Refusal:
        beat = None
    if beat is not None:
        return f" (pid {beat[0]})"
    try:
        found = (state_dir / engine.LOCK).read_text().strip()
    except OSError:
        return ""
    return f" (pid {found})" if found.isdigit() else ""


# The board owns the terminal, so what any thread writes to stderr while it runs is kept in the state folder.
@contextmanager
def _aside(path: Path) -> Iterator[None]:
    sys.stderr.flush()
    saved = os.dup(2)
    process.point(2, path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
    try:
        yield
    finally:
        sys.stderr.flush()
        os.dup2(saved, 2)
        os.close(saved)


# A tab the engine cannot open or copy leaves the line printed in the captain, so its failure is only skipped.
def _unserved(error: Exception) -> None:
    return None


@register("engine")
class Engine:
    def __init__(self, runner: git.Runner = git.alone, clock: Callable[[], float] = time.time) -> None:
        self._runner = runner
        self._clock = clock

    def context(self, args: list[str]) -> None:
        pid = running(self._clock())
        if "--json" in args:
            print(json.dumps({"running": pid is not None, "pid": pid, "start": command()}, indent=2))
            return
        print(f"engine: running (pid {pid})" if pid is not None else "engine: not running")
        print(f"start: {command()}")

    def apply(self, args: list[str]) -> None:
        words = _parse(args)["words"]
        if len(words) != 1 or words[0] not in ACTIONS:
            raise Refusal(f"engine apply takes run or copy; {USAGE}")
        if words == ["run"]:
            self._run(_parse(args))
            return
        now = self._clock()
        pid = running(now)
        if pid is not None:
            print(f"engine: running (pid {pid})")
        elif terminal.just_opened(TITLE, now):
            line = terminal.shown(start(), terminal.here())
            print(f"engine: starting in the tab setup opened; if it is not there, run: {line}")
        else:
            print(terminal.open_tab(start(), terminal.here(), TITLE, self._runner))

    def _run(self, parsed: dict) -> None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise Refusal("the engine needs its own terminal tab")
        team, state_dir = team_key(parsed), answers.state_dir()
        held = engine.lock(state_dir)
        if held is None:
            raise Refusal(f"the engine already runs in another tab{_holder(state_dir)}")
        process.record_agent(state_dir, os.environ)
        from deckhand import tui

        runner, clock = self._runner, self._clock
        fleets = Poller(
            lambda: fleet.read(runner, clock), engine.FLEET_EVERY, tui.fleet_failed, "deckhand-fleet", clock
        )
        link = linker.Linker(team, fleets.latest, clock)

        # The first Linear read waits for the first fleet read, so a hand is never read as missing.
        def linked() -> linker.Linked:
            fleets.wait(engine.FLEET_EVERY)
            if fleets.stopped():
                return linker.Linked(None, None, clock(), "the engine stopped")
            return link()

        linear = Poller(
            linked,
            engine.LINEAR_EVERY,
            lambda error: linker.Linked(None, None, clock(), problem(error), code=linker.code_of(error)),
            "deckhand-linear",
            clock,
        )
        copies = Poller(lambda: terminal.serve(runner, clock()), terminal.EVERY, _unserved, "deckhand-copy", clock)
        worker = Worker(lambda: opened_acts(runner))
        rows = LocalState(default_path())
        # A snapshot from an earlier engine is frozen; the captain must not ask from it.
        rows.drop(status.SNAPSHOT)
        running = engine.Engine(team, rows, fleets, linear, worker, clock, runner=runner, copies=copies)
        with _aside(state_dir / engine.STDERR):
            try:
                fleets.start()
                copies.start()
                worker.start()
                linear.start()
                g = brief.glyphs(getattr(sys.stdout, "encoding", None))
                said = tui.watch(lambda: status.read(state_dir), fleets, clock, brief.colored(os.environ), g, running)
            finally:
                if running.finishing():
                    print(tui.FINISHING.strip(), flush=True)
                try:
                    running.close()
                except KeyboardInterrupt:
                    pass
                finally:
                    held.close()
        for line in said:
            print(brief.clean(line))
