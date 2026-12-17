from __future__ import annotations

import contextlib
import os
import pty
import select
import subprocess
import time
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path

from deckhand import git, process, signoff, tuicr, versions
from deckhand.actions import Seed
from deckhand.chores import ENGINE
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.screen import Kept
from deckhand.store.local import LocalRecords

KIND = "tuicr-seeded"
TUICR = "tuicr"
OPEN_WAIT, POLL, QUIT_WAIT, READ_WAIT = 6.0, 0.25, 2.0, 5.0
# tuicr asks the terminal what it is and waits on the answer before it writes its session.
ASKED, ANSWER = b"\x1b[c", b"\x1b[?62;22c"
NOT_YET = "the engine has not seeded them yet"
Place = tuple[str, int | None, int | None, str]


class Unseeded(Exception):
    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


def due(held: list[Feature], me: str, clones: Mapping[str, Path]) -> list[Seed]:
    from deckhand.startable import clone_of
    from deckhand.steps.build import branch_of

    found = []
    for feature in held:
        for story in feature.live:
            records = feature.records.get(story["id"], [])
            built = versions.held(records, signoff.TUICR, story["id"])
            sha = built.data.get("sha") if built is not None else None
            branch, clone = branch_of(records, story), clone_of(story, clones)
            if built is None or not sha or seeded(records, story["id"], sha) is not None:
                continue
            if story.get("assignee") not in (None, me) or branch is None or clone is None:
                continue
            hunks = tuple((str(h["path"]), str(h["reason"])) for h in built.data.get("hunks", []))
            worktree = git.worktree_path(clone, branch)
            found.append(Seed(f"seed:{story['identifier']}", story["id"], worktree, built.data["base"], sha, hunks))
    return found


def seeded(records: list[Record], story: str, sha: str) -> Record | None:
    return next((r for r in records if r.kind == KIND and r.subject == story and r.version == sha), None)


def said(records: list[Record], story: str, head: str) -> list[str]:
    built = versions.held(records, signoff.TUICR, story)
    if built is None or built.data.get("head") != head or not built.data.get("sha"):
        return []
    held = seeded(records, story, built.data["sha"])
    count = int(held.data.get("seeded") or 0) if held is not None else 0
    if count:
        return [f"tuicr: {count} reason{' is' if count == 1 else 's are'} seeded as {_comments(count)}"]
    why = str(held.data.get("why") or NOT_YET) if held is not None else NOT_YET
    return [Kept(f"tuicr comments were not seeded: {why}")]


def _comments(count: int) -> str:
    return "a comment" if count == 1 else "comments"


# Seeded once per review commit, whatever happens, so a failing tuicr is never retried on every tick.
def run(records: LocalRecords, action: Seed, runner: git.Runner = git.run) -> None:
    if seeded(records.records(action.story), action.story, action.sha) is None:
        records.put_record(action.story, seed(action, runner))


# Any failure is recorded, never raised, so the engine goes on and the reminder says why on one line.
def seed(action: Seed, runner: git.Runner = git.run) -> Record:
    try:
        data: dict = {"seeded": _seed(action, runner)}
    except Unseeded as error:
        data = {"seeded": 0, "why": error.why}
    except git.GitError as error:
        data = {"seeded": 0, "why": f"{error.command} failed: {'; '.join(error.stderr_tail.splitlines())}"}
    except Exception as error:
        data = {"seeded": 0, "why": f"tuicr failed: {type(error).__name__}"}
    return Record(KIND, action.story, action.sha, ENGINE, data)


def _seed(action: Seed, runner: git.Runner) -> int:
    if not action.worktree.is_dir():
        raise Unseeded(f"the worktree {action.worktree.name} is gone")
    diff = git.call(["git", "-c", "core.quotePath=false", "diff", action.base, action.sha], action.worktree, runner)
    spots = places(diff, action.hunks)
    session = tuicr.session_for(action.worktree, action.sha, runner, READ_WAIT)
    session = session or open_session(action.worktree, action.base, action.sha, runner)
    if session is None:
        raise Unseeded(f"tuicr wrote no session within {OPEN_WAIT:g} seconds")
    where = ["--session", str(session.get("path") or session["slug"]), "--repo", str(action.worktree)]
    for path, first, last, reason in spots:
        lines = ["--line", str(first), "--end-line", str(last)] if first is not None else []
        argv = [TUICR, "review", "add", *where, "--target-file", path, *lines, "--username", tuicr.SEEDER]
        git.call([*argv, "--", reason], None, _within(runner))
    return len(spots)


def _within(runner: git.Runner) -> git.Runner:
    return lambda argv, cwd, stdin: runner(argv, cwd, stdin, timeout=READ_WAIT)


# Lines are the review commit's own, since a hunk left out above one shifts it from the head's.
def places(diff: str, hunks: tuple[tuple[str, str], ...]) -> list[Place]:
    shown: dict[str, list[tuicr.Hunk]] = defaultdict(list)
    for hunk in tuicr.parse_hunks(diff):
        shown[hunk.path].append(hunk)
    wanted = defaultdict(int)
    for path, _ in hunks:
        wanted[path] += 1
    found: list[Place] = []
    taken: dict[str, int] = defaultdict(int)
    for path, reason in hunks:
        index, taken[path] = taken[path], taken[path] + 1
        paired = shown[path][index] if len(shown[path]) == wanted[path] else None
        first, last = _added(paired) if paired is not None else (None, None)
        found.append((path, first, last, reason))
    return found


def _added(hunk: tuicr.Hunk) -> tuple[int | None, int | None]:
    if not hunk.lines:
        return None, None
    line = int(hunk.lines[0].split("+", 1)[1].split(",", 1)[0].split(" ", 1)[0])
    added = []
    for text in hunk.lines[1:]:
        if text.startswith("+"):
            added.append(line)
        if not text.startswith("-") and not text.startswith("\\"):
            line += 1
    return (added[0], added[-1]) if added else (None, None)


# A pty without a fork: tuicr runs as its own session, and Python never runs in a child of the engine.
def open_session(worktree: Path, base: str, sha: str, runner: git.Runner) -> dict | None:
    search = process.trusted_path()
    try:
        found = process.program(TUICR, search)
    except git.GitError:
        raise Unseeded("tuicr is not installed on a trusted PATH") from None
    env = process.environment(TUICR, search)
    env.setdefault("TERM", "xterm-256color")
    main, other = pty.openpty()
    try:
        argv = [found, *tuicr.command(base, sha)[1:]]
        child = subprocess.Popen(
            argv, cwd=worktree, env=env, stdin=other, stdout=other, stderr=other, start_new_session=True
        )
    except OSError as error:
        os.close(main)
        raise Unseeded(f"tuicr could not start: {error.strerror or error}") from None
    finally:
        os.close(other)
    try:
        return _wait(main, worktree, sha, runner)
    finally:
        _quit(child, main)


def _wait(main: int, worktree: Path, sha: str, runner: git.Runner) -> dict | None:
    end = time.monotonic() + OPEN_WAIT
    while time.monotonic() < end:
        _drain(main, POLL)
        if session := tuicr.session_for(worktree, sha, runner, READ_WAIT):
            return session
    return None


def _drain(main: int, wait: float) -> None:
    ready, _, _ = select.select([main], [], [], wait)
    if not ready:
        return
    try:
        if ASKED in os.read(main, 65536):
            os.write(main, ANSWER)
    except OSError:
        time.sleep(wait)


def _quit(child: subprocess.Popen, main: int) -> None:
    try:
        child.terminate()
        end = time.monotonic() + QUIT_WAIT
        while child.poll() is None and time.monotonic() < end:
            _drain(main, 0.05)
        if child.poll() is None:
            child.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(QUIT_WAIT)
    finally:
        os.close(main)
