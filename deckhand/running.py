from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO

from deckhand import answers, process
from deckhand.step import Refusal

FOLDER = "checks"
EVERY = 2.0
WAIT = 30.0


# A stopped hand leaves its shell's group alive, so the chain ends at the parent of the run's group leader.
def walk(table: Mapping[int, int], pid: int, leader: int) -> list[int]:
    chain: list[int] = []
    parent = table.get(pid, 0)
    while parent > 1 and parent not in chain:
        chain.append(parent)
        if parent == leader:
            above = table.get(parent, 0)
            return [*chain, above] if above > 1 else chain
        parent = table.get(parent, 0)
    return chain


def lineage() -> list[int]:
    try:
        listed = process.run(["ps", "-A", "-o", "pid=,ppid="])
    except process.GitError:
        return []
    rows = (line.split() for line in listed.stdout.splitlines())
    table = {int(pid): int(ppid) for pid, ppid in (row for row in rows if len(row) == 2)}
    return walk(table, os.getpid(), os.getpgrp())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Live:
    def __init__(self, label: str, chain: Sequence[int]) -> None:
        self.label, self.chain = label, tuple(chain)

    def ended(self) -> Refusal:
        return Refusal(f"the checks run for {self.label} was ended, since its hand stopped or a newer run began")

    def confirm(self) -> None:
        if not all(map(_alive, self.chain)):
            raise self.ended()


def _holder(handle: IO[str]) -> int | None:
    handle.seek(0)
    found = handle.read().strip()
    return int(found) if found.isdigit() else None


# Only a held lock names a live run, so a pid is signaled only while its writer still holds it.
def _take(handle: IO[str], label: str) -> None:
    signaled: int | None = None
    end = time.monotonic() + WAIT
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            pass
        holder = _holder(handle)
        if holder is not None and holder != signaled:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(holder, signal.SIGTERM)
            signaled = holder
        if time.monotonic() > end:
            raise Refusal(f"an earlier checks run for {label} in process {holder} did not end; stop it and retry")
        time.sleep(0.05)


def _watch(live: Live, done: threading.Event) -> None:
    while not done.wait(EVERY):
        if not all(map(_alive, live.chain)):
            os.kill(os.getpid(), signal.SIGTERM)
            return


# A stopped hand's shell outlives it, so a run watches every process above it and ends when one is gone.
@contextlib.contextmanager
def sole(story: str, label: str, state_dir: Path | None = None, chain: Sequence[int] | None = None) -> Iterator[Live]:
    folder = (state_dir or answers.state_dir()) / FOLDER
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    live = Live(label, lineage() if chain is None else chain)

    # A second signal while the first unwinds would skip the kill of the command's group.
    def ended(signum: int, frame: object) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise live.ended()

    with (folder / f"{story}.lock").open("a+") as handle:
        _take(handle, label)
        handle.truncate(0)
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        previous = signal.signal(signal.SIGTERM, ended)
        done = threading.Event()
        watcher = threading.Thread(target=_watch, args=(live, done), daemon=True)
        watcher.start()
        try:
            yield live
        finally:
            done.set()
            watcher.join()
            signal.signal(signal.SIGTERM, previous)
            handle.truncate(0)
