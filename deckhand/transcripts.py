from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path

from deckhand import git, sandbox

CHUNK = 262_144
CAP = 8_388_608
SHORT = 400
LINE = 400
HITS = 5
SECRET = re.compile(
    r"(?i)((?:authorization:\s*(?:bearer\s+)?|bearer\s+|\b[a-z_]*(?:token|key|secret|password)=)['\"]?)[^\s'\"]+"
)


def redact(text: str) -> str:
    return SECRET.sub(r"\1[redacted]", git.TOKEN.sub("[redacted]", text))


def projects() -> Path:
    return sandbox.claude_dir() / "projects"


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


# Read from the end, so a long session costs only its last few megabytes.
def records(path: Path, cap: int = CAP) -> list[dict]:
    out: list[dict] = []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        end = handle.tell()
        rest = b""
        read = 0
        while end > 0 and read < cap:
            size = min(CHUNK, end, cap - read)
            end -= size
            read += size
            handle.seek(end)
            lines = (handle.read(size) + rest).split(b"\n")
            rest = lines.pop(0)
            out.extend(_parsed(reversed(lines)))
        if end == 0:
            out.extend(_parsed([rest]))
    return out


def blocks(record: dict) -> list[dict]:
    content = (record.get("message") or {}).get("content")
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
    return ""


def plain(record: dict) -> str:
    content = (record.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return " ".join(str(b.get("text", "")) for b in blocks(record) if b.get("type") == "text")


def _results(record: dict) -> bool:
    return any(block.get("type") == "tool_result" for block in blocks(record))


# A long typed prompt is a brief, and its words are not a verdict.
def typed(record: dict) -> str:
    if record.get("type") != "user" or record.get("isMeta") or _results(record):
        return ""
    text = plain(record).strip()
    return "" if text.startswith("<") or len(text) > SHORT else text


def recent(root: Path, cutoff: float) -> list[Path]:
    found: list[tuple[float, Path]] = []
    try:
        listed = list(root.glob("*/*.jsonl"))
    except OSError:
        return []
    for path in listed:
        try:
            moment = path.stat().st_mtime
        except OSError:
            continue
        if moment >= cutoff:
            found.append((moment, path))
    return [path for _, path in sorted(found, key=lambda pair: pair[0], reverse=True)]


def _flat(path: Path) -> list[str]:
    out: list[str] = []
    for record in reversed(records(path, path.stat().st_size + 1)):
        content = (record.get("message") or {}).get("content")
        if isinstance(content, str) and record.get("type") == "user":
            out.append(f"USER {content}")
        for block in blocks(record):
            kind = block.get("type")
            if kind == "tool_use":
                given = block.get("input") or {}
                out.append(f"CALL {given.get('command') or json.dumps(given)}")
            elif kind == "tool_result":
                out.append(f"RES {result_text(block)}")
            elif kind == "text":
                out.append(("SAY " if record.get("type") == "assistant" else "USER ") + str(block.get("text", "")))
    return [" ".join(line.split()) for line in out]


def around(root: Path, session: str, pattern: str, width: int) -> list[str]:
    found = sorted(root.glob(f"*/{session}*.jsonl"))
    if len(found) != 1:
        return [f"{len(found)} transcripts start with {session}; give more of the id"]
    try:
        lines = _flat(found[0])
    except OSError:
        return [f"{session}: cannot be read"]
    every = [i for i, line in enumerate(lines) if re.search(re.escape(pattern), line, re.IGNORECASE)]
    hits = every[:HITS]
    out: list[str] = []
    shown = -1
    for hit in hits:
        start = max(hit - width, shown + 1)
        if start > shown + 1 and shown >= 0:
            out.append("...")
        for i in range(start, min(hit + width + 1, len(lines))):
            out.append(f"{'>' if i == hit else ' '} {redact(lines[i])[:LINE]}")
            shown = i
    if len(every) > HITS:
        out.append(f"{len(every) - HITS} more matches; narrow the text")
    return out or [f"nothing in {session} matches {pattern}"]
