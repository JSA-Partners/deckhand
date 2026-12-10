from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from deckhand import git
from deckhand.process import secret, trusted_path

TIMEOUT = 600
NOT_FOUND = (126, 127)
TAIL_LINES = 20
LINE = 400
EARLIER = "({} earlier lines not shown)"
CUT = " (line cut at {} characters)"


@dataclass(frozen=True)
class Command:
    key: str
    run: str
    cwd: Path
    env: Mapping[str, str] = field(default_factory=dict)
    expect: tuple[int, ...] = (0,)
    scrubbed: bool = True


@dataclass(frozen=True)
class Outcome:
    command: Command
    code: int
    tail: str

    @property
    def passed(self) -> bool:
        return self.code in self.command.expect

    @property
    def missing(self) -> bool:
        return self.code in NOT_FOUND


Runner = Callable[[Command], Outcome]


def environment(extra: Mapping[str, str], scrubbed: bool) -> dict[str, str]:
    held = dict(os.environ)
    if scrubbed:
        held = {name: value for name, value in held.items() if not secret(name) and name != "SSH_AUTH_SOCK"}
    return {**held, "PATH": trusted_path(), **extra}


def run(command: Command) -> Outcome:
    with subprocess.Popen(
        command.run,
        shell=True,
        cwd=command.cwd,
        env=environment(command.env, command.scrubbed),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            _stop(proc)
            return Outcome(command, -1, f"timed out after {TIMEOUT} seconds")
        except BaseException:
            _stop(proc)
            raise
    output = f"{stdout}\n{stderr}"
    tail = git.stderr_tail(output, TAIL_LINES).splitlines()
    dropped = len(output.strip().splitlines()) - len(tail)
    head = [EARLIER.format(dropped)] if dropped > 0 else []
    shown = [line if len(line) <= LINE else line[:LINE] + CUT.format(LINE) for line in tail]
    return Outcome(command, proc.returncode, "\n".join(head + shown))


def _stop(proc: subprocess.Popen[str]) -> None:
    # macOS reports EPERM, not ESRCH, for a group whose members are all zombies.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def missing_rule(outcome: Outcome, label: str) -> str:
    return (
        f"the command for {outcome.command.key} in .claude/deckhand.toml of clone {label} "
        f"was not found (exit {outcome.code}); install its tool or fix the key"
    )
