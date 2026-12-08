from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

from deckhand import sections
from deckhand.step import Refusal

COSTS = ("correctness", "speed", "wording")
FOLDER = "improve"


@dataclass(frozen=True)
class Finding:
    number: int
    cost: str
    text: str


# A dropped number is never handed out again, so a finding keeps the number it was first called by.
@dataclass(frozen=True)
class Ledger:
    findings: tuple[Finding, ...] = ()
    next: int = 1


def next_version(current: str) -> str:
    major, minor, patch = (int(part) for part in current.split("."))
    return f"{major}.{minor}.{patch + 1}"


def path(state: Path, current: str) -> Path:
    return state / FOLDER / f"candidates-{next_version(current)}.md"


def _finding(found: object) -> Finding | None:
    if not isinstance(found, dict):
        return None
    number, cost, text = found.get("number"), found.get("cost"), found.get("text")
    if not isinstance(number, int) or isinstance(number, bool) or cost not in COSTS or not isinstance(text, str):
        return None
    return Finding(number, str(cost), text)


def read(file: Path) -> Ledger:
    try:
        body = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Ledger()
    except (OSError, UnicodeDecodeError) as error:
        raise Refusal(f"{file}: cannot be read: {error}") from None
    data = sections.data(body)
    if data is None:
        raise Refusal(f"{file}: has no deckhand tail; restore it or remove the file")
    findings = [_finding(entry) for entry in data.get("findings", [])] if isinstance(data.get("findings"), list) else []
    after = data.get("next")
    if None in findings or not isinstance(after, int) or isinstance(after, bool):
        raise Refusal(f"{file}: its deckhand tail is out of shape; restore it or remove the file")
    return Ledger(tuple(f for f in findings if f is not None), after)


def added(ledger: Ledger, cost: str, text: str) -> Ledger:
    if cost not in COSTS:
        raise Refusal(f"cost must be one of {', '.join(COSTS)}, not {cost!r}")
    if "\n" in text.strip():
        raise Refusal("a finding is one line")
    text = text.strip()
    if not text:
        raise Refusal("a finding needs text")
    if not text.isascii():
        raise Refusal("a finding is ASCII only: no em dashes, arrows or curly quotes")
    same = next((f for f in ledger.findings if f.text.casefold() == text.casefold()), None)
    if same is not None:
        raise Refusal(f"finding {same.number} already says that")
    return Ledger((*ledger.findings, Finding(ledger.next, cost, text)), ledger.next + 1)


def dropped(ledger: Ledger, number: int) -> Ledger:
    if not any(f.number == number for f in ledger.findings):
        raise Refusal(f"no finding {number} on the list")
    return replace(ledger, findings=tuple(f for f in ledger.findings if f.number != number))


def render(version: str, ledger: Ledger) -> str:
    lines = [f"# deckhand {version} candidates"]
    for cost in COSTS:
        held = [f for f in ledger.findings if f.cost == cost]
        if held:
            lines += ["", f"## {cost.capitalize()}", ""]
            lines += [f"{f.number}. {f.text}" for f in held]
    tail = {"findings": [vars(f) for f in ledger.findings], "next": ledger.next}
    return "\n".join(lines) + f"\n\n{sections.TAIL}\n{json.dumps(tail, indent=2)}\n{sections.FENCE}\n"
