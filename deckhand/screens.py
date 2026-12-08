from __future__ import annotations

import re

from deckhand import review, signoff, versions
from deckhand.checks import KIND as CHECKS
from deckhand.records import Record

FOLD = 8
NOTHING = "Nothing found."
_ESCAPE = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|.)")
_RANK = {"P1": 0, "P2": 1}
Part = tuple[list[str], list[str]]


def finding(item: dict, where: str = "") -> str:
    found = f"{item['severity']} {item['id']} {item['lens']} {item['path']}:{item['line']} {item['summary']}"
    return f"- {where}{found}"


def folded(found: list[dict]) -> list[str]:
    sure = [f for f in found if f["confidence"] >= review.DOUBTFUL]
    doubtful = [f for f in found if f["confidence"] < review.DOUBTFUL]
    lines = [finding(f) for f in sure] or ([NOTHING] if not doubtful else [])
    return lines + (["doubtful:", *(finding(f) for f in doubtful)] if doubtful else [])


def ranked(found: list[dict], where: str = "") -> Part:
    ordered = sorted(found, key=lambda f: (_RANK.get(f["severity"], 2), -f["confidence"]))
    sure = [f for f in ordered if f["confidence"] >= review.DOUBTFUL]
    must = [finding(f, where) for f in sure if f["severity"] in _RANK]
    minor = [finding(f, where) for f in sure if f["severity"] not in _RANK]
    doubtful = [finding(f, f"{where}doubtful ") for f in ordered if f["confidence"] < review.DOUBTFUL]
    return must, minor + doubtful


def what_changed(records: list[Record], story: str, head: str | None) -> list[str]:
    summary = signoff.held_summary(records, story, head or "")
    if summary is None:
        return ["no change summary is saved at this head"]
    lines: list[str] = []
    for intent in summary.intents:
        lines += [intent.title, *(f"  {line}" for line in intent.lines)]
    lines += [f"new here: {n.text} ({n.path})" for n in summary.new_here]
    return lines or ["the change summary names no intent"]


def evidence(records: list[Record], story: str, head: str | None) -> list[str]:
    held = versions.held(records, CHECKS, story)
    if held is None:
        lines = ["checks: not run"]
    elif held.version != head:
        lines = [f"checks: last run at {held.version}, not this head"]
    elif held.data.get("passed"):
        commands = held.data.get("commands") or []
        lines = ["checks: passed at this head", *(f"ran: {c}" for c in commands)]
        lines += [] if commands else ["no checks are configured"]
    else:
        lines = [f"checks: {held.data.get('command')} failed", str(held.data.get("tail") or "")]
    summary = signoff.held_summary(records, story, head or "")
    if summary is not None:
        lines += [f"screenshot: {shot}" for shot in summary.screenshots]
        lines += [f"state diagram: {summary.state_diagram}"] if summary.state_diagram else []
    return lines


# The answer hook matches the question text exactly, so nothing in it may be lost in a copy.
def clean(lines: list[str]) -> list[str]:
    found = []
    for text in lines:
        for line in _ESCAPE.sub("", str(text)).expandtabs(4).splitlines():
            kept = "".join(c for c in line if c.isprintable()).rstrip()
            found += [kept] if kept.strip() else []
    return found


def fold(must: list[str], rest: list[str]) -> list[str]:
    must, rest = clean(must), clean(rest)
    room = max(FOLD - len(must), 0)
    if len(rest) <= room:
        return must + rest
    kept = max(room - 1, 0)
    return [*must, *rest[:kept], f"and {len(rest) - kept} more"]


def block(names: tuple[str, ...], parts: list[Part]) -> str:
    lines = []
    for n, (name, (must, rest)) in enumerate(zip(names, parts, strict=False), start=1):
        lines += [f"{n}. {name}", *(f"  {line}" for line in fold(must, rest))]
    return "\n".join(lines)
