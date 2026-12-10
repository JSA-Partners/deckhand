from __future__ import annotations

import difflib
import os
from pathlib import Path

FOLDER = "plans"


def path(state: Path, subject: str, version: str) -> Path:
    return state / FOLDER / subject / f"{version}.md"


def save(state: Path, subject: str, version: str, text: str) -> Path:
    found = path(state, subject, version)
    found.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for folder in (state, state / FOLDER, found.parent):
        folder.chmod(0o700)
    fd = os.open(found, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(text.encode())
    return found


def saved(state: Path, subject: str, version: str) -> str | None:
    try:
        return path(state, subject, version).read_bytes().decode()
    except (OSError, UnicodeDecodeError):
        return None


def diff(old: str, new: str) -> str:
    lines = difflib.unified_diff(old.splitlines(True), new.splitlines(True), "reviewed", "revised")
    return "".join(lines)
