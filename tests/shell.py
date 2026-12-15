from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

from tests import origin

DOT = "\u00b7"
REMOTE = "refs/remotes/origin/"
CLAUDE = "2.1.345 (Claude Code)\n"
LAUNCHED = (
    "Starting background service\u2026\nbackgrounded {dot} {short} {dot} {name}\n  claude agents    list sessions\n"
)
COPY_NOTE = (
    "note: session {short} is already running in the background, so this started a copy as {copy}."
    " `claude attach {short}` opens the original.\n"
)
SAVED_NOTE = (
    "note: background session {short} keeps its own saved options, so the flags you passed started a copy as {copy}."
    " Without flags, the same command continues {short} itself.\n"
)


def row(ref: str, state: str, status: str | None = None, at: int = 1795000000000) -> dict:
    found = {"id": f"id-{ref}", "name": f"hand-{ref}", "sessionId": f"sid-{ref}", "cwd": "/w", "startedAt": at}
    return found | {"state": state} | ({"status": status} if status else {})


class Shell:
    def __init__(
        self,
        *rows: dict,
        fleet_fails: bool = False,
        short: str = "1444880d",
        copy: str | None = None,
        noted: str = "stderr",
        forgets: bool = False,
        fail: tuple[tuple[str, ...], ...] = (),
        version: str = CLAUDE,
        pushed: tuple[str, ...] = (),
        branches: tuple[str, ...] = (),
    ) -> None:
        self.rows = list(rows)
        self.pushed = pushed
        self.branches = branches
        self.refs: set[str] = set()
        self.version = version
        self.fleet_fails = fleet_fails
        self.short = short
        self.copy = copy
        self.noted = noted
        self.forgets = forgets
        self.fail = fail
        self.calls: list[tuple[list[str], Path | None]] = []
        self.pasteboard = ""

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        self.calls.append((argv, cwd))
        shown = origin.answer(argv, cwd)
        if shown is not None:
            return shown
        out, err, code = "", "", 0
        if any(tuple(argv[: len(prefix)]) == prefix for prefix in self.fail):
            err, code = "fatal: unable to access origin\n", 1
        elif argv == ["pbcopy"]:
            self.pasteboard = stdin or ""
        elif argv == ["pbpaste"]:
            out = self.pasteboard
        elif argv[:2] == ["claude", "--version"]:
            out = self.version
        elif argv[:2] == ["claude", "agents"]:
            out, code = json.dumps(self.rows), 1 if self.fleet_fails else 0
        elif argv[:2] == ["claude", "--bg"]:
            out, err = self._backgrounded(argv)
        elif argv[:2] == ["git", "show-ref"]:
            code = 0 if argv[-1].removeprefix("refs/heads/") in self.branches or argv[-1] in self.refs else 1
        elif argv[:2] == ["git", "update-ref"]:
            self.refs.add(argv[2])
        elif argv[:2] == ["git", "rev-parse"] and argv[-1].startswith(REMOTE):
            code = 0 if argv[-1].removeprefix(REMOTE) in self.pushed else 1
        return subprocess.CompletedProcess(argv, code, out, err)

    def _backgrounded(self, argv: list[str]) -> tuple[str, str]:
        name = argv[argv.index("--name") + 1] if "--name" in argv else "probe-c"
        if "--resume" in argv:
            return self._resumed(argv)
        return LAUNCHED.format(dot=DOT, short=self.short, name=name), ""

    # A live session resumed starts a copy; a stopped one continues itself unless flags are passed.
    def _resumed(self, argv: list[str]) -> tuple[str, str]:
        session = argv[argv.index("--resume") + 1]
        found = next((found for found in self.rows if found["sessionId"] == session), None)
        short, name = (found["id"], found["name"]) if found else (self.short, "probe-c")
        if self.copy is not None:
            note, copy = COPY_NOTE.format(short=short, copy=self.copy), self.copy
        elif len(argv) != 5:
            note, copy = SAVED_NOTE.format(short=short, copy=self.short), self.short
        elif self.forgets:
            return LAUNCHED.format(dot=DOT, short=self.short, name=name), ""
        else:
            return LAUNCHED.format(dot=DOT, short=short, name=name), ""
        out = LAUNCHED.format(dot=DOT, short=copy, name=name)
        return (out, note) if self.noted == "stderr" else (note + out, "")

    def launches(self) -> list[tuple[list[str], Path | None]]:
        return [(argv, cwd) for argv, cwd in self.calls if argv[:2] == ["claude", "--bg"]]

    def launched(self) -> list[str]:
        return [argv[argv.index("--name") + 1] for argv, _ in self.launches() if "--name" in argv]


class World:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.calls: list[list[str]] = []
        self.fail: set[tuple[str, ...]] = set()
        self.silent = False
        self.titled = False
        self.ignores_stop = False
        self.reads_before_failing: int | None = None

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        self.calls.append(argv)
        shown = origin.answer(argv, cwd)
        if shown is not None:
            return shown
        if any(tuple(argv[: len(prefix)]) == prefix for prefix in self.fail):
            return subprocess.CompletedProcess(argv, 1, "", "error: one\nfatal: two\n")
        out, err, code = "", "", 0
        if argv[:2] == ["claude", "--version"]:
            out = CLAUDE
        elif argv[:2] == ["claude", "agents"]:
            reads, limit = sum(call[:2] == ["claude", "agents"] for call in self.calls), self.reads_before_failing
            out, code = json.dumps(self.rows), int(limit is not None and reads > limit)
        elif argv[:2] == ["claude", "--bg"]:
            out, err = self._background(argv, cwd)
            out = "" if self.silent else out
        elif argv[:2] == ["claude", "stop"] and not self.ignores_stop:
            self._stop(lambda found: found["id"] == argv[2])
        elif argv[:2] == ["claude", "rm"]:
            self.rows = [found for found in self.rows if found["id"] != argv[2]]
        elif argv[:2] == ["git", "show-ref"]:
            code = 1
        elif argv[:2] == ["git", "rev-parse"] and argv[-1].startswith(REMOTE):
            code = 1
        return subprocess.CompletedProcess(argv, code, out, err)

    def _new(self, name: str, cwd: Path | None, session: str | None = None) -> dict:
        short = f"sh{len(self.calls):02d}"
        found = {"id": short, "name": name, "sessionId": session or f"sid-{short}", "cwd": str(cwd)}
        # The engine's clock is the wall clock, so a session started now is not read as one that never began.
        started = int(time.time() * 1000) + len(self.calls)
        self.rows.append(found | {"startedAt": started, "state": "working", "status": "busy"})
        return found

    def _background(self, argv: list[str], cwd: Path | None) -> tuple[str, str]:
        if "--resume" not in argv:
            name = argv[argv.index("--name") + 1]
            return LAUNCHED.format(dot=DOT, short=self._new(name, cwd)["id"], name=name), ""
        session = argv[argv.index("--resume") + 1]
        original = next(found for found in self.rows if found["sessionId"] == session)
        live, flagged = "status" in original, len(argv) != 5
        if live or flagged:
            copy = self._new(original["name"], cwd)["id"]
            note = (COPY_NOTE if live else SAVED_NOTE).format(short=original["id"], copy=copy)
            return LAUNCHED.format(dot=DOT, short=copy, name=original["name"]), note
        original.update(state="working", status="busy")
        # A continued session may list under a title of its own.
        if self.titled:
            original["name"] = f"{original['name'].removeprefix('hand-').lower()} plan"
        return LAUNCHED.format(dot=DOT, short=original["id"], name=original["name"]), ""

    def _stop(self, chosen) -> None:
        for found in self.rows:
            if chosen(found):
                found["state"] = "stopped"
                found.pop("status", None)

    def stop(self, name: str) -> None:
        self._stop(lambda found: found["name"] == name)

    def launches(self) -> int:
        return sum(call[:2] == ["claude", "--bg"] for call in self.calls)
