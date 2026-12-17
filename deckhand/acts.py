from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from deckhand import (
    answers,
    asks,
    behind,
    chores,
    claiming,
    clone_items,
    close,
    config,
    cuts,
    features,
    fleet,
    gh,
    git,
    idle,
    launch,
    merged,
    ops,
    planning,
    projects,
    reassign,
    seeding,
    spikes,
    starts,
    strays,
    wakes,
)
from deckhand.actions import (
    Action,
    Adopt,
    Attach,
    CheckFloor,
    Close,
    ClosePull,
    Flush,
    Launch,
    Leave,
    MarkApproved,
    Post,
    ProjectStatus,
    PutDocument,
    Remove,
    Resume,
    RetireMerge,
    Seed,
    SettleMerge,
    Stop,
    Withdraw,
)
from deckhand.linear.client import LinearError
from deckhand.lines import START_RETRY, Floor, Heard, Said, Waiting
from deckhand.policy import Policy
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.build import DEFAULT_BASE, fetch_origin, worktree_branch
from deckhand.store import Store
from deckhand.store.local import LocalRecords
from deckhand.store.state import LocalState

UNHEARD = "unheard"
SETTLE = "merge-checked:"
SETTLE_EVERY = timedelta(minutes=1)
# Claude Code's own words when it refuses a start in a folder the person has not trusted.
NOT_TRUSTED = "workspace not trusted"
STARTS = "claude --bg"


def unheard(state: LocalState) -> frozenset[int]:
    body = state.get(UNHEARD)
    return frozenset(body["seqs"]) if body is not None else frozenset()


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


def _label(name: str) -> str:
    ref = fleet.ref_of(name)
    return f"the {spikes.name(answers.state_dir(), ref)} spike" if name.startswith(fleet.SPIKE) else ref


def _one_line(text: str) -> str:
    return "; ".join(line.strip() for line in text.splitlines() if line.strip())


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
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        fresh: Callable[[], None] = lambda: None,
    ) -> None:
        self._state = state
        self._records = records
        self._person = person
        self._runner = runner
        self._app = app or person
        self._now = now
        self._fresh = fresh
        self._claude_checked = False
        self._claims = claiming.Claiming(state, records, person, runner)

    def run(self, action: Action) -> Heard:
        self._fresh()
        try:
            if isinstance(action, Flush):
                return self._flush(action)
            said = self._run(action)
        except claiming.Queued:
            return Waiting.CLAIM
        except launch.BelowFloor as refusal:
            return Floor(f"{fleet.ref_of(action.name)}: {_one_line(refusal.rule)}", refusal.rule)
        except Refusal as refusal:
            problem = refusal.rule
        except git.GitError as error:
            # A start Claude Code refused is retried on its own, so its raw text would only alarm the person.
            if isinstance(action, Launch | Resume) and error.command == STARTS:
                if NOT_TRUSTED not in error.stderr_tail.lower():
                    starts.failed(self._state, action.name, _label(action.name), error.stderr_tail)
                return START_RETRY.format(_label(action.name))
            problem = f"{error.command} failed: {error.stderr_tail}"
        except LinearError as error:
            problem = f"{error.code}: {error.message}"
        except Exception as error:
            problem = type(error).__name__
        else:
            if isinstance(action, Launch | Resume | Adopt):
                starts.started(self._state, action.name)
            return said
        return f"{fleet.ref_of(action.name)}: {_one_line(problem)}"

    def _run(self, action: Action) -> Said | None:
        if isinstance(action, Launch):
            self._launch(action)
        elif isinstance(action, Resume):
            self._resume(action)
        elif isinstance(action, Post):
            self._post(action)
        elif isinstance(action, Stop):
            self._stop(action)
            if action.seqs:
                _heard_not(self._state, action.seqs)
            if action.reassigned:
                self._records.put_record(action.reassigned, reassign.marker(action.reassigned))
        elif isinstance(action, Remove):
            if action.stop:
                self._claude("stop", action.short)
            self._claude("rm", action.short)
        elif isinstance(action, Withdraw):
            self._claims.withdraw(action)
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
        elif isinstance(action, MarkApproved):
            planning.mark_project(self._app(), action.project, action.approver, dict(action.sections))
            self._state.put(action.key, {"digest": action.digest})
        elif isinstance(action, ProjectStatus):
            projects.advance(self._app(), action.project, action.kind)
            self._state.put(action.key, {"digest": action.digest})
        elif isinstance(action, ClosePull):
            return self._close_pull(action)
        elif isinstance(action, SettleMerge):
            return self._settle(action)
        elif isinstance(action, RetireMerge):
            story = next(iter(self._app().issues([action.story])), None)
            if story is not None:
                merged.retire(self._app(), story)
        elif isinstance(action, Close):
            notes = close.write(self._app(), action.team, action.feature, self._now())
            return Said("; ".join(notes)) if notes else None
        elif isinstance(action, Seed):
            seeding.run(self._records, action, self._runner)
        elif isinstance(action, CheckFloor):
            self._claude_checked = False
            self._require_claude()
        return None

    # GitHub is asked at most once a minute per story, since a signed story may wait on its checks for long.
    def _settle(self, action: SettleMerge) -> Said | None:
        key, now = f"{SETTLE}{action.story}", self._now()
        last = (self._state.get(key) or {}).get("at", "")
        if last and timedelta(0) <= now - datetime.fromisoformat(last) < SETTLE_EVERY:
            return None
        self._state.put(key, {"at": now.isoformat()})
        store = self._app()
        story, records = next(iter(store.issues([action.story])), None), store.records(action.story)
        if story is None:
            return None
        named = merged.repo_of(story, records) or action.clone is None
        repo = "" if named or action.clone is None else gh.repo_name(action.clone, self._runner)
        found = merged.find(store, story, records, action.branch, self._runner, repo)
        if found is None:
            return None
        merged.settle(store, story, found)
        return Said(merged.drift(merged.view(story, store.records(action.story))) or f"{action.ref} merged on GitHub")

    def _close_pull(self, action: ClosePull) -> Said | None:
        found = gh.close_pr(action.branch, gh.repo_name(action.clone, self._runner), self._runner)
        closed = Record(cuts.PULL_CLOSED, action.branch, action.branch, chores.ENGINE, {})
        ops.ensure_record(self._records, action.story, closed)
        if found is None or found.get("isDraft"):
            return None
        ready = f"pull request #{found['number']} is not a draft and stays open for you to close or merge"
        return Said(f"{action.ref} was cut from {action.feature}; {ready}")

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
            built = partial(argv, action.name, action.ref, action.clone, worktree, action.kind, self._runner)
            command = self._claims.claim(action, story, records, branch, start, kept, built)
            # The old row lasts until the claim lands, so a retried start names the same kept ref.
            if action.backup:
                self._claims.fresh(action, story["id"], worktree)
        since = self._state.stamp()
        output = self._start(action.clone, command, worktree)[0]
        if start is not None:
            ops.ensure_record(self._records, start.subject, start)
        if action.restart and row is not None and row.short:
            self._state.restarted(action.name)
        short = self._short(action.name, output)
        if short is not None:
            self._state.launched(action.name, short, since)

    # The untrusted row is the one place a trust refusal is kept; deckhand never accepts trust itself.
    def _start(self, clone: Path, argv: list[str], cwd: Path | None) -> tuple[str, str]:
        key = f"{clone_items.UNTRUSTED}{clone}"
        try:
            found = git.streams(argv, cwd, self._runner)
        except git.GitError as error:
            if NOT_TRUSTED in error.stderr_tail.lower():
                self._state.put(key, {})
            raise
        self._state.drop(key)
        return found

    # A hand that cannot be stopped can never start again, so its restart is spent and it reaches the person.
    def _stop(self, action: Stop) -> None:
        if action.why != idle.UNSTARTED:
            self._claude("stop", action.short)
            return
        try:
            self._claude("stop", action.short)
            if any(s.id == action.short and s.state == fleet.WORKING for s in self._read().sessions):
                raise Refusal(f"{action.short} is still listed working after claude stop")
        except (git.GitError, Refusal):
            self._state.restarted(action.name)
            raise

    # A resumed session keeps the settings, mode and plugin it was launched with.
    def _resume(self, action: Resume) -> None:
        self._require_claude()
        if self._alive(action.name) is not None:
            return
        row = self._state.hands().get(action.name)
        if row is None:
            raise Refusal(f"{action.name} has no hand row, so it cannot be resumed")
        worktree = Path(row.cwd)
        clone = _clone_of(worktree)
        launch.check_hand(clone, worktree, config.local(), _protected())
        launch.make_hand_input(row.ref, row.kind)
        cwd = Path(action.cwd) if action.cwd else None
        since = self._state.stamp()
        output, note = self._start(clone, launch.resume_argv(action.session, action.text), cwd)
        short = launch.backgrounded(output)[0]
        try:
            self._refuse_new(row.short, short, launch.backgrounded(note)[1] or launch.backgrounded(output)[1])
        except Refusal:
            # A restart is spent once per stop, so a hand that only ever resumes into a copy reaches the person.
            if action.restart:
                self._state.restarted(action.name)
            raise
        self._state.delivered(action.seqs)
        if action.record is not None:
            ops.ensure_record(self._records, action.record.subject, action.record)
        if action.restart:
            self._state.restarted(action.name)
        self._state.resumed(action.name, since)
        if short is not None:
            self._state.launched(action.name, short, since)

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
        if action.clash and not behind.clashes(self._state, action.key, action.clash, self._now(), self._runner):
            return
        if self._state.post(action.key, action.name, action.kind, action.body) and action.restart:
            self._state.restarted(action.name)
        answered = f"{wakes.PROMPTED}{action.name}"
        held = self._state.get(answered) if action.key.startswith(wakes.PROMPTED) else None
        if held is not None and action.key == f"{answered}:{held.get('at')}":
            self._state.drop(answered)
        if action.record is not None:
            ops.ensure_record(self._records, action.issue, action.record)
