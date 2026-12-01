#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///
"""Scan Claude Code transcripts for evidence that deckhand made someone work by hand.

Only what a Bash tool was asked to run, what came back, and what the person typed count as evidence.
A file a session read, or plan text, never does, so a line of deckhand's own source is not reported
as its output.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import time
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

CHUNK = 262_144
CAP = 8_388_608
PER_SESSION = 12
QUOTE = 160
SHORT = 400

GATE = re.compile(r"(?:go|go on|go ahead|next|yes|y|yep|ok|okay|continue|proceed|sure|do it)[\s.!]*", re.IGNORECASE)
SESSION = re.compile(r"(?:[a-z][a-z0-9-]{0,31}\.)?(hand-(?P<hand>\S+)|spike-(?P<spike>\S+)|captain)")

# The order is the weight: past the cap, the heavier signals are the ones kept. "ran" reads the
# command a Bash tool was given, "said" what came back, "typed" what the person typed, "read" the
# files a session opened, and "looked" the context commands a session ran twice in one turn.
SIGNALS = [
    (
        "worked around it",
        re.compile(
            r"\bgh (?:api|project (?:item-edit|field-list)|issue (?:edit|close|comment|create)|pr (?:create|edit))\b"
            r"[^\n|;&]*"
        ),
        "ran",
    ),
    ("worked around it", re.compile(r"\bgit push\b[^\n|;&]*"), "ran"),
    ("worked around it", re.compile(r"\bcurl\b[^\n|;&]*linear\.app[^\n|;&]*"), "ran"),
    ("worked around it", re.compile(r"\bsqlite3\b[^\n|;&]*deckhand\.db[^\n|;&]*"), "ran"),
    (
        "worked around it",
        re.compile(r"\bpython[^\n]*\bimport deckhand\b[^\n|;&]*|python[^\n]*\bdeckhand\.[a-z_]+"),
        "ran",
    ),
    ("typed a gate", GATE, "gate"),
    (
        "person said",
        re.compile(r"[^\n]*(?:\bwhy (?:did|is|are|would)\b|\bwrong\b|\bstop\b|\bbruh\b|\?\?\?)[^\n]*", re.IGNORECASE),
        "typed",
    ),
    ("failed", re.compile(r"^deckhand: [^\n]*apply failed:[^\n]*", re.MULTILINE), "said"),
    ("failed", re.compile(r"[^\n]*could not be read:[^\n]*"), "said"),
    (
        "refused",
        re.compile(r"^deckhand: (?![^\n]*(?:apply failed:|ran inside the sandbox))[^\n]*", re.MULTILINE),
        "said",
    ),
    ("sandbox refused", re.compile(r"[^\n]*(?:deckhand ran inside the sandbox|Operation not permitted)[^\n]*"), "said"),
    ("read deckhand's source", re.compile(r"/deckhand/[^\s\"']*\.py\b"), "read"),
    ("went looking", re.compile(r"[^\n]+"), "looked"),
]

_CALL = re.compile(r"(?:^|[;&|(]\s*|[/\"])deckhand\"?\s+([a-z]+\s+[a-z]+[^\n|;&]*)")
_CONTEXT = re.compile(r"^[a-z]+ context\b")
_CACHED = re.compile(r"/deckhand/(\d+\.\d+\.\d+)\b")
_PLUGIN_ROOT = re.compile(r"\$\{?CLAUDE_PLUGIN_ROOT\}?/bin/deckhand")
_ANY_CALL = re.compile(r"bin/deckhand")
_TOKEN_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def state_dir() -> Path:
    return Path(os.environ.get("DECKHAND_STATE_DIR") or Path.home() / ".local" / "state" / "deckhand")


def records(path: Path, cap: int) -> list[dict]:
    out: list[dict] = []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        end = handle.tell()
        rest = b""
        read = 0
        while end > 0 and read < cap:
            size = min(CHUNK, end)
            end -= size
            read += size
            handle.seek(end)
            lines = (handle.read(size) + rest).split(b"\n")
            rest = lines.pop(0)
            out.extend(_parsed(reversed(lines)))
        if end == 0:
            out.extend(_parsed([rest]))
    return out


def _parsed(lines: Iterable[bytes]) -> list[dict]:
    out: list[dict] = []
    for line in lines:
        if line.strip():
            try:
                found = json.loads(line)
            except ValueError:
                continue
            if isinstance(found, dict):
                out.append(found)
    return out


def _blocks(record: dict) -> list[dict]:
    content = (record.get("message") or {}).get("content")
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _plain(record: dict) -> str:
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return " ".join(b.get("text", "") for b in _blocks(record) if b.get("type") == "text")


def _typed(record: dict) -> str:
    if record.get("type") != "user" or record.get("isMeta"):
        return ""
    content = (record.get("message") or {}).get("content")
    text = content if isinstance(content, str) else ""
    if not text and isinstance(content, list) and not any(b.get("type") == "tool_result" for b in _blocks(record)):
        text = " ".join(b.get("text", "") for b in _blocks(record) if b.get("type") == "text")
    # A long typed prompt is a brief, and its words are not a verdict.
    return "" if text.lstrip().startswith("<") or len(text) > SHORT else text.strip()


def _number(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def installed() -> str:
    found = {path.parent.parent.name for path in config_dir().glob("plugins/cache/*/deckhand/*/bin/deckhand")}
    numbered = sorted((v for v in found if re.fullmatch(r"\d+\.\d+\.\d+", v)), key=_number)
    return numbered[-1] if numbered else ""


def _ran_deckhand(ran: list[str]) -> list[str]:
    versions: set[str] = set()
    root = called = False
    for command in ran:
        versions.update(_CACHED.findall(command))
        root = root or _PLUGIN_ROOT.search(command) is not None
        called = called or _ANY_CALL.search(command) is not None
    out = sorted(versions, key=_number)
    if root:
        out.append("plugin root")
    return out or (["a checkout"] if called else [])


def _age(versions: list[str], newest: str) -> str:
    if not versions:
        return ""
    stale = bool(newest) and any(v[0].isdigit() and _number(v) < _number(newest) for v in versions)
    return f" on {','.join(versions)}" + (f" (stale, {newest} installed)" if stale else "")


def role(name: str) -> str:
    found = SESSION.fullmatch(name)
    if found is None:
        return ""
    if found["hand"]:
        return f"hand on {found['hand']}"
    if found["spike"]:
        return f"spike {found['spike']}"
    return "captain"


def scan(path: Path, cap: int) -> tuple[dict, list[str]]:
    who: dict = {"cwd": "", "branch": "", "name": "", "tokens": 0, "deckhand": []}
    sources: dict[str, list[str]] = {"ran": [], "said": [], "typed": [], "gate": [], "read": [], "looked": []}
    calls: list[str] = []
    spoken: list[str] = []
    turn: Counter[str] = Counter()
    for record in reversed(records(path, cap)):
        spoken.append(_plain(record))
        if not who["cwd"] and record.get("cwd"):
            who["cwd"] = str(record["cwd"])
            who["branch"] = str(record.get("gitBranch") or "")
        for key in ("customTitle", "agentName"):
            if isinstance(record.get(key), str):
                who["name"] = record[key]
        usage = (record.get("message") or {}).get("usage") if record.get("type") == "assistant" else None
        if isinstance(usage, dict):
            who["tokens"] += sum(int(usage.get(key) or 0) for key in _TOKEN_KEYS)
        if record.get("type") == "user" and not record.get("isMeta") and not _results(record):
            turn.clear()
        typed = _typed(record)
        if typed:
            sources["gate" if GATE.fullmatch(typed) else "typed"].append(typed)
        for block in _blocks(record):
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                command = str((block.get("input") or {}).get("command") or "")
                sources["ran"].append(command)
                for call in _CALL.findall(command):
                    calls.append(call)
                    if _CONTEXT.match(call):
                        turn[call] += 1
                        if turn[call] == 2:
                            sources["looked"].append(" ".join(call.split()))
            elif block.get("type") == "tool_use" and block.get("name") == "Read":
                sources["read"].append(str((block.get("input") or {}).get("file_path") or ""))
            elif block.get("type") == "tool_result":
                sources["said"].append(_result_text(block))
    who["deckhand"] = _ran_deckhand([*sources["ran"], *spoken])
    return who, _evidence(sources, calls)


def _results(record: dict) -> bool:
    return any(block.get("type") == "tool_result" for block in _blocks(record))


def _evidence(sources: dict[str, list[str]], calls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for label, pattern, where in SIGNALS:
        for text in sources[where]:
            for hit in [text] if where == "gate" else pattern.findall(text):
                quote = " ".join((hit if isinstance(hit, str) else hit[0]).split())[:QUOTE]
                key = f"{label}:{quote}"
                if key in seen:
                    continue
                seen.add(key)
                out.append(f"  {label}: {quote}")
    for first, second in itertools.pairwise(calls):
        if first == second and f"retried:{first}" not in seen:
            seen.add(f"retried:{first}")
            out.append(f"  retried: {' '.join(first.split())[:QUOTE]}")
    return out[:PER_SESSION]


def _spend(who: dict) -> str:
    return f" {who['tokens'] / 1e6:.0f}M tokens" if who["tokens"] >= 1e6 else ""


def _seen(seen_file: Path) -> set[str]:
    try:
        return set(json.loads(seen_file.read_text()))
    except (OSError, ValueError):
        return set()


def _remember(seen_file: Path, keys: set[str]) -> None:
    seen_file.parent.mkdir(parents=True, exist_ok=True)
    seen_file.write_text(json.dumps(sorted(keys)))


def _flat(path: Path) -> list[str]:
    out: list[str] = []
    for record in reversed(records(path, path.stat().st_size + 1)):
        content = (record.get("message") or {}).get("content")
        if isinstance(content, str) and record.get("type") == "user":
            out.append(f"USER {content}")
        for block in _blocks(record):
            kind = block.get("type")
            if kind == "tool_use":
                given = block.get("input") or {}
                out.append(f"CALL {given.get('command') or json.dumps(given)}")
            elif kind == "tool_result":
                out.append(f"RES {_result_text(block)}")
            elif kind == "text":
                out.append(("SAY " if record.get("type") == "assistant" else "USER ") + block.get("text", ""))
    return [" ".join(line.split()) for line in out]


def around(root: Path, session: str, pattern: str, width: int) -> int:
    found = sorted(root.glob(f"*/{session}*.jsonl"))
    if len(found) != 1:
        print(f"{len(found)} transcripts start with {session}; give more of the id")
        return 1
    lines = _flat(found[0])
    hits = [i for i, line in enumerate(lines) if re.search(pattern, line, re.IGNORECASE)]
    shown = -1
    for hit in hits:
        start = max(hit - width, shown + 1)
        if start > shown + 1 and shown >= 0:
            print("...")
        for i in range(start, min(hit + width + 1, len(lines))):
            print(f"{'>' if i == hit else ' '} {lines[i][:400]}")
            shown = i
    if not hits:
        print(f"nothing in {session} matches {pattern}")
    return 0


def running() -> set[str] | None:
    live = config_dir() / "sessions"
    if not live.is_dir():
        return None
    found = set()
    for path in live.glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            os.kill(int(entry["pid"]), 0)
        except PermissionError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            continue
        found.add(str(entry.get("sessionId") or ""))
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(config_dir() / "projects"))
    parser.add_argument("--since", type=float, default=24.0, help="hours back to look")
    parser.add_argument("--match", default="", help="only directories whose name contains this")
    parser.add_argument("--cap", type=int, default=CAP, help="bytes to read from the end of each file")
    parser.add_argument("--new", action="store_true", help="print only evidence no earlier --new run printed")
    parser.add_argument("--session", help="with --around: the id, or its start, of one transcript to read")
    parser.add_argument("--around", metavar="PATTERN", help="print what surrounds each match in --session")
    parser.add_argument("--width", type=int, default=4, help="lines either side of a match")
    args = parser.parse_args()
    if args.session or args.around:
        if not (args.session and args.around):
            parser.error("--session and --around go together")
        return around(Path(args.root), args.session, args.around, args.width)

    seen_file = state_dir() / "lookout-seen.json"
    cutoff = time.time() - args.since * 3600
    newest = installed()
    seen = _seen(seen_file) if args.new else set()
    fresh: set[str] = set()
    quiet: list[str] = []
    live = running()
    for path in sorted(Path(args.root).glob("*/*.jsonl")):
        if args.match and args.match not in path.parent.name:
            continue
        if path.stat().st_mtime < cutoff:
            continue
        who, evidence = scan(path, args.cap)
        if not who["cwd"]:
            continue
        if args.new:
            keys = [f"{path.stem[:8]}:{line}" for line in evidence]
            fresh.update(keys)
            evidence = [line for line, key in zip(evidence, keys, strict=True) if key not in seen]
        idle = int((time.time() - path.stat().st_mtime) // 60)
        head = (
            f"{path.stem[:8]} {who['name'] or Path(who['cwd']).name} "
            f"[{role(who['name']) or who['branch'] or 'no role'}] "
            f"idle {idle}m{'' if live is None or path.stem in live else ' (closed)'}"
            f"{_spend(who)}{_age(who['deckhand'], newest)}"
        )
        if evidence:
            print(head)
            for line in evidence:
                print(line)
            print()
        else:
            quiet.append(head)
    if args.new:
        _remember(seen_file, seen | fresh)
    if quiet:
        print(f"Nothing {'new' if args.new else 'found'} in {len(quiet)} other sessions:")
        for line in quiet:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
