from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from deckhand import (
    answers,
    chores,
    claims,
    clock,
    close,
    crew,
    deadline,
    decisions,
    dialogs,
    features,
    fleet,
    gaps,
    gh,
    git,
    hand_pins,
    later,
    ops,
    pins,
    planning,
    projects,
    queue,
    review,
    settings,
    signoff,
    spikes,
    stalls,
    timebox,
    timing,
    tuicr,
    wakes,
    watch,
    wording,
)
from deckhand import chat as chats
from deckhand.answers import Answer
from deckhand.linear.client import LinearError
from deckhand.questions import as_tool_input
from deckhand.records import Record, iso
from deckhand.ref import Ref
from deckhand.step import Refusal, hand_role, register, team_key
from deckhand.steps import signoff as signing
from deckhand.steps.build import Located, StoryStep
from deckhand.steps.captain import say_again
from deckhand.store import Store, shared
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

USAGE = (
    "decide takes [--team-key KEY] on both verbs; context KIND SUBJECT [--story REF ...] [--json],"
    " the SUBJECT a feature id, a story or a decision item's text,"
    " finding takes a story or, for a feature finding, the feature id, and --finding ID,"
    " after-merge takes a story and --item N, question takes its id and one --story,"
    " config-edit takes a story and --item ID, stalled takes a story or a spike's key,"
    " review-cap takes a story and --stage plan|branch, or the feature id and --stage feature,"
    " sign-off, second-sign-off and tuicr take a story, prompt takes the session id a hand runs as,"
    " crew-join, budget, priority, cut and close take the feature id, spike-box takes the spike's key,"
    " check-offer takes the class;"
    " apply NONCE"
)


def _parse(args: list[str]) -> dict:
    found: dict = {"stories": [], "json": False, "words": []}
    rest = iter(args)
    for arg in rest:
        if arg == "--json":
            found["json"] = True
        elif arg in ("--story", "--team-key", "--finding", "--item", "--stage"):
            value = next(rest, "")
            if arg == "--story":
                found["stories"].append(value)
            else:
                found[arg[2:].replace("-", "_")] = value
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    return found


PROJECT_KINDS, CLOSE_KINDS = timing.PROJECT_KINDS, timing.CLOSE_KINDS
PINNED = {clock.BUDGET: clock.budget_pin, projects.PRIORITY: projects.priority_pin}
MADE = {clock.BUDGET: clock.made, projects.PRIORITY: projects.made}
UNTIMED = "the answer time is not recorded, since Linear could not be reached; the hand is still nudged"
UNMARKED = "the drafted sections still read as not approved; the owner's engine marks them on its next read"


def _made(store: Store, pending: decisions.Pending, team: str, by: str, now: datetime, answer: str) -> dict:
    if pending.kind == signoff.KIND:
        return claims.stamp(store.records(pending.stories[0]))
    # A feature a cut retired keeps its project, so the same answer can finish what a failure left.
    if pending.kind == deadline.KIND:
        project = store.project(pending.subject)
        if project is None:
            raise Refusal(f"no feature {pending.subject} is left to cut")
        return deadline.made(store, team, features.load(store, project), answer, by, pending.nonce, now)
    if pending.kind in MADE:
        return MADE[pending.kind](store, team, pending.subject, answer)
    if pending.kind == timebox.KIND:
        timebox.unanswered(store, spikes.feature_of(store, team, by, pending.subject), pending.subject)
        with LocalState(default_path()) as rows:
            timebox.made(rows, pending.subject, answer)
        return {}
    if pending.kind == close.OFFER:
        held = store.records(settings.issue_id(team))
        return {"project": close.make_check(store, team, pending.subject, held)} if answer == close.MAKE else {}
    if pending.kind != chores.AFTER:
        return {}
    story = store.issue(pending.stories[0])
    records, n = store.records(story["id"]), int(pending.subject.rpartition(":")[2])
    if answer != chores.MAKE_STORY:
        chores.unmake_story(store, team, story, n)
        return {}
    text = chores.after_items(records, story["id"])[n - 1]
    _, left = chores.after_status(records, story["id"], n, text)
    why = str(left.data.get("why", "")) if left is not None else ""
    return {"project": chores.make_story(store, team, story, n, text, why)}


@register("decide")
class Decide(StoryStep):
    role = "person"

    def __init__(
        self,
        store: Store | None = None,
        runner: git.Runner = git.run,
        repo: Path | None = None,
        *,
        me: Callable[[], str] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        super().__init__(store, runner, repo, me=me)
        self._now = now

    def context(self, args: list[str]) -> None:
        if hand_role():
            raise Refusal("a hand never decides; record a question with ask apply REF --file QUESTION.json and stop")
        parsed, self._args = _parse(args), args
        if len(parsed["words"]) != 2:
            raise Refusal(f"context takes KIND and SUBJECT; {USAGE}")
        kind, subject = parsed["words"]
        if kind in (*PROJECT_KINDS, *CLOSE_KINDS):
            _no_flags(kind, parsed)
        if kind == queue.PROMPT:
            self._ask(kind, hand_pins.prompt_pin(subject, USAGE, self._story_gap), parsed["json"])
            return
        store = self._store_for_run()
        if kind == stalls.STALLED and not _a_ref(subject):
            spikes.feature_of(store, team_key(parsed), self.viewer(), subject)
            self._ask(kind, hand_pins.stalled_spike(subject), parsed["json"])
            return
        if kind == crew.JOIN:
            feature = features.of_project(store, team_key(parsed), subject)
            self._ask(kind, pins.join_pin(store, feature, self.viewer()), parsed["json"])
            return
        if kind == timebox.KIND:
            feature = spikes.feature_of(store, team_key(parsed), self.viewer(), subject)
        else:
            feature = _feature(store, team_key(parsed), kind, subject, parsed)
        if feature is None:
            raise Refusal("no feature is open")
        if kind in PINNED:
            self._ask(kind, PINNED[kind](team_key(parsed), feature, self._now()), parsed["json"])
            return
        if kind in CLOSE_KINDS:
            held = store.records(settings.issue_id(team_key(parsed)))
            found = close.pin(held, team_key(parsed), feature, self.viewer()) if kind == close.KIND else None
            self._ask(kind, found or close.offer_pin(held, team_key(parsed), subject), parsed["json"])
            return
        if kind == deadline.KIND:
            self._ask(kind, deadline.pin(store, team_key(parsed), feature, self._now()), parsed["json"])
            return
        if kind == features.APPROVAL:
            decisions.crew_approves(feature, self.viewer())
        at_head = kind in (signoff.KIND, signoff.IN_TUICR)
        at, repo = self._head(subject, team_key(parsed), kind == signoff.KIND) if at_head else (None, "")
        at = self._second(subject, team_key(parsed)) if kind == signoff.SECOND else at
        link = signing.pull_request_url(at, self._runner) if at is not None else ""
        pin = pins.pin(
            store,
            team_key(parsed),
            feature,
            kind,
            subject,
            parsed["stories"],
            parsed.get("finding", ""),
            parsed.get("item"),
            parsed.get("stage", ""),
            at.head if at is not None and at.head else "",
            link,
            signing.told(at, self._runner) if at is not None and kind == signoff.IN_TUICR else (),
        )
        self._ask(kind, pin, parsed["json"], repo)

    def _ask(self, kind: str, pin: decisions.Pin, as_json: bool, repo: str = "") -> None:
        pin = replace(pin, words=chats.offered(kind), item=later.about(kind, self._args, pin))
        question = decisions.make_question(kind, pin)
        chat = wording.chat(kind, pin)
        shown = iso(int(self._now().timestamp() * 1000))
        decisions.save_pending(question, replace(pin, chat=chat), answers.state_dir(), repo, shown)
        tool_input = as_tool_input(question)
        if as_json:
            print(json.dumps({"chat": chat, "nonce": question.nonce, "tool_input": tool_input}, indent=2))
            return
        print("chat:")
        for line in chat:
            print(line)
        print(f"nonce: {question.nonce}")
        print(json.dumps(tool_input, indent=2))

    # A story hand's last permission gap lives in Linear, so an unreachable store leaves only the attach line.
    def _story_gap(self, ref: str) -> Record | None:
        try:
            store = self._store_for_run()
            id = ops.issue_id_or_none(store, ref)
            return gaps.latest(store.records(id)) if id else None
        except (LinearError, Refusal):
            return None

    # A repository gh cannot name leaves the sign-off unmirrored rather than unsigned.
    def _head(self, ref: str, team_key: str, named: bool) -> tuple[Located, str]:
        at = self.locate(ref, team_key)
        if at.head is None:
            raise Refusal(f"{at.story['identifier']} has no worktree on this machine to sign off")
        if not named:
            return at, ""
        try:
            repo = gh.repo_name(at.clone, self._runner)
        except (gh.GhError, ValueError, KeyError):
            repo = ""
        return at, repo

    # Read before any write, so a Done whose comments cannot be read records nothing.
    def _change(self, store: Store, pending: decisions.Pending, state: Path, by: str, team: str) -> Record | None:
        found = decisions.check(pending, state)
        if found.answer not in (signoff.DONE, signoff.SEND_WORDS):
            return None
        at = self.locate(pending.stories[0], team)
        built = signoff.built_for(at.records, at.story["id"], pending.version)
        if at.path is None or built is None:
            raise Refusal(f"{pending.key} has no tuicr review of {pending.version[:12]} on this machine to read")
        try:
            said = tuicr.person_comments(at.path, built, self._runner)
        except (git.GitError, ValueError):
            raise Refusal(f"the tuicr comments on {pending.key} cannot be read; answer again once tuicr runs") from None
        words = pending.words.splitlines() if found.answer == signoff.SEND_WORDS else []
        note = "\n".join([*words, *map(tuicr.comment_line, said)])
        return decisions.change_request(store, pending, by, found.session_id, note) if note else None

    # A second signer may work from another clone, so a story it cannot locate only loses its link.
    def _second(self, ref: str, team: str) -> Located | None:
        try:
            return self.locate(ref, team)
        except Refusal:
            return None

    def _viewer(self) -> tuple[str, str]:
        found = self._stores("person").viewer()
        return (self._me() if self._me is not None else found["id"]), found["name"]

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        if len(parsed["words"]) != 1:
            raise Refusal(f"apply takes NONCE; {USAGE}")
        nonce = parsed["words"][0]
        state = answers.state_dir()
        pending = decisions.load_pending(nonce, state)
        if pending.kind == queue.PROMPT or (pending.kind == stalls.STALLED and not pending.stories):
            found = _prompted(pending, state) if pending.kind == queue.PROMPT else _spike_stall(pending, state)
            try:
                by, _ = self._viewer()
                acted = found.answer in (signoff.DONE, stalls.RESTART, stalls.LEAVE)
                timing.record(self._store_for_run(), pending, found, acted, by, _team_or_none(parsed))
            except LinearError:
                print(UNTIMED)
            return
        store = self._store_for_run()
        by, name = self._viewer()
        change = self._change(store, pending, state, by, team_key(parsed)) if pending.kind == signoff.IN_TUICR else None
        made = partial(_made, store, pending, team_key(parsed), by, self._now())
        recorded = decisions.decide(store, pending, state, by, name, made=made)
        timing.record(store, pending, decisions.check(pending, state), recorded, by, team_key(parsed))
        if recorded:
            decisions.pending_path(nonce, state).unlink(missing_ok=True)
            if pending.kind == features.APPROVAL:
                with LocalState(default_path()) as rows:
                    rows.drop(watch.HOLD)
                try:
                    _mark(store, pending, name)
                except LinearError:
                    print(UNMARKED)
            print(f"done: recorded {pending.kind} for {pending.subject} on {_where(pending)}")
            if change is not None:
                ops.ensure_record(store, change.subject, change)
                print(f"done: {pending.key} waits on its hand's change; sign-off is asked again when the hand stops")
            elif pending.kind == signoff.IN_TUICR:
                print(f"next: decide context sign-off {pending.key}")
            return
        decisions.pending_path(nonce, state).unlink(missing_ok=True)
        found = answers.find(nonce, pending.question, state)
        print(f"done: answered {found.answer if found else ''}, no {pending.kind} recorded")
        later.answered(found, pending.item)
        say_again(found)


# A story finding names its story by REF, which is never a project id, so it asks Linear nothing.
def _a_ref(subject: str) -> bool:
    try:
        Ref.parse(subject)
    except ValueError:
        return False
    return True


def _feature(store: Store, team: str, kind: str, subject: str, parsed: dict) -> features.Feature | None:
    pins.check_arguments(kind, parsed["stories"])
    if kind in (*PROJECT_KINDS, close.KIND):
        return features.of_project(store, team, subject)
    if kind == close.OFFER:
        return features.of_project(store, team, close.newest(store.records(settings.issue_id(team)), subject))
    if kind in shared.FEATURE_KINDS or (kind == review.CAP_DECISION and parsed.get("stage") == "feature"):
        return features.of_project(store, team, subject)
    if kind == "finding" and not _a_ref(subject) and features.started_features(store, team, [subject]):
        return features.of_project(store, team, subject)
    if kind in pins.STORY_ARGUMENT:
        return features.owning(store, team, parsed["stories"][0])
    return features.owning(store, team, subject)


def _mark(store: Store, pending: decisions.Pending, name: str) -> None:
    project = store.project(pending.subject)
    feature = features.load(store, project) if project is not None else None
    if feature is not None and feature.version == pending.version:
        planning.mark_project(store, pending.subject, name, feature.sections)


def _no_flags(kind: str, parsed: dict) -> None:
    given = (["--story"] if parsed["stories"] else []) + [f"--{n}" for n in ("finding", "item", "stage") if n in parsed]
    if given:
        raise Refusal(f"{', '.join(given)} does not apply to {kind}, which takes only its subject")


def _where(pending: decisions.Pending) -> str:
    if pending.kind == timebox.KIND:
        return "the spike's time box"
    if pending.kind in (*shared.TEAM_KINDS, projects.PRIORITY):
        return "the team's settings issue"
    if pending.kind in shared.FEATURE_KINDS:
        return (pending.story_labels or pending.stories)[0]
    return f"{len(pending.stories)} stories"


def _spike_stall(pending: decisions.Pending, state: Path) -> Answer:
    found = decisions.check(pending, state)
    with LocalState(default_path()) as rows:
        row = rows.hands().get(fleet.spike_name(pending.subject))
        if row is None or stalls.spike_version(row) != pending.version:
            raise Refusal(f"the hand of spike {pending.subject} changed since it was asked; run decide context again")
        if found.answer == stalls.RESTART:
            rows.rearmed(fleet.spike_name(pending.subject))
        elif found.answer == stalls.LEAVE:
            key = timebox.ROW.format(key=pending.subject)
            rows.put(key, (rows.get(key) or {}) | {"stopped": True})
    decisions.pending_path(pending.nonce, state).unlink(missing_ok=True)
    print(f"done: answered {found.answer} for the spike {pending.subject}")
    return found


# The engine posts the hand its nudge from this row once the prompt clears, since an interrupted turn runs no Stop hook.
def _prompted(pending: decisions.Pending, state: Path) -> Answer:
    found = decisions.check(pending, state)
    at = iso(int(found.at * 1000))
    held = {signoff.DONE: (f"{wakes.PROMPTED}{pending.subject}", {"short": pending.version, "at": at})}
    held[signoff.LATER] = (f"{fleet.LATER}{pending.version}", {"at": at})
    if found.answer in held:
        with LocalState(default_path()) as rows:
            rows.put(*held[found.answer])
    decisions.pending_path(pending.nonce, state).unlink(missing_ok=True)
    print(f"done: answered {found.answer} for {pending.label}")
    say_again(found, dialogs.DESCRIPTIONS[queue.PROMPT][-1])
    return found


def _team_or_none(parsed: dict) -> str:
    try:
        return team_key(parsed)
    except Refusal:
        return ""
