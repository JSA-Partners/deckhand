from __future__ import annotations

import os
import re
import shlex
from collections import Counter

from deckhand.records import HAND, Record, content_hash

KIND = "permission-gap"
COMMAND_LIMIT = 200
DENIED = "PermissionDenied"
DENIALS = "denied by the auto mode classifier:"
VERDICT = re.compile(r"\[([^\]\n/]{1,60})\]")
PROGRAM = re.compile(r"[A-Za-z0-9._+-]{1,30}")
WORD = re.compile(r"[a-z][a-z0-9-]{0,19}")
# Only these programs take a subcommand word; any other second word may be an argument.
SUBCOMMANDS = frozenset({"git", "gh", "uv", "npm", "pnpm", "yarn", "cargo", "go", "docker", "kubectl", "brew"})
SUBCOMMANDS |= {"terraform", "tofu", "claude", "deckhand"}
ASSIGNMENT = re.compile(r"\w+=")
SEPARATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
SHORT_LIMIT = 60
VIOLATION = "sandbox-violation"
REFUSED = "refused by the sandbox:"
VIOLATIONS = re.compile(r"<sandbox_violations>(.*?)</sandbox_violations>", re.DOTALL)
# Only the operation is kept, and a host for the network, since a file path may name something private.
DENIED_LINE = re.compile(r"^deny ([a-z*-]{1,40})(?: ([A-Za-z0-9.-]{1,253}:\d{1,5})\b)?", re.MULTILINE)


def record(story_id: str, event: str, tool: str, command: str, reason: str) -> Record:
    digest = content_hash("\0".join((event, tool, command)))
    data = {"event": event, "tool": tool, "command": command[:COMMAND_LIMIT], "reason": reason}
    return Record(KIND, f"{story_id}:{digest[:12]}", digest, HAND, data)


def violation(story_id: str, command: str, output: str) -> Record | None:
    found = [m for block in VIOLATIONS.findall(output) for m in DENIED_LINE.finditer(block)]
    denied = list(dict.fromkeys(f"{m.group(1)} {m.group(2)}" if m.group(2) else m.group(1) for m in found))
    if not denied:
        return None
    # Keyed on what was denied, so many commands that hit one host write one record.
    digest = content_hash("\0".join(denied))
    data = {"tool": "Bash", "command": command[:COMMAND_LIMIT], "denied": denied}
    return Record(VIOLATION, f"{story_id}:{digest[:12]}", digest, HAND, data)


def latest(records: list[Record]) -> Record | None:
    return max((r for r in records if r.kind == KIND), key=lambda r: r.at, default=None)


# Only the policy name in brackets is shown, since the rest of a reason may quote a path or a value.
def category(reason: str) -> str:
    if found := VERDICT.match(reason.strip()):
        return found.group(1).strip()
    if reason.startswith("Auto mode could not evaluate"):
        return "no verdict"
    if reason.startswith("Classifier unavailable"):
        return "classifier unavailable"
    return "no category given"


def _tokens(command: str) -> list[str]:
    try:
        return list(shlex.shlex(command, posix=True, punctuation_chars=True))
    except ValueError:
        return command.split()


# Each program and a known subcommand, never an argument; a heredoc body starts past the first line.
def short(command: str) -> str:
    found: list[str] = []
    segment: list[str] = []
    for token in [*_tokens(command.split("\n", 1)[0]), ";"]:
        if token not in SEPARATORS:
            segment.append(token)
            continue
        words = [t for t in segment if not ASSIGNMENT.match(t)]
        segment = []
        program = os.path.basename(words[0]) if words else ""
        if PROGRAM.fullmatch(program):
            known = program in SUBCOMMANDS and len(words) > 1 and WORD.fullmatch(words[1])
            found.append(f"{program} {words[1]}" if known else program)
    return ", ".join(dict.fromkeys(found))[:SHORT_LIMIT]


def denials(records: list[Record]) -> list[str]:
    found = Counter()
    for r in records:
        if r.kind == KIND and r.data.get("event") == DENIED:
            tool, said = str(r.data.get("tool") or "a tool"), short(str(r.data.get("command") or ""))
            found[f"- {tool}{f': {said}' if said else ''} ({category(str(r.data.get('reason') or ''))})"] += 1
    lines = [line if count == 1 else f"{line}, {count} times" for line, count in found.items()]
    return ([DENIALS, *lines] if lines else []) + _refused(records)


def _refused(records: list[Record]) -> list[str]:
    found = Counter()
    for r in records:
        denied = r.data.get("denied") if r.kind == VIOLATION else None
        if isinstance(denied, list) and denied:
            said = short(str(r.data.get("command") or ""))
            found[f"- Bash{f': {said}' if said else ''} ({', '.join(map(str, denied))})"] += 1
    lines = [line if count == 1 else f"{line}, {count} times" for line, count in found.items()]
    return [REFUSED, *lines] if lines else []
