from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from deckhand import running
from deckhand.step import Refusal

ROOT = Path(__file__).resolve().parents[1]
CHECKS = """
import sys
from pathlib import Path
from deckhand import commands, running
running.EVERY = 0.05
state, folder = Path(sys.argv[1]), Path(sys.argv[2])
with running.sole("checks", "s1", "ACME-1", state):
    commands.run(commands.Command("checks", "echo $$ > sleeper.pid; exec sleep 60", folder))
    (folder / "recorded").write_text("yes")
"""
HAND = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], *sys.argv[2:]])
time.sleep(60)
"""


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def until(done, seconds: float = 10.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if done():
            return True
        time.sleep(0.05)
    return done()


def sleeper(folder: Path) -> int:
    assert until(lambda: (folder / "sleeper.pid").exists() and (folder / "sleeper.pid").read_text().strip())
    return int((folder / "sleeper.pid").read_text())


def spawn(argv: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(argv, cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)})


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    made = tmp_path / "worktree"
    made.mkdir()
    return made


def test_a_newer_run_ends_the_older_and_its_commands_before_it_starts(tmp_path: Path, folder: Path):
    older = spawn([sys.executable, "-c", CHECKS, str(tmp_path), str(folder)])
    pid = sleeper(folder)
    with running.sole("checks", "s1", "ACME-1", tmp_path, chain={}):
        assert gone(pid)
        assert older.wait(timeout=10) != 0
    assert not (folder / "recorded").exists()


def test_a_run_whose_hand_is_stopped_ends_its_commands_and_records_nothing(tmp_path: Path, folder: Path):
    hand = spawn([sys.executable, "-c", HAND, CHECKS, str(tmp_path), str(folder)])
    pid = sleeper(folder)
    hand.send_signal(signal.SIGKILL)
    hand.wait()
    assert until(lambda: gone(pid))
    with running.sole("checks", "s1", "ACME-1", tmp_path, chain={}):
        assert not (folder / "recorded").exists()


def test_a_run_whose_lineage_is_gone_cannot_confirm(tmp_path: Path):
    ended = subprocess.Popen(["true"])
    ended.wait()
    chain = {ended.pid: os.getpid()}
    with running.sole("checks", "s1", "ACME-1", tmp_path, chain=chain) as live, pytest.raises(Refusal) as refused:
        live.confirm()
    assert refused.value.rule.startswith("the checks run for ACME-1 was ended")


# A zombie or a reused pid still answers a signal, so only its parent tells it apart.
def test_a_run_whose_ancestor_has_a_new_parent_cannot_confirm(tmp_path: Path):
    chain = {os.getpid(): os.getppid() + 1}
    with running.sole("checks", "s1", "ACME-1", tmp_path, chain=chain) as live, pytest.raises(Refusal):
        live.confirm()


def test_a_healthy_run_outlives_many_polls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(running, "EVERY", 0.02)
    with running.sole("checks", "s1", "ACME-1", tmp_path) as live:
        time.sleep(0.5)
        live.confirm()


def test_a_confirmed_run_finishes_its_writes_through_a_takeover_signal(tmp_path: Path):
    with running.sole("checks", "s1", "ACME-1", tmp_path, chain={}) as live:
        live.confirm()
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(0.05)


def test_runs_of_two_kinds_for_one_story_hold_their_own_locks(tmp_path: Path):
    with running.sole("checks", "s1", "ACME-1", tmp_path, chain={}):
        with running.sole("model", "s1", "ACME-1", tmp_path, chain={}) as live:
            live.confirm()


def test_lineage_walks_up_to_the_parent_of_the_group_leader():
    table = {10: 9, 9: 7, 7: 5, 5: 3, 3: 1}
    assert running.walk(table, 10, 7) == [9, 7, 5]


def test_lineage_walks_to_the_root_when_the_leader_is_not_above():
    table = {10: 9, 9: 5, 5: 1}
    assert running.walk(table, 10, 42) == [9, 5]


# The hand's claude process is the last one watched; its own host may exit or upgrade under live runs.
def test_the_topmost_watched_process_is_held_to_being_alive_not_to_its_parent():
    table = {10: 9, 9: 7, 7: 5, 5: 3, 3: 1}
    assert running.watched(table, 10, 7) == {9: 7, 7: 5, 5: None}


def test_a_watched_process_with_no_parent_to_keep_confirms_while_alive(tmp_path: Path):
    with running.sole("checks", "s1", "ACME-1", tmp_path, chain={os.getpid(): None}) as live:
        live.confirm()
