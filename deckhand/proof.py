from __future__ import annotations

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
    carried = models.carried(models.skeletons(store, feature), feature, story)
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


def write(worktree: Path, found: Plan) -> list[str]:
    if not found.models:
        raise Refusal(f"{found.story} carries no model")
    root = worktree.resolve()
    files = {path: text for model in found.models.values() for path, text in model.files.items()}
    for path in sorted(files):
        if any(fnmatch(path.lower(), pattern) for pattern in launch.CLAUDE_CONFIG):
            raise Refusal(f"{path} is Claude Code's configuration; a model file may not write it")
        target = worktree / path
        folders = [folder for folder in target.parents if folder.is_relative_to(worktree) and folder != worktree]
        if (
            target.is_symlink()
            or target.is_dir()
            or any(folder.exists() and not folder.is_dir() for folder in folders)
            or not target.resolve().is_relative_to(root)
        ):
            raise Refusal(f"{path} is not a file inside the worktree {worktree}")
    for path, text in sorted(files.items()):
        (worktree / path).parent.mkdir(parents=True, exist_ok=True)
        (worktree / path).write_bytes(text.encode("utf-8"))
    return sorted(files)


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
