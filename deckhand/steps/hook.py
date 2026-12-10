from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from deckhand import answers, chat, decisions, dialogs, features, fleet, gaps, launch, ops, records, sandbox, spec
from deckhand.later import lift
from deckhand.step import hand_role, own_ref, register, team_key
from deckhand.steps.build import StoryStep
from deckhand.steps.captain import Captain
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from deckhand.watch import HOLD

CAPTAIN_DENIED = "the captain runs deckhand commands only; check the fact with Read or Grep, or ask a spike"
BASH_DENIED = (
    "the captain runs deckhand commands only: deckhand, then words of letters, digits and _./:=@,+%-,"
    " 'single-quoted' text or \"double-quoted\" text without $ ` \\ !, separated by spaces;"
    " check the fact with Read or Grep, or ask a spike"
)
# Quoted text is printable ASCII, and double quotes also leave out $ ` \ ! since bash expands them there.
BARE = re.compile(r"""deckhand(?: +(?:[A-Za-z0-9_./:=@,+%-]+|'[ -&(-~]*'|"[ #%-\[\]-_a-~]*"))*""")
AWAY = (
    "a hand's shell starts and ends each command at its worktree root, {}: run the command from there without cd,"
    ' a test script by its path relative to the worktree, such as sh tests/name_test.sh; echo "exit=$?",'
    " and a command that must run in a folder of the worktree as sh -c 'cd folder && command';"
    " quote the word 'cd' where it is only text"
)
# A newline ends a command as ; does, so it splits the line too.
SEPARATORS = frozenset(";|&()\n")
LEADS = frozenset({"then", "do", "else", "elif", "{", "!"})
HEREDOC = re.compile(r"<<(-?)[ \t]*(\\?)(['\"]?)([^\s'\"<>|&;()]+)\3")
# A cd or pushd word, outside single quotes, wherever bash could run it.
CD_WORD = re.compile(r"(?<![^\s;|&(){}`!\"])(?:cd|pushd)(?![^\s;|&()`\"])")
FETCH_DENIED = "a hand's WebFetch reaches only the sandbox domains in .claude/deckhand.toml: {}"
ANSWERS_SET = "a deckhand dialog is asked with no answers filled in; pass decide context's JSON unchanged"
CHANGED = "{} differs from the pending question; pass decide context's JSON unchanged"
UNPENDING = "no deckhand question is pending with this text; run decide context again"
WORDS_CHANGED = "what you said in chat changed; run decide context again"
NO_TOOL_USE_ID = "this Claude Code sends no tool_use_id to hooks; update Claude Code"
POINTERS = {launch.STORY: spec.pointer, launch.DRAFT: spec.draft_pointer}
USAGE = (
    "hook apply answer|ask|bash|fetch|permission reads one hook event as JSON on stdin; "
    "hook apply session reads one in the captain role and none for a hand"
)


def _read() -> dict:
    data = json.loads(sys.stdin.read())
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


# Unreadable input still ends the turn, so it counts as a clean stop.
def _failed() -> bool:
    try:
        return _read().get("hook_event_name") == "StopFailure"
    except ValueError:
        return False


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
    if captain and _words_changed(hook_input, [p for p in exact_ones if p.kind in dialogs.WORDS]):
        return WORDS_CHANGED, []
    return None, nonces


# The words are read again from the session that shows the dialog, and its path is kept for the next context.
def _words_changed(hook_input: dict, carrying: list[decisions.Pending]) -> bool:
    path = hook_input.get("transcript_path")
    if not carrying or not isinstance(path, str) or not path:
        return False
    said = chat.said(path)
    if all(said == p.words for p in carrying):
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


# A heredoc body is text, not commands, so its lines are dropped before the rest is read.
def without_heredocs(command: str) -> str:
    kept: list[str] = []
    ends: list[tuple[str, bool, bool]] = []
    joined = False
    for line in command.split("\n"):
        if ends:
            word, dashed, quoted = ends[0]
            # Bash joins a backslash-newline in an unquoted body before it looks for the terminator.
            if not joined and (line.lstrip("\t") if dashed else line) == word:
                ends.pop(0)
            joined = not quoted and line.endswith("\\")
            continue
        if kept and kept[-1].endswith("\\"):
            kept[-1] = kept[-1][:-1] + " " + line
        else:
            kept.append(line)
        found = HEREDOC.finditer(line.replace("<<<", "   "))
        ends.extend((match.group(4), match.group(1) == "-", bool(match.group(2) or match.group(3))) for match in found)
    return "\n".join(kept)


# Single-quoted text never runs, so it is blanked; the sh -c folder form passes for that reason.
def unquoted(command: str, double: bool = False) -> str:
    kept, single, inside, escaped = [], False, False, False
    for char in command:
        if single:
            single = char != "'"
            kept.append(" ")
            continue
        blank = double and (inside or char == '"')
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == '"':
            inside = not inside
        elif char == "'" and not inside:
            single = True
            kept.append(" ")
            continue
        kept.append(" " if blank else char)
    return "".join(kept)


def _cd_targets(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars="".join(SEPARATORS) + "<>")
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    tokens, targets, leading = list(lexer), [], True
    for at, token in enumerate(tokens):
        if set(token) <= SEPARATORS:
            leading = True
            continue
        if leading and token in ("cd", "pushd"):
            rest = [t for t in tokens[at + 1 :] if not t.startswith("-") or t == "-"]
            ends = not rest or set(rest[0]) <= SEPARATORS
            targets.append("~" if ends else rest[0])
        leading = leading and token in LEADS
    return targets


# Only a cd that traceably brings a shell in a subfolder back to its root passes.
def _strays(targets: list[str], cwd: Path, worktree: Path) -> bool:
    root = worktree.resolve()
    if not targets or sandbox._key(cwd.resolve()) == sandbox._key(root):
        return True
    for target in targets:
        # An expansion or the previous directory cannot be resolved here, and Claude Code prompts on it too.
        if "$" in target or "`" in target or target == "-":
            return True
        cwd = (cwd / Path(target).expanduser()).resolve()
        if not sandbox._holds(root, cwd):
            return True
    return sandbox._key(cwd) != sandbox._key(root)


# A hand whose cd strays stalls on a prompt nobody watches, so it is told to name paths from its root instead.
def _check_hand_bash(hook_input: dict) -> None:
    worktree, command = os.environ.get("DECKHAND_WORKTREE"), (hook_input.get("tool_input") or {}).get("command")
    if not worktree or not isinstance(command, str):
        return
    cwd = Path(str(hook_input.get("cwd") or worktree))
    commands = without_heredocs(command)
    # Claude Code prompts on some commands with any cd in them, so a cd that cannot be traced is denied.
    words = len(CD_WORD.findall(unquoted(commands)))
    if words and _strays(_traced(commands, words), cwd, Path(worktree)):
        _pre_tool_denial(AWAY.format(worktree))


# A cd word the token scan did not place is one it cannot follow, so nothing is traced.
def _traced(commands: str, words: int) -> list[str]:
    try:
        targets = _cd_targets(commands)
    except ValueError:
        return []
    return targets if len(targets) == words else []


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
                if action == "start":
                    rows.turn_started(fleet.session_of(ref))
                else:
                    rows.turn_ended(fleet.session_of(ref), failed=_failed())

    def _spike_gap(self, hook_input: dict) -> None:
        event, tool, command, reason = _text(_gap_fields(hook_input))
        key = f"spike-gap:{os.environ['DECKHAND_SPIKE']}"
        with LocalState(default_path()) as rows:
            held = rows.get(key) or []
            at = records.iso(int(time.time() * 1000))
            held.append({"event": event, "tool": tool, "command": command, "reason": reason, "at": at})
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
        fields = _gap_fields(hook_input)
        event, tool, command, reason = _text(fields)
        ops.ensure_record(store, story["id"], gaps.record(story["id"], event, tool, command, reason))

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
