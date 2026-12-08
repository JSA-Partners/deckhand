from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from deckhand import brief, config, fleet, upgrade
from deckhand.hosts import SEMVER
from deckhand.steps import hook
from deckhand.transcripts import CAP, records, redact, result_text, typed
from deckhand.transcripts import blocks as parts

PER_SESSION = 8
BLOCKS = 12
QUOTE = 160

# A gh api call is a write when it names a writing method or sends fields, which make it a POST.
GH_WRITE = r"[^\n|;&]*(?:\s(?:-X|--method)\s*(?:POST|PUT|PATCH|DELETE)\b|\s(?:-[fF]|--field|--raw-field|--input)\s)"

RAN, SCRIPT, SAID, FAILED = "ran", "script", "said", "failed"
TYPED, GATE, READ, REPEATED = "typed", "gate", "read", "repeated"
GATED = re.compile(r"(?:go|go on|go ahead|next|yes|y|yep|ok|okay|continue|proceed|sure|do it)[\s.!]*", re.IGNORECASE)


@dataclass(frozen=True)
class Signal:
    label: str
    pattern: re.Pattern[str]
    source: str
    quoted: bool = False


# The order is the weight: past the cap, the heavier signals are the ones kept.
SIGNALS = (
    Signal(
        "worked around it",
        re.compile(r"\bgh (?:issue (?:edit|close|comment|create)|pr (?:create|edit|merge|close))\b[^\n|;&]*"),
        RAN,
    ),
    Signal("worked around it", re.compile(rf"\bgh api(?!\s+graphql\b)(?={GH_WRITE})[^\n|;&]*"), RAN),
    Signal("worked around it", re.compile(r"\bgh api graphql\b(?=[^|;&]*\bmutation\b)[^\n|;&]*"), RAN),
    Signal("worked around it", re.compile(r"[^\n|;&]*api\.linear\.app[^\n|;&]*"), SCRIPT),
    Signal(
        "worked around it",
        re.compile(r"\bpython[^\n]*(?:\bimport deckhand\b|\bfrom deckhand\b|-m deckhand\b)[^\n|;&]*"),
        RAN,
    ),
    Signal("worked around it", re.compile(r"\bgit push\b[^\n|;&]*"), RAN),
    Signal("worked around it", re.compile(r"\bsqlite3\b[^\n|;&]*deckhand\.db[^\n|;&]*"), RAN),
    Signal(
        "worked around it",
        re.compile(r"\b(?:rm|mv|tee|sed -i)\b[^\n|;&]*(?:/state/deckhand|/\.config/deckhand)[^\n|;&]*"),
        RAN,
    ),
    Signal("refused", re.compile(r"^deckhand: [^\n]*", re.MULTILINE), FAILED),
    Signal("failed", re.compile(r"[^\n]*could not be read:[^\n]*"), SAID),
    Signal("sandbox refused", re.compile(r"[^\n]*Operation not permitted[^\n]*"), SAID),
    Signal("refused", re.compile(r"^deckhand: [a-z-]+ context: [^\n]*", re.MULTILINE), SAID),
    Signal(
        "traceback",
        re.compile(r"^Traceback \(most recent call last\):\n(?:[ \t][^\n]*\n)*([^\n]+)", re.MULTILINE),
        SAID,
    ),
    Signal("went looking", re.compile(r"[^\n|;&<>]*\bdeckhand\b[^\n|;&<>]*?\s(?P<at>--help|-h)\b"), RAN),
    Signal("retried", re.compile(r"[^\n]+"), REPEATED),
    Signal("read deckhand's source", re.compile(r"[^\s\"']*/plugins/cache/[^/\s]+/deckhand/[^\s\"']*\.py\b"), READ),
    # A path argument is runtime even in quotes.
    Signal(
        "read deckhand's source", re.compile(r"[^\s\"']*/plugins/cache/[^/\s]+/deckhand/[^\s\"']*\.py\b"), RAN, True
    ),
    Signal("typed a gate", re.compile(r".+"), GATE),
    Signal(
        "person said",
        re.compile(
            r"[^\n]*(?:\bwhy (?:did|is|are|would|does)\b|\bwrong\b|\bstop\b|\bshould(?:n't)? have\b|\?\?)[^\n]*",
            re.IGNORECASE,
        ),
        TYPED,
    ),
)

CALL = re.compile(r"(?:^|[;&|(]\s*|[/\"])deckhand\"?\s+([a-z][a-z-]*\s+[a-z][a-z-]*[^\n|;&<>]*)", re.MULTILINE)
# A pass of the loop itself is not evidence about deckhand.
OWN = "improve "
DESCRIPTOR = re.compile(r"\s+\d$")
CACHED = re.compile(r"/deckhand/(\d+\.\d+\.\d+)/")
CHECKOUT = re.compile(r"bin/deckhand\b")
ROLE = re.compile(
    rf"(?:{config.OPERATOR.pattern}\.)?(?:{fleet.HAND}(?P<hand>\S+)|{fleet.SPIKE}(?P<spike>\S+)|{fleet.CAPTAIN})"
)
PATHS = ("file_path", "path")
TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


@dataclass(frozen=True)
class Session:
    id: str
    name: str
    cwd: str
    branch: str
    tokens: int
    versions: list[str]
    touched: float
    lines: list[str]


def _number(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def installed(claude: Path) -> str | None:
    try:
        roots = [p for p in claude.glob("plugins/cache/*/deckhand/*") if SEMVER.match(p.name)]
    except OSError:
        return None
    found = [v for v in (upgrade.newest_installed(root) for root in roots) if v is not None]
    return max(found, key=_number, default=None)


def _versions(texts: list[str]) -> list[str]:
    found = sorted({v for text in texts for v in CACHED.findall(text)}, key=_number)
    return found or (["a checkout"] if any(CHECKOUT.search(text) for text in texts) else [])


# A command found inside a quoted argument is text, so a ran match must start outside quotes.
def _hits(signal: Signal, text: str) -> list[str]:
    if signal.source != RAN or signal.quoted:
        return [hit if isinstance(hit, str) else hit[0] for hit in signal.pattern.findall(text)]
    masked = hook.unquoted(text, double=True)
    found = []
    for match in signal.pattern.finditer(text):
        at = match.start("at") if "at" in match.groupdict() else match.start()
        if masked[at] == text[at]:
            found.append(match.group(0))
    return found


def _evidence(sources: dict[str, list[str]]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for signal in SIGNALS:
        for text in sources[signal.source]:
            for hit in _hits(signal, text):
                quote = redact(" ".join(hit.split()))[:QUOTE]
                line = f"  {signal.label}: {quote}"
                if quote and line not in seen:
                    seen.add(line)
                    out.append(line)
    return out


def scan(path: Path, cap: int = CAP) -> Session | None:
    sources: dict[str, list[str]] = {name: [] for name in (RAN, SCRIPT, SAID, FAILED, TYPED, GATE, READ, REPEATED)}
    who = {"cwd": "", "branch": "", "name": ""}
    tokens, called, spoken = 0, {}, []
    calls: list[str] = []
    for record in reversed(records(path, cap)):
        if not who["cwd"] and isinstance(record.get("cwd"), str):
            who["cwd"], who["branch"] = record["cwd"], str(record.get("gitBranch") or "")
        for key in ("customTitle", "agentName"):
            if isinstance(record.get(key), str):
                who["name"] = record[key]
        usage = (record.get("message") or {}).get("usage") if record.get("type") == "assistant" else None
        if isinstance(usage, dict):
            tokens += sum(int(usage.get(key) or 0) for key in TOKENS if isinstance(usage.get(key), int))
        if record.get("isMeta"):
            spoken.extend(b.get("text", "") for b in parts(record) if isinstance(b.get("text"), str))
        if said := typed(record):
            sources[GATE if GATED.fullmatch(said) else TYPED].append(said)
        for block in parts(record):
            given = block.get("input") if isinstance(block.get("input"), dict) else {}
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                script = str(given.get("command") or "")
                command = hook.without_heredocs(script)
                found = CALL.findall(command)
                if any(each.startswith(OWN) for each in found):
                    continue
                sources[SCRIPT].append(script)
                sources[RAN].append(command)
                if found:
                    called[block.get("id")] = True
                for each in found:
                    each = DESCRIPTOR.sub("", " ".join(each.split()))
                    # A context is read again by design, so only a write made twice in a row is a retry.
                    if calls and calls[-1] == each and each.split()[1] == "apply":
                        sources[REPEATED].append(each)
                    calls.append(each)
            elif block.get("type") == "tool_use":
                sources[READ].extend(str(given[key]) for key in PATHS if isinstance(given.get(key), str))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in called:
                text = result_text(block)
                sources[SAID].append(text)
                if block.get("is_error"):
                    sources[FAILED].append(text)
    if not calls:
        return None
    versions = _versions([*sources[RAN], *spoken])
    touched = path.stat().st_mtime
    return Session(path.stem, who["name"], who["cwd"], who["branch"], tokens, versions, touched, _evidence(sources))


def role(name: str) -> str:
    found = ROLE.fullmatch(name)
    if found is None:
        return ""
    if found["hand"]:
        return f"hand on {found['hand']}"
    return f"spike {found['spike']}" if found["spike"] else "captain"


def _stale(version: str, newest: str | None) -> bool:
    return newest is not None and version[0].isdigit() and _number(version) < _number(newest)


def head(session: Session, newest: str | None, now: float) -> str:
    name = session.name or Path(session.cwd).name or "unknown"
    where = role(session.name) or session.branch or "no role"
    spend = f" {session.tokens / 1e6:.0f}M tokens" if session.tokens >= 1e6 else ""
    ran = ""
    if session.versions:
        stale = any(_stale(v, newest) for v in session.versions)
        ran = f" on {','.join(session.versions)}" + (f" (stale, {newest} installed)" if stale else "")
    return f"{session.id[:8]} {name} [{where}] idle {brief.age(max(0.0, now - session.touched))}{spend}{ran}"


def versions_line(sessions: list[Session], newest: str | None) -> str:
    counted = Counter(v for s in sessions for v in s.versions)
    if not counted:
        return f"versions: no session ran deckhand; installed {newest or 'none'}"
    words = [
        f"{v} in {n} session{'s' if n != 1 else ''}{' (stale)' if _stale(v, newest) else ''}"
        for v, n in counted.most_common()
    ]
    return f"versions: {', '.join(words)}; installed {newest or 'none'}"


def _key(session: Session, line: str) -> str:
    return f"{session.id[:8]}:{line}"


# Only printed lines are remembered, so a later --new shows what a cap held back.
def blocks(
    sessions: list[Session], newest: str | None, now: float, seen: set[str] | None
) -> tuple[list[str], set[str]]:
    out: list[str] = []
    keys: set[str] = set()
    quiet = shown = extra = 0
    for session in sessions:
        fresh = [line for line in session.lines if seen is None or _key(session, line) not in seen]
        if not fresh:
            quiet += 1
        elif shown < BLOCKS:
            shown += 1
            printed = fresh[:PER_SESSION]
            keys.update(_key(session, line) for line in printed)
            more = [f"  and {len(fresh) - PER_SESSION} more"] if len(fresh) > PER_SESSION else []
            out += [head(session, newest, now), *printed, *more, ""]
        else:
            extra += 1
    if extra:
        out.append(f"{extra} more sessions hold evidence; narrow with --since or --new.")
    if quiet:
        word = "found" if seen is None else "new"
        out.append(f"Nothing {word} in {quiet} other session{'s' if quiet != 1 else ''}.")
    return out, keys
