from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Sequence
from pathlib import Path

from deckhand import answers, asks, claims, config, features, fleet, git, launch, ops, queue, reassign, strays, wakes
from deckhand.actions import (
    Action,
    Adopt,
    Attach,
    Flush,
    Launch,
    Leave,
    Post,
    PutDocument,
    Remove,
    Resume,
    Stop,
    Withdraw,
)
from deckhand.linear.client import LinearError
from deckhand.lines import Heard, Waiting
from deckhand.policy import Policy
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.build import DEFAULT_BASE, WORKTREE, branch_of, fetch_origin, make_worktree, worktree_branch
from deckhand.store import Store
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState

UNHEARD = "unheard"
LAUNCHING = "launching:"
MACHINE = "machine"


def unheard(state: LocalState) -> frozenset[int]:
    body = state.get(UNHEARD)
    return frozenset(body["seqs"]) if body is not None else frozenset()


# My claims carry this machine's id, so my other machine's claim at the same version is told apart.
def machine(state: LocalState) -> str:
    found = state.get(MACHINE)
    if found is None:
        found = {"id": secrets.token_hex(8)}
        state.put(MACHINE, found)
    return str(found["id"])


def launching(state: LocalState) -> frozenset[str]:
    return frozenset(key.removeprefix(LAUNCHING) for key in state.keyed(LAUNCHING))


def _protected() -> launch.Protected:
    return launch.protected(config.config_dir(), answers.state_dir())


def argv(name: str, ref: str, clone: Path, worktree: Path, kind: str, runner: git.Runner) -> list[str]:
    plugin = os.environ.get("DECKHAND_PLUGIN_DIR")
    prompt = launch.PROMPTS[kind].format(ref)
    policy, local = Policy.load(clone, runner), config.local()
    hand = launch.hand_settings(ref, clone, worktree, policy, local, _protected(), kind=kind)
    launch.make_hand_input(ref, kind, fresh=True)
    return launch.hand_argv(fleet.qualified(name, local.operator), hand, prompt, Path(plugin) if plugin else None)


def _clone_of(worktree: Path) -> Path:
    clones = config.local().clones.values()
    found = next((clone for clone in clones if worktree.is_relative_to(git.worktree_path(clone, ""))), None)
    if found is None:
        raise Refusal(f"{worktree} is in no clone of {config.config_dir() / config.FILE}; it cannot resume")
    return found


def _one_line(text: str) -> str:
    return "; ".join(line.strip() for line in text.splitlines() if line.strip())


class _Queued(Exception):
    pass


def _heard_not(state: LocalState, seqs: Sequence[int]) -> None:
    pending = {m.seq for m in state.pending()}
    state.put(UNHEARD, {"seqs": sorted((unheard(state) | set(seqs)) & pending)})


class Acts:
    def __init__(
        self,
        state: LocalState,
        records: LocalRecords,
        person: Callable[[], Store],
        runner: git.Runner = git.run,
        app: Callable[[], Store] | None = None,
    ) -> None:
        self._state = state
        self._records = records
        self._person = person
        self._runner = runner
        self._app = app or person
        self._claude_checked = False

    def run(self, action: Action) -> Heard:
        try:
            if isinstance(action, Flush):
                return self._flush(action)
            self._run(action)
        except _Queued:
            return Waiting.CLAIM
        except Refusal as refusal:
            problem = refusal.rule
        except git.GitError as error:
            problem = f"{error.command} failed: {error.stderr_tail}"
        except LinearError as error:
            problem = f"{error.code}: {error.message}"
        except Exception as error:
            problem = type(error).__name__
        else:
            return None
        return f"{fleet.ref_of(action.name)}: {_one_line(problem)}"

    def _run(self, action: Action) -> None:
        if isinstance(action, Launch):
            self._launch(action)
        elif isinstance(action, Resume):
            self._resume(action)
        elif isinstance(action, Post):
            self._post(action)
        elif isinstance(action, Stop):
            self._claude("stop", action.short)
            if action.seqs:
                _heard_not(self._state, action.seqs)
            if action.reassigned:
                self._records.put_record(action.reassigned, reassign.marker(action.reassigned))
        elif isinstance(action, Remove):
            if action.stop:
                self._claude("stop", action.short)
            self._claude("rm", action.short)
        elif isinstance(action, Withdraw):
            self._withdraw(action)
        elif isinstance(action, Adopt):
            self._state.adopt(action.name, action.short, action.session)
        elif isinstance(action, Leave):
            for record in action.records:
                ops.ensure_record(self._app(), action.issue, record)
        elif isinstance(action, Attach):
            self._app().attach(action.issue, action.url, action.title, action.subtitle, dict(action.metadata))
            self._state.put(action.key, {"digest": action.digest})
        elif isinstance(action, PutDocument):
            self._app().put_document(action.id, action.parent, action.title, action.body, project=True)
            self._state.put(action.key, {"digest": action.digest})

    # The lead goes first, since a landed flush deletes the legacy approvals it is read from.
    def _flush(self, action: Flush) -> str | None:
        store = self._person()
        lines = store.lead_missing(action.projects)
        for issue, record in action.shares:
            ops.ensure_record(store, issue, record)
        lines += store.flush(lambda project: features.home(store, project))
        lines += [line for heal in action.heals if (line := strays.heal(store, heal)) is not None]
        return "; ".join(lines) or None

    def _require_claude(self) -> None:
        if not self._claude_checked:
            launch.require_claude(git.call(["claude", "--version"], None, self._runner))
            self._claude_checked = True

    def _claude(self, verb: str, short: str) -> str:
        return git.call(["claude", verb, short], None, self._runner)

    def _read(self) -> fleet.Fleet:
        read = fleet.read_with(self._runner, self._state.hands())
        if read.note:
            raise Refusal(read.note)
        return read

    def _alive(self, name: str, read: fleet.Fleet | None = None) -> fleet.Session | None:
        found = [s for s in (read or self._read()).sessions if s.name == name and fleet.alive(s)]
        return max(found, key=lambda s: s.started_at, default=None)

    def _short(self, name: str, output: str) -> str | None:
        short, _ = launch.backgrounded(output)
        if short is None:
            session = self._alive(name)
            short = session.id if session is not None else None
        return short

    # A first hand-start lands before the claim, so a claim that lands later never reads as held elsewhere.
    def _launch(self, action: Launch) -> None:
        self._require_claude()
        story = action.story
        records = self._app().records(story["id"]) if story is not None else []
        branch = action.name if story is None else worktree_branch(story, records)
        worktree = git.worktree_path(action.clone, branch)
        session = self._alive(action.name)
        # A live hand is adopted as it runs; only a new start must pass the sandbox checks.
        if session is None:
            launch.check_hand(action.clone, worktree, config.local(), _protected())
        kept = action.name in self._state.hands()
        self._state.want(action.name, action.ref, story["id"] if story else "", action.kind, str(worktree))
        row = self._state.hands().get(action.name)
        if session is not None:
            self._state.adopt(action.name, session.id, session.session_id)
            return
        start = None
        if story is None:
            fetch_origin(action.clone, self._runner)
            command = argv(action.name, action.ref, action.clone, worktree, action.kind, self._runner)
            git.worktree_detached(action.clone, action.name, DEFAULT_BASE, self._runner)
        else:
            start = asks.hand_start(story, records, action.kind)
            command = self._claim(action, story, records, branch, start, kept)
            # The old row lasts until the claim lands, so a retried start names the same kept ref.
            if action.backup:
                self._fresh(action, story["id"], worktree)
        output = git.call(command, worktree, self._runner)
        if start is not None:
            ops.ensure_record(self._records, start.subject, start)
        if action.restart and row is not None and row.short:
            self._state.restarted(action.name)
        short = self._short(action.name, output)
        if short is not None:
            self._state.launched(action.name, short)

    # A failed claim takes back what this start made; a queued one keeps it, for this start alone, until it lands.
    def _claim(
        self, action: Launch, story: dict, records: list[Record], branch: str, start: Record, kept: bool
    ) -> list[str]:
        worktree, key = git.worktree_path(action.clone, branch), f"{LAUNCHING}{action.name}"
        saved = self._state.get(key)
        queued = saved if saved is not None and saved.get("backup") == action.backup else None
        made = queued or {
            "row": not kept,
            "start": queue.last_start(records) is None,
            "worktree": not worktree.exists() and not self._branch(action.clone, branch),
            "tracked": branch_of(records, story) is not None,
            "backup": action.backup,
            "clone": str(action.clone),
            "branch": branch,
        }
        tenure = self._tenure(action, story["id"], records, kept and not made["row"])
        owner = True
        try:
            claims.owned(story, action.me)
            owner = False
            make_worktree(self._records, story, action.clone, branch, self._runner, action.backup)
            command = argv(action.name, action.ref, action.clone, worktree, action.kind, self._runner)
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
            raise _Queued
        self._state.drop(key)
        self._records.drop(story["id"], reassign.TRIED, story["id"])
        if action.kind != queue.DRAFT_HAND:
            self._records.put_record(story["id"], reassign.seen(story["id"], version))
        if any(r.kind == reassign.STOPPED for r in self._records.records(story["id"])):
            self._records.drop(story["id"], reassign.STOPPED, story["id"])
        return command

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
    def _withdraw(self, action: Withdraw) -> None:
        made = self._state.get(f"{LAUNCHING}{action.name}")
        if made is not None:
            self._undo(action.name, Path(made["clone"]), action.issue, made["branch"], made)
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
    def _fresh(self, action: Launch, issue: str, worktree: Path) -> None:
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

    # A resumed session keeps the settings, mode and plugin it was launched with.
    def _resume(self, action: Resume) -> None:
        self._require_claude()
        if self._alive(action.name) is not None:
            return
        row = self._state.hands().get(action.name)
        if row is None:
            raise Refusal(f"{action.name} has no hand row, so it cannot be resumed")
        worktree = Path(row.cwd)
        launch.check_hand(_clone_of(worktree), worktree, config.local(), _protected())
        launch.make_hand_input(row.ref, row.kind)
        cwd = Path(action.cwd) if action.cwd else None
        output, note = git.streams(launch.resume_argv(action.session, action.text), cwd, self._runner)
        short = launch.backgrounded(output)[0]
        try:
            self._refuse_new(row.short, short, launch.backgrounded(note)[1] or launch.backgrounded(output)[1])
        except Refusal:
            # A hand that never began a turn spends its restart here, so its next stall reaches the person.
            if action.restart and not row.turn_started:
                self._state.restarted(action.name)
            raise
        self._state.delivered(action.seqs)
        if action.record is not None:
            ops.ensure_record(self._records, action.record.subject, action.record)
        if action.restart:
            self._state.restarted(action.name)
        self._state.resumed(action.name)
        if short is not None:
            self._state.launched(action.name, short)

    # The short a resume prints decides; the copy note decides only when either short is missing.
    def _refuse_new(self, held: str | None, short: str | None, noted: str | None) -> None:
        new = (short if short != held else None) if held and short else noted
        if new is None:
            return
        self._claude("stop", new)
        self._claude("rm", new)
        continued = held or "the hand's session"
        raise Refusal(f"the resume started session {new} instead of continuing {continued}, so {new} is removed")

    def _post(self, action: Post) -> None:
        if self._state.post(action.key, action.name, action.kind, action.body) and action.restart:
            self._state.restarted(action.name)
        answered = f"{wakes.PROMPTED}{action.name}"
        held = self._state.get(answered) if action.key.startswith(wakes.PROMPTED) else None
        if held is not None and action.key == f"{answered}:{held.get('at')}":
            self._state.drop(answered)
        if action.record is not None:
            ops.ensure_record(self._records, action.issue, action.record)
