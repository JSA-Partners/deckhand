from __future__ import annotations

import os
import re
from collections.abc import Collection, Mapping

from deckhand import fleet, queue
from deckhand.store.state import LocalState

KIND = "start"
FAILED = "start-failed:"
ASK_AFTER = 3
LONGEST = 120
# A short value such as "1" or "true" is no secret, and replacing it would shred the line.
SECRET_FLOOR = 8
ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
CONTROLS = re.compile(r"[\x00-\x1f\x7f]")


def clean(stderr: str) -> str:
    lines = [CONTROLS.sub("", line).strip() for line in ESCAPES.sub("", stderr).splitlines()]
    line = next((line for line in reversed(lines) if line), "")
    for value in sorted({v for v in os.environ.values() if len(v) >= SECRET_FLOOR}, key=len, reverse=True):
        line = line.replace(value, "[redacted]")
    return line if len(line) <= LONGEST else line[: LONGEST - 3].rstrip() + "..."


def failed(state: LocalState, name: str, label: str, stderr: str) -> None:
    held = state.get(f"{FAILED}{name}") or {}
    count = held.get("count") if isinstance(held.get("count"), int) else 0
    state.put(f"{FAILED}{name}", {"count": count + 1, "line": clean(stderr), "label": label})


def started(state: LocalState, name: str) -> None:
    state.drop(f"{FAILED}{name}")


# Retries go on after the person is asked, since the cause may clear on its own; a forgotten hand asks nothing.
def items(rows: Mapping[str, dict], hands: Collection[str]) -> list[queue.Item]:
    found = []
    for key in sorted(rows):
        body, name = rows[key], key.removeprefix(FAILED)
        count = body.get("count")
        if name not in hands or not isinstance(count, int) or count < ASK_AFTER:
            continue
        label = str(body.get("label") or fleet.ref_of(name))
        lines = [
            f"{label} failed to start {count} times: {body.get('line') or 'no error text'}",
            "deckhand keeps retrying; the cause is outside deckhand",
        ]
        found.append(queue.Item(KIND, queue.POLICY_RANK, fleet.ref_of(name), label, "", 0, lines, []))
    return found
