from __future__ import annotations

import secrets
from collections.abc import Callable
from pathlib import Path

from deckhand import asks, claims, git, ops, queue, reassign, wakes
from deckhand.actions import Launch, Withdraw
from deckhand.linear.client import LinearError
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.build import DEFAULT_BASE, WORKTREE, branch_of, make_worktree
from deckhand.store import Store
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState

LAUNCHING = "launching:"
MACHINE = "machine"


class Queued(Exception):
    pass


# My claims carry this machine's id, so my other machine's claim at the same version is told apart.
def machine(state: LocalState) -> str:
    found = state.get(MACHINE)
    if found is None:
        # The id lives in the state file, so a copy of that file on a second machine gives both one id.
        found = {"id": secrets.token_hex(8)}
        state.put(MACHINE, found)
    return str(found["id"])


def launching(state: LocalState) -> dict[str, dict]:
    return {key.removeprefix(LAUNCHING): saved for key, saved in state.keyed(LAUNCHING).items()}


class Claiming:
    def __init__(
        self, state: LocalState, records: LocalRecords, person: Callable[[], Store], runner: git.Runner
    ) -> None:
        self._state = state
        self._records = records
        self._person = person
        self._runner = runner

    # A failed claim takes back what this start made; a queued one keeps it, for this start alone, until it lands.
    def claim(
        self,
        action: Launch,
        story: dict,
        records: list[Record],
        branch: str,
        start: Record,
        kept: bool,
        command: Callable[[], list[str]],
    ) -> list[str]:
        worktree, key = git.worktree_path(action.clone, branch), f"{LAUNCHING}{action.name}"
        saved = self._state.get(key)
        queued = saved if saved is not None and saved.get("backup") == action.backup else None
        # A start from before a reshape still marks this machine as the holder, so only a first start is undone.
        made = queued or {
            "row": not kept,
            "start": not any(r.kind == asks.HAND_START for r in records),
            "worktree": not worktree.exists() and not self._branch(action.clone, branch),
            "tracked": branch_of(records, story) is not None,
            "backup": action.backup,
            "clone": str(action.clone),
            "branch": branch,
            "project": story["project"],
        }
        tenure = self._tenure(action, story["id"], records, kept and not made["row"])
        owner = True
        try:
            claims.owned(story, action.me)
            owner = False
            make_worktree(self._records, story, action.clone, branch, self._runner, action.backup)
            built = command()
            if made["start"]:
                ops.ensure_record(self._records, story["id"], start)
            person = self._person()
            name, here = person.viewer()["name"], machine(self._state)
            owner = True
            version = claims.claim(person, story, action.me, name, branch, action.kind, tenure, here)
        except Refusal as refusal:
            if action.backup:
                self._records.put_record(story["id"], reassign.marker(story["id"], action.backup))
            self._undo(action.name, action.clone, story["id"], branch, made)
            # My queued claim and its assign may still land, so the story must not read as held by my other machine.
            if queued is not None and not owner:
                mark = reassign.tried_at(story["id"], queued["version"], machine(self._state))
                self._records.put_record(story["id"], mark)
            raise Refusal(refusal.rule + self._kept(action)) from None
        except (LinearError, git.GitError) as error:
            if queued is None:
                self._undo(action.name, action.clone, story["id"], branch, made)
            if isinstance(error, git.GitError):
                raise
            # The assign may have landed unanswered, so the story must not read as held by my other machine.
            self._records.put_record(story["id"], reassign.tried(story["id"], records))
            raise LinearError(error.code, error.message + self._kept(action)) from None
        # Others must see the claim before a hand starts, so no record of its tenure is written unstamped.
        landed = claims.latest(person.records(story["id"]), draft=action.kind == queue.DRAFT_HAND)
        if landed is None or landed.data.get("by") != action.me or landed.seq < version:
            self._state.put(key, made | {"version": version})
            raise Queued
        self._state.drop(key)
        self._records.drop(story["id"], reassign.TRIED, story["id"])
        if action.kind != queue.DRAFT_HAND:
            self._records.put_record(story["id"], reassign.seen(story["id"], version))
        if any(r.kind == reassign.STOPPED for r in self._records.records(story["id"])):
            self._records.drop(story["id"], reassign.STOPPED, story["id"])
        return built

    def _undo(self, name: str, clone: Path, issue: str, branch: str, made: dict) -> None:
        self._state.drop(f"{LAUNCHING}{name}")
        self._records.drop(issue, reassign.TRIED, issue)
        if made["row"]:
            self._state.forget(name)
        if made["start"]:
            self._records.drop(issue, asks.HAND_START, issue)
        if made["worktree"]:
            self._unmake(clone, git.worktree_path(clone, branch), branch, issue, made["tracked"])

    # A row this launch made goes with it, so only a row kept from before is marked as left.
    def withdraw(self, action: Withdraw) -> None:
        key = f"{LAUNCHING}{action.name}"
        made = self._state.get(key)
        # A saved launch that names no clone and branch cannot say what it made, so it is dropped untouched.
        if made is not None and not ({"clone", "branch"} <= made.keys()):
            self._state.drop(key)
        elif made is not None:
            self._undo(action.name, Path(made["clone"]), action.issue, made["branch"], made)
            # A queued claim and its assign may still land, so the story must not read as held by my other machine.
            if "version" in made:
                mark = reassign.tried_at(action.issue, made["version"], machine(self._state))
                self._records.put_record(action.issue, mark)
        if action.mark and action.name in self._state.hands():
            self._records.put_record(action.issue, reassign.marker(action.issue))

    # A row kept here, or a visible claim of mine, continues a tenure; a story that came back starts one new tenure.
    def _tenure(self, action: Launch, issue: str, records: list[Record], kept: bool) -> int:
        latest = claims.latest(records)
        mine = latest is not None and latest.data.get("by") == action.me
        if not action.backup:
            return claims.next_tenure(records, fresh=not (kept or mine))
        found, visible = reassign.started(self._records.records(issue)).get("next"), claims.tenure(records) or 0
        reuse = type(found) is int and (found > visible or (mine and found == visible))
        tenure = found if reuse else claims.next_tenure(records, fresh=True)
        self._records.put_record(issue, reassign.marker(issue, action.backup, tenure))
        return tenure

    def _kept(self, action: Launch) -> str:
        if not action.backup or not reassign.exists(action.clone, action.backup, self._runner):
            return ""
        return f"; earlier local work is kept at {action.backup}"

    # A fresh hand reads its contexts, so only a branch behind main still needs a message.
    def fresh(self, action: Launch, issue: str, worktree: Path) -> None:
        old = self._state.pending(action.name)
        if old:
            self._state.ack(action.name, old[-1].seq)
        self._state.forget(action.name)
        self._state.want(action.name, action.ref, issue, action.kind, str(worktree))
        behind = ["git", "merge-base", "--is-ancestor", DEFAULT_BASE, "HEAD"]
        if self._runner(behind, worktree, None).returncode != 0:
            self._state.post(f"sync:{action.backup}", action.name, wakes.SYNC, wakes.behind_body())

    def _branch(self, clone: Path, branch: str) -> bool:
        command = ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
        return self._runner(command, clone, None).returncode == 0

    def _unmake(self, clone: Path, worktree: Path, branch: str, issue: str, tracked: bool) -> None:
        self._runner(["git", "worktree", "remove", str(worktree)], clone, None)
        self._runner(["git", "branch", "-D", branch], clone, None)
        if not tracked:
            self._records.drop(issue, WORKTREE, issue)
