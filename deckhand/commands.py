from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from deckhand import git
from deckhand.process import secret, trusted_path

TIMEOUT = 600
NOT_FOUND = (126, 127)
TAIL_LINES = 20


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
    try:
        done = subprocess.run(
            command.run,
            shell=True,
            cwd=command.cwd,
            env=environment(command.env, command.scrubbed),
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return Outcome(command, -1, f"timed out after {TIMEOUT} seconds")
    return Outcome(command, done.returncode, git.stderr_tail(f"{done.stdout}\n{done.stderr}", TAIL_LINES))


def missing_rule(outcome: Outcome, label: str) -> str:
    return (
        f"the command for {outcome.command.key} in .claude/deckhand.toml of clone {label} "
        f"was not found (exit {outcome.code}); install its tool or fix the key"
    )
