from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from deckhand.step import Refusal, read_toml

FILE = "config.toml"
KEYS = frozenset(
    {"clones", "slot_cap", "team_key", "sandbox_write", "sandbox_read", "teams", "operator", "source", "open_tabs"}
)
OPERATOR = re.compile(r"[a-z][a-z0-9-]{0,31}")


def config_dir() -> Path:
    return Path(os.environ.get("DECKHAND_CONFIG_DIR") or Path.home() / ".config" / "deckhand")


# Claude Code expands only a leading ~/, and Python would also expand ~user.
def check_entries(local: LocalConfig) -> None:
    for key, entries in (("sandbox_write", local.sandbox_write), ("sandbox_read", local.sandbox_read)):
        for entry in entries:
            if any(ord(char) < 0x20 or ord(char) == 0x7F for char in entry):
                raise Refusal(f"{key} entry {entry!r} holds a control character")
            if not (entry == "~" or entry.startswith(("/", "~/"))):
                raise Refusal(f"{key} entry {entry!r} is not an absolute path")
            # A .. after a symlink leads somewhere other than the text reads.
            if ".." in entry.split("/"):
                raise Refusal(f"{key} entry {entry!r} has a .. segment")


def local() -> LocalConfig:
    return LocalConfig.load(config_dir() / FILE)


@dataclass(frozen=True)
class LocalConfig:
    clones: dict[str, Path] = field(default_factory=dict)
    slot_cap: int = 1
    team_key: str = ""
    sandbox_write: list[str] = field(default_factory=list)
    sandbox_read: list[str] = field(default_factory=list)
    teams: dict[str, str] = field(default_factory=dict)
    operator: str = ""
    source: Path | None = None
    open_tabs: bool = True

    @classmethod
    def load(cls, path: Path) -> LocalConfig:
        if not path.exists():
            return cls()
        table = read_toml(path)
        for key in table:
            if key not in KEYS:
                raise Refusal(f"{path}: unknown key {key}")
        clones = table.get("clones", {})
        if not isinstance(clones, dict):
            raise Refusal(f"{path}: clones must be a table")
        for label, clone in clones.items():
            if not isinstance(clone, str):
                raise Refusal(f"{path}: clones.{label} must be a path string")
            if not clone.strip():
                raise Refusal(f"{path}: clone {label} is empty")
        slot_cap = table.get("slot_cap", 1)
        if isinstance(slot_cap, bool) or not isinstance(slot_cap, int) or slot_cap < 1:
            raise Refusal(f"{path}: slot_cap must be a positive integer")
        team_key = table.get("team_key", "")
        if not isinstance(team_key, str):
            raise Refusal(f"{path}: team_key must be a string")
        sandbox_write = table.get("sandbox_write", [])
        if not isinstance(sandbox_write, list) or not all(isinstance(item, str) for item in sandbox_write):
            raise Refusal(f"{path}: sandbox_write must be a list of strings")
        sandbox_read = table.get("sandbox_read", [])
        if not isinstance(sandbox_read, list) or not all(isinstance(item, str) for item in sandbox_read):
            raise Refusal(f"{path}: sandbox_read must be a list of strings")
        teams = table.get("teams", {})
        if not isinstance(teams, dict):
            raise Refusal(f"{path}: teams must be a table")
        for key, id in teams.items():
            if not isinstance(id, str):
                raise Refusal(f"{path}: teams.{key} must be a team id string")
        operator = table.get("operator", "")
        if not isinstance(operator, str) or (operator and not OPERATOR.fullmatch(operator)):
            raise Refusal(f"{path}: operator must be a lowercase slug of at most 32 characters")
        source = table.get("source")
        if source is not None and (not isinstance(source, str) or not source.strip()):
            raise Refusal(f"{path}: source must be a path string")
        open_tabs = table.get("open_tabs", True)
        if not isinstance(open_tabs, bool):
            raise Refusal(f"{path}: open_tabs must be true or false")
        return cls(
            clones={label: Path(clone).expanduser() for label, clone in clones.items()},
            slot_cap=slot_cap,
            team_key=team_key,
            sandbox_write=sandbox_write,
            sandbox_read=sandbox_read,
            teams=teams,
            operator=operator,
            source=Path(source).expanduser() if source else None,
            open_tabs=open_tabs,
        )
