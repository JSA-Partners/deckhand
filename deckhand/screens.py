from __future__ import annotations

import re

from deckhand import review, signoff, versions, wording
from deckhand.checks import KIND as CHECKS
from deckhand.records import Record

NOTHING = "Nothing found."
_ESCAPE = re.compile(r"\x1b(\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|.)")


def finding(item: dict, where: str = "") -> str:
    found = f"{item['severity']} {item['id']} {item['lens']} {item['path']}:{item['line']} {item['summary']}"
    return f"- {where}{found}"


def folded(found: list[dict]) -> list[str]:
    sure = [f for f in found if f["confidence"] >= review.DOUBTFUL]
    doubtful = [f for f in found if f["confidence"] < review.DOUBTFUL]
    lines = [finding(f) for f in sure] or ([NOTHING] if not doubtful else [])
    return lines + (["doubtful:", *(finding(f) for f in doubtful)] if doubtful else [])


def decided(records: list[Record]) -> list[tuple[str, str]]:
    found = [(wording.plain(i), versions.answer(records, i, draft)) for i, draft in versions.drafts(records).items()]
    return [(item, answer) for item, answer in found if answer]


def what_changed(records: list[Record], story: str, head: str | None) -> list[str]:
    summary = signoff.held_summary(records, story, head or "")
    chosen = [f"- {item}: {answer}" for item, answer in decided(records)]
    chosen = ["decided in planning:", *chosen] if chosen else []
    if summary is None:
        return ["no change summary is saved at this head", *chosen]
    lines: list[str] = []
    for intent in summary.intents:
        lines += [intent.title, *(f"  {line}" for line in intent.lines)]
    lines += [f"new here: {n.text} ({n.path})" for n in summary.new_here]
    return [*(lines or ["the change summary names no intent"]), *chosen]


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


# A check tail holds terminal escapes, so only printable text reaches the chat.
def clean(lines: list[str]) -> list[str]:
    found = []
    for text in lines:
        for line in _ESCAPE.sub("", str(text)).expandtabs(4).splitlines():
            kept = "".join(c for c in line if c.isprintable()).rstrip()
            found += [kept] if kept.strip() else []
    return found
