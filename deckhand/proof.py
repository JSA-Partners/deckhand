from __future__ import annotations

import contextlib
import os
import secrets
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import commands, config, contracts, git, launch, models, tiers, versions
from deckhand.contracts import Side
from deckhand.models import Model
from deckhand.policy import ORIGIN, Policy, key_gap
from deckhand.step import Refusal

if TYPE_CHECKING:
    from deckhand.features import Feature
    from deckhand.store import Store

CHECKS = "checks"
LISTED_ELSEWHERE = (CHECKS, contracts.GENERATE, contracts.TEST)
LEAN_KEY = f"tier_tools.{tiers.LEAN}"
WRITE = "run build apply {ref} models to write these files, then commit them; checks run the model checker on them"
LEAN = (
    "At tier 4, write the Lean proof and a property-based test against a reference implementation;"
    " checks run them with the commands listed"
)
RECORDED = "the failure is recorded. Fix it and run checks again:\n"
CHANGED = f"{contracts.GENERATE} changed the worktree; commit what it generates"
REWROTE = "{} changed the worktree: {}; commit what it changed, or ignore what it wrote, and run checks again"
CROSSING = (
    "This story crosses to {labels}: write the contract source from the Contract above, run {generate} and commit"
    " what it makes. Checks run {test} here and, on each other side whose policy has a [contract] table, its {test}"
    " at its default branch against this worktree."
)


@dataclass(frozen=True)
class Plan:
    story: str
    commands: list[commands.Command]
    models: dict[str, Model]
    gaps: list[str]
    lean: bool
    peers: list[str] = field(default_factory=list)


def _tools(policy: Policy, level: int, lean: bool) -> list[tuple[str, str]]:
    own = tiers.tools(policy.tier_tools, level, False)
    extra = tiers.tools(policy.tier_tools, level, lean)[len(own) :]
    return [(f"tier_tools.{level}", tool) for tool in own] + [(LEAN_KEY, tool) for tool in extra]


def _carried(store: Store, feature: Feature, story: dict) -> dict[str, Model]:
    tier_three = any(models.tier_three(feature, other) for other in feature.live)
    carried = models.carried(models.skeletons(store, feature), feature, story) if tier_three else {}
    own = (
        models.checked(feature.records.get(story["id"], []), story["id"]) if models.tier_three(feature, story) else None
    )
    if own is not None:
        carried[story["identifier"]] = own
    return carried


def stamps(found: dict[str, Model]) -> dict[str, str]:
    return {ref: models.version(model) for ref, model in found.items()}


def approved(store: Store, feature: Feature, story: dict) -> dict[str, str]:
    return stamps(_carried(store, feature, story))


def plan(policy: Policy, store: Store, feature: Feature, story: dict, worktree: Path) -> Plan:
    records = feature.records.get(story["id"], [])
    level = versions.tier(records, story["id"])
    lean = versions.algorithm(records, story["id"]) and versions.lean(records, story["id"]) is True
    found = [commands.Command(CHECKS, line, worktree, scrubbed=False) for line in policy.checks]
    tools = _tools(policy, level.level, lean) if level else []
    found += [commands.Command(key, tool, worktree) for key, tool in tools]
    carried = _carried(store, feature, story)
    gaps = [key_gap(LEAN_KEY, policy.repository_label)] if lean and not policy.tier_tools.get(tiers.LEAN) else []
    gaps += [key_gap(models.KEY, policy.repository_label)] if carried and policy.model is None else []
    peers = contracts.peers(store, feature, story)
    label = policy.repository_label
    if peers and contracts.lacking([label], {label: policy}.get):
        peers = []
    elif peers:
        found += contracts.own(policy, label, worktree, peers)
    return Plan(story["identifier"], found, carried, gaps, lean, peers)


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


def sides(found: Plan, worktree: Path, label: str, runner: git.Runner = git.run) -> AbstractContextManager[list[Side]]:
    clones = config.local().clones if found.peers else {}
    return contracts.other_sides(found.peers, clones, worktree, label, runner)


def _clean(outcome: commands.Outcome, worktree: Path, git_runner: git.Runner) -> commands.Outcome:
    paths = git.changed(worktree, git_runner) if outcome.passed else []
    if not paths:
        return outcome
    command = outcome.command
    return commands.Outcome(
        command, 1, CHANGED if command.key == contracts.GENERATE else REWROTE.format(command.run, ", ".join(paths))
    )


def run(
    found: Plan,
    policy: Policy,
    worktree: Path,
    runner: commands.Runner,
    git_runner: git.Runner = git.run,
    other: Sequence[Side] = (),
) -> list[commands.Outcome]:
    ran: list[commands.Outcome] = []
    for command in found.commands:
        ran.append(_clean(runner(command), worktree, git_runner))
        if not ran[-1].passed:
            return ran
    for model in found.models.values():
        if policy.model is None:
            raise Refusal(key_gap(models.KEY, policy.repository_label))
        ran.append(_clean(models.main(model, policy.model, worktree, runner), worktree, git_runner))
        if not ran[-1].passed:
            return ran
    for side in other:
        ran.append(_clean(runner(side.command), worktree, git_runner))
        if not ran[-1].passed:
            return ran
    return ran


def _side(other: Sequence[Side], outcome: commands.Outcome) -> Side | None:
    return next((side for side in other if side.command == outcome.command), None)


def crossed(other: Sequence[Side], ran: list[commands.Outcome]) -> list[dict]:
    return [
        {"label": side.label, "commit": side.commit, "passed": outcome.passed}
        for outcome in ran
        if (side := _side(other, outcome)) is not None
    ]


def refusal(failed: commands.Outcome, label: str, head: str, other: Sequence[Side]) -> str:
    name, tail, side = failed.command.run, failed.tail, _side(other, failed)
    if side is not None and failed.missing:
        return f"{commands.missing_rule(failed, side.label)}: {name} at {side.commit}\n{tail}"
    if failed.missing:
        return f"{commands.missing_rule(failed, label)}: {name}\n{tail}"
    if side is not None:
        return f"{name} of clone {side.label} at {side.commit} failed against this worktree at {head}; {RECORDED}{tail}"
    return f"{name} failed at {head}; {RECORDED}{tail}"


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
    files = models.union(found.models)
    for path in sorted(files):
        models.inside(path)
        if any(fnmatch(path.lower(), pattern) for pattern in launch.CLAUDE_CONFIG):
            raise Refusal(f"{path} is Claude Code's configuration; a model file may not write it")
        if _outside(worktree, path):
            raise Refusal(f"{path} is not a file inside the worktree {worktree}")
    try:
        root = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Refusal(f"the worktree {worktree} must be a folder, not a symlink") from None
    try:
        for path, text in sorted(files.items()):
            try:
                _put(root, path, text)
            except OSError:
                raise Refusal(f"{path} is not a file inside the worktree {worktree}") from None
    finally:
        os.close(root)
    return sorted(files)


def runs(found: Plan, policy: Policy, policy_of: Callable[[str], Policy | None] = lambda label: None) -> list[dict]:
    listed = [{"key": c.key, "command": c.run} for c in found.commands]
    if policy.model is not None:
        listed += [
            {"key": models.KEY, "command": f"{policy.model.check} on the model of {ref}"} for ref in found.models
        ]
    return listed + [
        {"key": contracts.TEST, "command": f"{contracts.TEST} of {label} at {ORIGIN} against this worktree"}
        for label in found.peers
        if not contracts.lacking([label], policy_of)
    ]


def _own(found: Plan) -> dict | None:
    model = found.models.get(found.story)
    if model is None:
        return None
    return {"states": model.states, "invariants": [{"name": i.name, "says": i.says} for i in model.invariants]}


def _crossing(found: Plan) -> dict | None:
    if not found.peers:
        return None
    named = {c.key: c.run for c in found.commands if c.key in (contracts.GENERATE, contracts.TEST)}
    return {"peers": found.peers, "generate": named.get(contracts.GENERATE), "test": named.get(contracts.TEST)}


def context(found: Plan, drifted: list[str]) -> dict:
    return {
        "crossing": _crossing(found),
        "tools": [{"key": c.key, "command": c.run} for c in found.commands if c.key not in LISTED_ELSEWHERE],
        "models": {ref: sorted(model.files) for ref, model in found.models.items()},
        "drift": drifted,
        "model": _own(found),
        "gaps": found.gaps,
    }


def lines(found: Plan, drifted: list[str]) -> list[str]:
    shown = [f"gap: {gap}" for gap in found.gaps]
    if found.models:
        shown += ["models:", *(f"- {ref}: {', '.join(sorted(m.files))}" for ref, m in found.models.items())]
        shown += [WRITE.format(ref=found.story), *drifted]
    own = _own(found)
    if own is not None:
        shown += ["states:", *(f"- {state}" for state in own["states"])]
        shown += ["invariants:", *(f"- {i['name']}: {i['says']}" for i in own["invariants"])]
    shown += [LEAN] if found.lean else []
    if found.peers:
        labels = ", ".join(found.peers)
        shown.append(CROSSING.format(labels=labels, generate=contracts.GENERATE, test=contracts.TEST))
        shown += [f"- {c.key}: {c.run}" for c in found.commands if c.key in (contracts.GENERATE, contracts.TEST)]
    return shown
