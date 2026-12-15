from __future__ import annotations

import re
import shlex
from pathlib import Path

from deckhand import sandbox

# A newline ends a command as ; does, so it splits the line too.
SEPARATORS = frozenset(";|&()\n")
LEADS = frozenset({"then", "do", "else", "elif", "{", "!"})
HEREDOC = re.compile(r"<<(-?)[ \t]*(\\?)(['\"]?)([^\s'\"<>|&;()]+)\3")
# A cd or pushd word, outside single quotes, wherever bash could run it.
CD_WORD = re.compile(r"(?<![^\s;|&(){}`!\"])(?:cd|pushd)(?![^\s;|&()`\"])")


# A deckhand word where bash would run it: first, after a separator, a keyword or a wrapper, or after assignments.
RUNS = re.compile(
    r"(?:^|[;|&(`{!\n]|\b(?:then|do|else|elif|time|command|builtin|exec|env|timeout|nice|nohup|xargs)[ \t])"
    r"[ \t]*(?:(?:-\S*|\d\S*)[ \t]+)*(?:\w+=\S*[ \t]+)*(?:\S*/)?deckhand(?![^\s;|&()`])"
)
# Bash runs a substitution inside double quotes too, so it is looked for outside single quotes only.
SUBSTITUTION = re.compile(r"\$\(|`")
DUPLICATION = re.compile(r"\d*[<>]&\d*-?")
# Claude Code exempts a compound command whose every part is a lone deckhand call.
PARTS = re.compile(r"&&|\|\||;|\n")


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


def cd_targets(command: str) -> list[str]:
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
def strays(targets: list[str], cwd: Path, worktree: Path) -> bool:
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


# A cd word the token scan did not place is one it cannot follow, so nothing is traced.
def traced(commands: str, words: int) -> list[str]:
    try:
        targets = cd_targets(commands)
    except ValueError:
        return []
    return targets if len(targets) == words else []


# Only lone deckhand calls match the sandbox's exempt pattern; a redirect, a substitution or another program does not.
def chains_deckhand(command: str) -> bool:
    commands = without_heredocs(command)
    blank, outside = unquoted(commands, double=True), unquoted(commands)
    substituted = SUBSTITUTION.search(outside) is not None
    if not RUNS.search(blank) and not (substituted and RUNS.search(outside)):
        return False
    plain = DUPLICATION.sub(" ", blank)
    if substituted or set("<>|&(){}`!") & set(PARTS.sub(" ", plain)):
        return True
    return any(part.split(maxsplit=1)[:1] != ["deckhand"] for part in PARTS.split(plain) if part.strip())
