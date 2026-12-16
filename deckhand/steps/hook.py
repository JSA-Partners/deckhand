from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from deckhand import (
    answers,
    blocked,
    chat,
    commandline,
    decisions,
    dialogs,
    features,
    fleet,
    gaps,
    launch,
    ops,
    records,
    screen,
    spec,
    unanswered,
)
from deckhand.later import lift
from deckhand.step import hand_role, own_ref, register, team_key
from deckhand.steps.build import StoryStep
from deckhand.steps.captain import Captain
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from deckhand.watch import HOLD

CAPTAIN_DENIED = "the captain runs deckhand commands only; check the fact with Read, Grep or Glob, or ask a spike"
BASH_DENIED = (
    "the captain runs deckhand commands only: deckhand, then words of letters, digits and _./:=@,+%-,"
    " 'single-quoted' text or \"double-quoted\" text without $ ` \\ !, separated by spaces;"
    " check the fact with Read, Grep or Glob, or ask a spike"
)
# Quoted text is printable ASCII, and double quotes also leave out $ ` \ ! since bash expands them there.
BARE = re.compile(r"""deckhand(?: +(?:[A-Za-z0-9_./:=@,+%-]+|'[ -&(-~]*'|"[ #%-\[\]-_a-~]*"))*""")
AWAY = (
    "a hand's shell starts and ends each command at its worktree root, {}: run the command from there without cd,"
    ' a test script by its path relative to the worktree, such as sh tests/name_test.sh; echo "exit=$?",'
    " and a command that must run in a folder of the worktree as sh -c 'cd folder && command';"
    " quote the word 'cd' where it is only text"
)
CHAINED = (
    "run each deckhand command as its own Bash call: a deckhand call redirected, piped, prefixed, holding"
    " a $( or backtick, or chained with anything but another deckhand call is not exempt from the sandbox,"
    " where deckhand cannot run"
)
FETCH_DENIED = "a hand's WebFetch reaches only the sandbox domains in .claude/deckhand.toml: {}"
ANSWERS_SET = "a deckhand dialog is asked with no answers filled in; pass decide context's JSON unchanged"
CHANGED = "{} differs from the pending question; pass decide context's JSON unchanged"
UNPENDING = "no deckhand question is pending with this text; run decide context again"
WORDS_CHANGED = "what you said in chat changed; run decide context again"
NO_TOOL_USE_ID = "this Claude Code sends no tool_use_id to hooks; update Claude Code"
POINTERS = {launch.STORY: spec.pointer, launch.DRAFT: spec.draft_pointer}
NOTIFICATION = "Notification"
PROMPTS = ("permission_prompt", "elicitation_dialog")
COVERED = 30.0
USAGE = (
    "hook apply answer|ask|bash|fetch|permission|prompt|violation reads one hook event as JSON on stdin; "
    "hook apply session reads one in the captain role and none for a hand"
)


def _read() -> dict:
    data = json.loads(sys.stdin.read())
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


# Unreadable input still ends the turn, so it counts as a clean stop.
def _stopped() -> tuple[bool, str]:
    try:
        found = _read()
    except ValueError:
        return False, ""
    error = found.get("error")
    return found.get("hook_event_name") == "StopFailure", error if isinstance(error, str) else ""


# Unreadable input still starts the captain, so it counts as a fresh start.
def _start() -> dict:
    try:
        return _read()
    except ValueError:
        return {"source": "startup"}


# Every session runs this hook, so a dialog is deckhand's by a pending line, or in the captain by its chip.
def _denied(hook_input: dict, state: Path) -> tuple[str | None, list[str]]:
    tool_input = hook_input.get("tool_input") or {}
    captain = os.environ.get("DECKHAND_ROLE") == "captain"
    nonces: list[str] = []
    exact_ones: list[decisions.Pending] = []
    differs: list[str] = []
    unpending = False
    for item in tool_input.get("questions") or []:
        same = decisions.asked(str(item.get("question", "")), state)
        exact = next((p for p in same if decisions.changed(item, p) is None), None)
        if exact is not None:
            nonces.append(exact.nonce)
            exact_ones.append(exact)
        elif same:
            differs.append(str(decisions.changed(item, same[0])))
        elif captain and item.get("header") in dialogs.HEADERS.values():
            unpending = True
    if (nonces or differs or unpending) and "answers" in tool_input:
        return ANSWERS_SET, []
    if differs:
        return CHANGED.format(differs[0]), []
    if unpending:
        return UNPENDING, []
    if nonces and not answers.valid_tool_use_id(hook_input.get("tool_use_id")):
        return NO_TOOL_USE_ID, []
    if captain and _words_changed(hook_input, _carrying(exact_ones)):
        return WORDS_CHANGED, []
    if captain and nonces and unanswered.refuses(hook_input.get("transcript_path"), hook_input.get("tool_use_id")):
        return unanswered.REASON, []
    return None, nonces


def _carrying(found: list[decisions.Pending]) -> list[decisions.Pending]:
    return [p for p in found if p.kind in dialogs.WORDS and not decisions.conversed(p.kind, p)]


# The words are read again from the session that shows the dialog, and its path is kept for the next context.
def _words_changed(hook_input: dict, carrying: list[decisions.Pending]) -> bool:
    path = hook_input.get("transcript_path")
    if not carrying or not isinstance(path, str) or not path:
        return False
    if all(chat.carried(path, p.kind, p.key) == p.words for p in carrying):
        return False
    chat.keep(hook_input.get("session_id"), path)
    return True


def _ask(hook_input: dict) -> None:
    state = answers.state_dir()
    reason, nonces = _denied(hook_input, state)
    if reason is not None:
        _pre_tool_denial(reason)
    for nonce in nonces:
        answers.bind(hook_input["tool_use_id"], nonce, state)
    # The dialog carries its own lines: the focus view hides what the captain says while a dialog is open.
    shown = {p.question: _shown(p, state) for p in (decisions.load_pending(nonce, state) for nonce in nonces)}
    if any(text != question for question, text in shown.items()):
        tool_input = hook_input["tool_input"]
        items = [i | {"question": shown.get(i["question"], i["question"])} for i in tool_input["questions"]]
        # Auto mode may deny a changed call that comes back without a decision.
        output = {"permissionDecision": "ask", "updatedInput": tool_input | {"questions": items}}
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse"} | output}))


def _shown(pending: decisions.Pending, state: Path) -> str:
    said, path = screen.lines(pending.chat), screen.full(decisions.pending_path(pending.nonce, state))
    if said and not screen.fits(pending.question, said):
        screen.keep(said, path)
    return screen.shown(pending.question, said, path)


# A request reaches this hook only when the captain's allow list does not hold the call.
def _deny_captain(hook_input: dict) -> None:
    if hook_input.get("hook_event_name") != "PermissionRequest" or hook_input.get("tool_name") == "AskUserQuestion":
        return
    _captain_denial()


def _captain_denial() -> None:
    decision = {"behavior": "deny", "message": CAPTAIN_DENIED}
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}))


def _pre_tool_denial(reason: str) -> None:
    output = {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}
    print(json.dumps({"hookSpecificOutput": output}))


def bare_deckhand(command: object) -> bool:
    return isinstance(command, str) and BARE.fullmatch(command) is not None


# The SDK host may skip PermissionRequest and auto-allow read-only commands, so the captain's Bash is checked here.
def _check_captain_bash(hook_input: dict) -> None:
    if not bare_deckhand((hook_input.get("tool_input") or {}).get("command")):
        _pre_tool_denial(BASH_DENIED)


# A hand whose cd strays stalls on a prompt nobody watches, so it is told to name paths from its root instead.
def _check_hand_bash(hook_input: dict) -> None:
    worktree, command = os.environ.get("DECKHAND_WORKTREE"), (hook_input.get("tool_input") or {}).get("command")
    if isinstance(command, str) and commandline.chains_deckhand(command):
        _pre_tool_denial(CHAINED)
        return
    if not worktree or not isinstance(command, str):
        return
    cwd = Path(str(hook_input.get("cwd") or worktree))
    commands = commandline.without_heredocs(command)
    # Claude Code prompts on some commands with any cd in them, so a cd that cannot be traced is denied.
    words = len(commandline.CD_WORD.findall(commandline.unquoted(commands)))
    if words and commandline.strays(commandline.traced(commands, words), cwd, Path(worktree)):
        _pre_tool_denial(AWAY.format(worktree))


def allowed_host(url: str, domains: list[str]) -> bool:
    # A WHATWG parser reads a backslash as a slash, so urlsplit could name a different host than the fetch reaches.
    if "\\" in url:
        return False
    try:
        host = (urlsplit(url).hostname or "").removesuffix(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(
        host.endswith(domain[1:].lower()) if domain.startswith("*.") else host == domain.lower() for domain in domains
    )


def _check_fetch(hook_input: dict, domains: list[str]) -> None:
    url = (hook_input.get("tool_input") or {}).get("url")
    if not isinstance(url, str) or not allowed_host(url, domains):
        _fetch_denial(domains)


def _fetch_denial(domains: list[str]) -> None:
    _pre_tool_denial(FETCH_DENIED.format(", ".join(domains) or "none"))


def _gap_fields(hook_input: dict) -> tuple:
    return (
        hook_input.get("hook_event_name"),
        hook_input.get("tool_name"),
        (hook_input.get("tool_input") or {}).get("command"),
        hook_input.get("reason") or hook_input.get("message"),
    )


def _now() -> str:
    return records.iso(int(time.time() * 1000))


# A Notification follows the prompt's PermissionRequest by seconds, and that gap already names the command.
def _covered(gap: dict) -> bool:
    at = gap.get("at")
    fresh = isinstance(at, str) and time.time() - records.epoch(at) < COVERED
    return gap.get("event") == "PermissionRequest" and bool(gap.get("tool")) and fresh


def _text(fields: tuple) -> list[str]:
    return [field if isinstance(field, str) else "" for field in fields]


@register("hook")
class Hook(StoryStep):
    def __init__(self, store: Store | None = None, captain: Captain | None = None) -> None:
        super().__init__(store)
        self._captain = captain

    def _session(self) -> None:
        if hand_role():
            pointer = POINTERS.get(os.environ.get("DECKHAND_HAND_KIND", ""))
            ref = os.environ.get("DECKHAND_STORY", "")
            if pointer is not None and ref:
                print(pointer(ref))
            return
        if os.environ.get("DECKHAND_ROLE") != "captain":
            return
        start = _start()
        if start.get("source") == "startup":
            with LocalState(default_path()) as rows:
                rows.drop(HOLD)
        chat.keep(start.get("session_id"), start.get("transcript_path"))
        buffer = io.StringIO()
        # A hook's reminder is not read to the person, so only the captain's own context spends a note.
        with contextlib.redirect_stdout(buffer):
            (self._captain or Captain()).context([], tell=False)
        print(buffer.getvalue(), end="")

    def _turn(self, action: str) -> None:
        # A hold lapses with the captain's turn, so an item withheld during it rings once the captain waits.
        if os.environ.get("DECKHAND_ROLE") == "captain":
            if action == "stop":
                with LocalState(default_path()) as rows:
                    rows.drop(HOLD)
            else:
                lift(_read())
            return
        ref = own_ref()
        if hand_role() and ref:
            with LocalState(default_path()) as rows:
                name = fleet.session_of(ref)
                if action == "start":
                    rows.turn_started(name)
                    return
                failed, error = _stopped()
                rows.turn_ended(name, failed=failed)
                if error:
                    rows.put(f"{blocked.STOP_ERROR}{name}", {"error": error, "at": _now()})

    def _spike_gap(self, hook_input: dict) -> None:
        event, tool, command, reason = _text(_gap_fields(hook_input))
        key = f"spike-gap:{os.environ['DECKHAND_SPIKE']}"
        with LocalState(default_path()) as rows:
            held = rows.get(key) or []
            if event == NOTIFICATION and held and _covered(held[-1]):
                return
            held.append({"event": event, "tool": tool, "command": command, "reason": reason, "at": _now()})
            rows.put(key, held)

    def _permission(self, hook_input: dict) -> None:
        if os.environ.get("DECKHAND_ROLE") == "captain":
            _deny_captain(hook_input)
            return
        ref = os.environ.get("DECKHAND_STORY", "")
        if hand_role() and os.environ.get("DECKHAND_SPIKE"):
            self._spike_gap(hook_input)
            return
        if not hand_role() or not ref:
            return
        store = self._store_for_run()
        feature = features.owning(store, team_key({}), ref)
        story = features.story(store, feature, ref)
        event, tool, command, reason = _text(_gap_fields(hook_input))
        gap = gaps.record(story["id"], event, tool, command, reason)
        if event != NOTIFICATION:
            ops.ensure_record(store, story["id"], gap)
            return
        latest = gaps.latest(store.records(story["id"]))
        if latest is None or not _covered(latest.data | {"at": latest.at}):
            # Each prompt is written again, so its time says the block it explains is the current one.
            store.put_record(story["id"], gap)

    def _violation(self, hook_input: dict) -> None:
        ref, response = os.environ.get("DECKHAND_STORY", ""), hook_input.get("tool_response")
        if not hand_role() or not ref or os.environ.get("DECKHAND_SPIKE"):
            return
        # Claude Code writes the block to stderr, or into a failed call's error; stdout is the hand's own text.
        held = [response.get("stderr") if isinstance(response, dict) else None, hook_input.get("error")]
        output = "\n".join(value for value in held if isinstance(value, str))
        command = str((hook_input.get("tool_input") or {}).get("command") or "")
        store = self._store_for_run()
        story = features.story(store, features.owning(store, team_key({}), ref), ref)
        if (found := gaps.violation(story["id"], command, output)) is not None:
            ops.ensure_record(store, story["id"], found)

    def _prompt(self, hook_input: dict) -> None:
        if os.environ.get("DECKHAND_ROLE") != "captain" and hook_input.get("notification_type") in PROMPTS:
            self._permission(hook_input)

    def context(self, args: list[str]) -> None:
        print(USAGE)

    def apply(self, args: list[str]) -> None:
        action = args[0] if args else ""
        domains = os.environ.get("DECKHAND_WEB", "").split()
        try:
            if action == "session":
                self._session()
                return
            if action in ("start", "stop"):
                self._turn(action)
                return
            if action == "bash" and os.environ.get("DECKHAND_ROLE") != "captain":
                if hand_role():
                    _check_hand_bash(_read())
                return
            hook_input = _read()
            if action == "bash":
                _check_captain_bash(hook_input)
            elif action == "fetch":
                _check_fetch(hook_input, domains)
            elif action == "permission":
                self._permission(hook_input)
            elif action == "prompt":
                self._prompt(hook_input)
            elif action == "violation":
                self._violation(hook_input)
            elif action == "answer":
                answers.record(hook_input, answers.state_dir())
            elif action == "ask":
                _ask(hook_input)
        except Exception as problem:
            if action == "permission" and os.environ.get("DECKHAND_ROLE") == "captain":
                _captain_denial()
            if action == "bash" and os.environ.get("DECKHAND_ROLE") == "captain":
                _pre_tool_denial(BASH_DENIED)
            if action == "fetch":
                _fetch_denial(domains)
            print(f"deckhand: hook {action} skipped: {type(problem).__name__}", file=sys.stderr)
