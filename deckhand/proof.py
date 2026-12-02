from __future__ import annotations

import contextlib
import os
import secrets
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import commands, launch, models, tiers, versions
from deckhand.models import Model
from deckhand.policy import Policy, key_gap
from deckhand.step import Refusal

if TYPE_CHECKING:
    from deckhand.features import Feature
    from deckhand.store import Store

CHECKS = "checks"
LEAN_KEY = f"tier_tools.{tiers.LEAN}"
WRITE = "run build apply {ref} models to write these files, then commit them; checks run the model checker on them"
LEAN = (
    "At tier 4, write the Lean proof and a property-based test against a reference implementation;"
    " checks run them with the commands listed"
)


@dataclass(frozen=True)
class Plan:
    story: str
    commands: list[commands.Command]
    models: dict[str, Model]
    gaps: list[str]
    lean: bool


def _tools(policy: Policy, level: int, lean: bool) -> list[tuple[str, str]]:
    own = tiers.tools(policy.tier_tools, level, False)
    extra = tiers.tools(policy.tier_tools, level, lean)[len(own) :]
    return [(f"tier_tools.{level}", tool) for tool in own] + [(LEAN_KEY, tool) for tool in extra]


def plan(policy: Policy, store: Store, feature: Feature, story: dict, worktree: Path) -> Plan:
    records = feature.records.get(story["id"], [])
    level = versions.tier(records, story["id"])
    lean = versions.lean(records, story["id"]) is True
    found = [commands.Command(CHECKS, line, worktree, scrubbed=False) for line in policy.checks]
    tools = _tools(policy, level.level, lean) if level else []
    found += [commands.Command(key, tool, worktree) for key, tool in tools]
    tier_three = any(models.tier_three(feature, other) for other in feature.live)
    carried = models.carried(models.skeletons(store, feature), feature, story) if tier_three else {}
    own = models.checked(records, story["id"]) if models.tier_three(feature, story) else None
    if own is not None:
        carried[story["identifier"]] = own
    gaps = [key_gap(LEAN_KEY, policy.repository_label)] if lean and not policy.tier_tools.get(tiers.LEAN) else []
    gaps += [key_gap(models.KEY, policy.repository_label)] if carried and policy.model is None else []
    return Plan(story["identifier"], found, carried, gaps, lean)


def _matches(worktree: Path, path: str, text: str) -> bool:
    target = worktree / path
    return (
        not target.is_symlink()
        and target.is_file()
        and target.resolve().is_relative_to(worktree.resolve())
        and target.read_bytes() == text.encode("utf-8")
    )


def drift(worktree: Path, found: Plan) -> list[str]:
    return [
        f"{path} in the worktree differs from the approved model of {ref};"
        f" run build apply {found.story} models and commit it"
        for ref, model in found.models.items()
        for path, text in sorted(model.files.items())
        if not _matches(worktree, path, text)
    ]


def ready(found: Plan, worktree: Path) -> None:
    refused = [*found.gaps, *drift(worktree, found)]
    if refused:
        raise Refusal("\n".join(refused))


def run(found: Plan, policy: Policy, worktree: Path, runner: commands.Runner) -> list[commands.Outcome]:
    ran: list[commands.Outcome] = []
    for command in found.commands:
        ran.append(runner(command))
        if not ran[-1].passed:
            return ran
    for model in found.models.values():
        if policy.model is None:
            raise Refusal(key_gap(models.KEY, policy.repository_label))
        ran.append(models.main(model, policy.model, worktree, runner))
        if not ran[-1].passed:
            return ran
    return ran


def _union(found: Plan) -> dict[str, str]:
    files: dict[str, str] = {}
    owner: dict[str, str] = {}
    for ref, model in found.models.items():
        for path, text in model.files.items():
            if files.setdefault(path, text) != text:
                raise Refusal(f"{path} has different text in the models of {owner[path]} and {ref}")
            owner.setdefault(path, ref)
    models.no_folder_is_a_file(set(files))
    models.no_two_differ_in_case(set(files))
    return files


def _outside(worktree: Path, path: str) -> bool:
    target = worktree / path
    folders = [folder for folder in target.parents if folder.is_relative_to(worktree) and folder != worktree]
    return (
        target.is_symlink()
        or target.is_dir()
        or any(folder.is_symlink() or (folder.exists() and not folder.is_dir()) for folder in folders)
    )


def _folder(root: int, parts: list[str]) -> int:
    held = os.dup(root)
    for name in parts:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, dir_fd=held)
        try:
            opened = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=held)
        finally:
            os.close(held)
        held = opened
    return held


# A fresh entry renamed over the path never writes through a hard link or a symlink already there.
def _put(root: int, path: str, text: str) -> None:
    *parts, name = path.split("/")
    folder = _folder(root, parts)
    temporary = f".{name}.{secrets.token_hex(8)}"
    try:
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=folder)
        try:
            with os.fdopen(out, "wb") as stream:
                stream.write(text.encode("utf-8"))
            os.replace(temporary, name, src_dir_fd=folder, dst_dir_fd=folder)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=folder)
            raise
    finally:
        os.close(folder)


def write(worktree: Path, found: Plan) -> list[str]:
    if not found.models:
        raise Refusal(f"{found.story} carries no model")
    files = _union(found)
    for path in sorted(files):
        if any(fnmatch(path.lower(), pattern) for pattern in launch.CLAUDE_CONFIG):
            raise Refusal(f"{path} is Claude Code's configuration; a model file may not write it")
        if _outside(worktree, path):
            raise Refusal(f"{path} is not a file inside the worktree {worktree}")
    root = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for path, text in sorted(files.items()):
            try:
                _put(root, path, text)
            except OSError:
                raise Refusal(f"{path} is not a file inside the worktree {worktree}") from None
    finally:
        os.close(root)
    return sorted(files)


def runs(found: Plan, policy: Policy) -> list[dict]:
    listed = [{"key": c.key, "command": c.run} for c in found.commands]
    if policy.model is not None:
        listed += [
            {"key": models.KEY, "command": f"{policy.model.check} on the model of {ref}"} for ref in found.models
        ]
    return listed


def _own(found: Plan) -> dict | None:
    model = found.models.get(found.story)
    if model is None:
        return None
    return {"states": model.states, "invariants": [{"name": i.name, "says": i.says} for i in model.invariants]}


def context(found: Plan, drifted: list[str]) -> dict:
    return {
        "tools": [{"key": c.key, "command": c.run} for c in found.commands if c.key != CHECKS],
        "models": {ref: sorted(model.files) for ref, model in found.models.items()},
        "drift": drifted,
        "model": _own(found),
    }


def lines(found: Plan, drifted: list[str]) -> list[str]:
    shown: list[str] = []
    if found.models:
        shown += ["models:", *(f"- {ref}: {', '.join(sorted(m.files))}" for ref, m in found.models.items())]
        shown += [WRITE.format(ref=found.story), *drifted]
    own = _own(found)
    if own is not None:
        shown += ["states:", *(f"- {state}" for state in own["states"])]
        shown += ["invariants:", *(f"- {i['name']}: {i['says']}" for i in own["invariants"])]
    return shown + ([LEAN] if found.lean else [])
