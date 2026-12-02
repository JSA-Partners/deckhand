#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# ///
"""How long the person waits on deckhand's queue, from the machine's own records."""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import statistics
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

KIND = "queue-time"


def default_state() -> Path:
    return Path(os.environ.get("DECKHAND_STATE_DIR") or Path.home() / ".local" / "state" / "deckhand")


def open_readonly(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def load(db: Path, since: datetime) -> list[dict]:
    connection = open_readonly(db)
    try:
        bodies = connection.execute("SELECT body FROM records WHERE kind = ?", (KIND,)).fetchall()
    finally:
        connection.close()
    rows = []
    for (body,) in bodies:
        data = json.loads(body).get("data")
        if isinstance(data, dict) and _moment(data.get("shown")) >= since:
            rows.append(data)
    return rows


def _moment(text: object) -> datetime:
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)


def summary(rows: list[dict]) -> list[str]:
    waits: dict[str, list[float]] = defaultdict(list)
    unrecorded: dict[str, int] = defaultdict(int)
    for row in rows:
        if not row.get("answered"):
            continue
        kind = str(row.get("kind") or "unknown")
        waits[kind].append((_moment(row["answered"]) - _moment(row["shown"])).total_seconds())
        unrecorded[kind] += 0 if row.get("recorded") else 1
    lines = []
    for kind in sorted(waits):
        ordered = sorted(waits[kind])
        ninetieth = ordered[math.ceil(0.9 * len(ordered)) - 1]
        lines.append(
            f"{kind}: {len(ordered)} answered, median {_span(statistics.median(ordered))}, "
            f"90th percentile {_span(ninetieth)}, {unrecorded[kind]} with no record"
        )
    return lines


def _span(seconds: float) -> str:
    if seconds < 60:
        return f"{round(seconds)}s"
    if seconds < 3600:
        return f"{round(seconds / 60)}m"
    return f"{seconds / 3600:.1f}h"


def unanswered(state: Path, now: float) -> list[str]:
    folder = state / "pending"
    if not folder.is_dir():
        return []
    stale = [path for path in sorted(folder.iterdir()) if path.is_file() and now - path.stat().st_mtime > 86400]
    return [f"shown, never answered: {path.name} ({int((now - path.stat().st_mtime) // 86400)} days)" for path in stale]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=default_state())
    parser.add_argument("--since", type=int, default=14, help="days back to look")
    args = parser.parse_args()
    db = args.state / "deckhand.db"
    if not db.is_file():
        print(f"no deckhand.db in {args.state}")
        return 1
    since = datetime.now(UTC) - timedelta(days=args.since)
    lines = [*summary(load(db, since)), *unanswered(args.state, time.time())]
    print("\n".join(lines) if lines else "Nothing found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
