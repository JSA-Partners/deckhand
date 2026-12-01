from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deckhand import git
from deckhand.step import Refusal

STAGES = ("plan", "branch")
FILE = ".claude/deckhand.toml"
ORIGIN = "origin/HEAD"
UNSET = f"{ORIGIN} is not set in this clone; run git remote set-head origin --auto"
NOT_ON_ORIGIN = "not on origin's default branch"
NO_CLONE = "no such directory"
NOT_A_REPOSITORY = "not a git repository"
TIER_KEYS = ("0", "1", "2", "3", "4")
DOMAIN = "must be a hostname, or *. and a hostname of two labels or more"
HOST = re.compile(r"(?!-)[a-z0-9-]+(\.[a-z0-9-]+)*(?<!-)")
KEYS = frozenset(
    {
        "repository_label",
        "tier_tools",
        "checks",
        "sensitive_paths",
        "ignored_checks",
        "extra_lenses",
        "design",
        "second_signoff",
        "sandbox",
    }
)


@dataclass(frozen=True)
class Policy:
    repository_label: str
    tier_tools: dict[int, list[str]] = field(default_factory=dict)
    checks: list[str] = field(default_factory=list)
    sensitive_paths: list[str] = field(default_factory=list)
    ignored_checks: list[str] = field(default_factory=list)
    extra_lenses: dict[str, list[str]] = field(default_factory=dict)
    design: bool = False
    second_signoff: bool = False
    sandbox_domains: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, clone: Path, runner: git.Runner = git.run) -> Policy:
        return cls.parse(at_origin(clone, FILE, runner), str(clone / FILE))

    @classmethod
    def parse(cls, text: str, where: str) -> Policy:
        try:
            table = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            raise Refusal(f"{where}: not valid TOML") from None
        for key in table:
            if key not in KEYS:
                raise Refusal(f"{where}: unknown key {key}")
        label = table.get("repository_label")
        if not isinstance(label, str) or not label:
            raise Refusal(f"{where}: repository_label must be a non-empty string")
        return cls(
            repository_label=label,
            tier_tools=_tier_tools(where, table.get("tier_tools", {})),
            checks=_strings(where, "checks", table.get("checks", [])),
            sensitive_paths=_strings(where, "sensitive_paths", table.get("sensitive_paths", [])),
            ignored_checks=_strings(where, "ignored_checks", table.get("ignored_checks", [])),
            extra_lenses=_extra_lenses(where, table.get("extra_lenses", {})),
            design=_flag(where, table, "design"),
            second_signoff=_flag(where, table, "second_signoff"),
            sandbox_domains=_sandbox_domains(where, table.get("sandbox", {})),
        )


# A hand may edit the checkout's copy; only what is merged on origin is policy.
def at_origin(clone: Path, path: str, runner: git.Runner = git.run) -> str:
    where = clone / path
    if not clone.is_dir():
        raise Refusal(f"{where}: {NO_CLONE}")
    try:
        shown = runner(["git", "show", f"{ORIGIN}:{path}"], clone, None)
        if shown.returncode == 0:
            return shown.stdout
        if runner(["git", "rev-parse", "--git-dir"], clone, None).returncode != 0:
            raise Refusal(f"{where}: {NOT_A_REPOSITORY}")
        unset = runner(["git", "rev-parse", "--verify", "--quiet", ORIGIN], clone, None).returncode != 0
    except git.GitError as error:
        raise Refusal(f"{where}: git could not read origin: {error}") from None
    if unset:
        raise Refusal(f"{where}: {UNSET}")
    raise Refusal(f"{where}: {NOT_ON_ORIGIN}")


def described(rule: str, clone: Path, label: str) -> str:
    detail = rule.removeprefix(f"{clone / FILE}: ")
    if detail == NOT_ON_ORIGIN:
        return f"{FILE} is not on origin's default branch of clone {label}; merge the setup pull request"
    if detail == UNSET:
        return f"{ORIGIN} is not set in clone {label}; run git remote set-head origin --auto"
    if detail == NO_CLONE:
        return f"clone {label} has no directory at {clone}"
    if detail == NOT_A_REPOSITORY:
        return f"clone {label} at {clone} is not a git repository"
    if detail.startswith("not valid TOML"):
        return f"{FILE} {detail.replace('not valid TOML', 'is not valid TOML', 1)} in clone {label}"
    return f"{detail} in {FILE} of clone {label}"


def _flag(where: str, table: dict, name: str) -> bool:
    value = table.get(name, False)
    if not isinstance(value, bool):
        raise Refusal(f"{where}: {name} must be true or false")
    return value


def _strings(where: str, name: str, value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Refusal(f"{where}: {name} must be a list of strings")
    return value


def _tier_tools(where: str, value: Any) -> dict[int, list[str]]:
    if not isinstance(value, dict):
        raise Refusal(f"{where}: tier_tools must be a table")
    tools = {}
    for key, names in value.items():
        if key not in TIER_KEYS:
            raise Refusal(f"{where}: tier_tools key {key!r} is not a tier from 0 to 4")
        tools[int(key)] = _strings(where, f"tier_tools.{key}", names)
    return tools


def _extra_lenses(where: str, value: Any) -> dict[str, list[str]]:
    if not isinstance(value, dict):
        raise Refusal(f"{where}: extra_lenses must be a table")
    found = {}
    for stage, lenses in value.items():
        if stage not in STAGES:
            raise Refusal(f"{where}: extra_lenses key {stage!r} is not a stage, plan or branch")
        names = _strings(where, f"extra_lenses.{stage}", lenses)
        for name in names:
            if not name or "/" in name or name.endswith(".md"):
                raise Refusal(f"{where}: extra_lenses.{stage} entry {name!r} must be a lens name, not a path")
            if any(ord(char) < 0x20 or ord(char) == 0x7F for char in name):
                raise Refusal(f"{where}: extra_lenses.{stage} entry {name!r} must not hold a control character")
        found[stage] = names
    return found


def _sandbox_domains(where: str, value: Any) -> list[str]:
    if not isinstance(value, dict):
        raise Refusal(f"{where}: sandbox must be a table")
    for key in value:
        if key != "domains":
            raise Refusal(f"{where}: unknown key sandbox.{key}")
    domains = _strings(where, "sandbox.domains", value.get("domains", []))
    for entry in domains:
        name = entry.removeprefix("*.")
        if not HOST.fullmatch(name) or (name != entry and "." not in name):
            raise Refusal(f"{where}: sandbox.domains entry {entry!r} {DOMAIN}")
    return domains
