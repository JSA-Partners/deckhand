from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from deckhand import gh, git, policy
from deckhand.step import Refusal

BRANCH = "deckhand-policy"
TITLE = "chore: add deckhand policy"
BODY = "Adds the repository policy deckhand reads from the default branch. Stories start once this merges."
MISSING = "missing"
ADMIN = "admin_merge is on, so deckhand merges by admin bypass once signed off with checks passed"
LISTS = ("checks", "sensitive_paths", "sandbox_domains")


@dataclass(frozen=True)
class Facts:
    checks: list[str] = field(default_factory=list)
    sensitive_paths: list[str] = field(default_factory=list)
    sandbox_domains: list[str] = field(default_factory=list)
    design: bool = False
    admin_merge: bool = False


def parse(text: str) -> Facts:
    try:
        found = json.loads(text)
    except json.JSONDecodeError:
        raise Refusal("policy facts: not valid JSON") from None
    if not isinstance(found, dict):
        raise Refusal("policy facts: must be a JSON object")
    for key in found:
        if key not in (*LISTS, "design", "admin_merge"):
            raise Refusal(f"policy facts: unknown key {key}")
    for key in (*LISTS, "design"):
        if key not in found:
            raise Refusal(f"policy facts: {key} is missing")
    for key in LISTS:
        if not isinstance(found[key], list) or not all(isinstance(item, str) for item in found[key]):
            raise Refusal(f"policy facts: {key} must be a list of strings")
    for key in ("design", "admin_merge"):
        if not isinstance(found.get(key, False), bool):
            raise Refusal(f"policy facts: {key} must be true or false")
    return Facts(**found)


# A JSON string is a TOML basic string once DEL, which JSON leaves raw, is escaped.
def _string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _strings(values: list[str]) -> str:
    return "[" + ", ".join(_string(value) for value in values) + "]"


def render(label: str, facts: Facts) -> str:
    return "\n".join(
        [
            "# The label this repository carries on the team's board.",
            f"repository_label = {_string(label)}",
            "",
            "# The commands that lint and test the repository; checks run each one.",
            f"checks = {_strings(facts.checks)}",
            "",
            "# Path globs whose change a review flags for a closer look.",
            f"sensitive_paths = {_strings(facts.sensitive_paths)}",
            "",
            "# Whether the repository has interface or design work, which adds the design lens.",
            f"design = {'true' if facts.design else 'false'}",
            "",
            "# GitHub check names merge ignores, for a check that fails by design.",
            '# ignored_checks = ["deploy preview"]',
            "",
            "# Whether deckhand merges a signed-off story by admin bypass, past a review rule its owner cannot meet.",
            f"admin_merge = {'true' if facts.admin_merge else 'false'}",
            "",
            "# The hosts the tests reach, open to a hand's sandbox.",
            f"sandbox.domains = {_strings(facts.sandbox_domains)}",
            "",
            "# The commands checks run for a story at a risk tier, keyed by the tier from 0 to 4.",
            '# tier_tools.4 = ["lake build"]',
            "",
            "# The model checker; an exit code in violation means the model found a counterexample.",
            '# model = { check = "your model checker, reading $DECKHAND_MODEL and $DECKHAND_MODEL_CONFIG",'
            " violation = [1] }",
            "",
            "# The commands that generate contract tests and run them against a peer repository.",
            '# contract = { generate = "...", test = "..., reading $DECKHAND_CONTRACT_PEER" }',
            "",
            "# Lenses a review adds at a stage, plan or branch, named from .claude/deckhand/lenses/.",
            '# extra_lenses.branch = ["performance"]',
            "",
        ]
    )


def _fetch(clone: Path, runner: git.Runner) -> None:
    try:
        git.fetch(clone, runner)
    except git.GitError as error:
        raise Refusal(f"{clone / policy.FILE}: git could not fetch origin: {error}") from None


def _on_origin(clone: Path, runner: git.Runner) -> str | None:
    try:
        return policy.at_origin(clone, policy.FILE, runner)
    except Refusal as refusal:
        if str(refusal).endswith(policy.NOT_ON_ORIGIN):
            return None
        raise


def state(clone: Path, label: str, repo: str, runner: git.Runner = git.run) -> str:
    _fetch(clone, runner)
    if (text := _on_origin(clone, runner)) is not None:
        held = policy.Policy.parse(text, str(clone / policy.FILE))
        return f"on origin; {ADMIN}" if held.admin_merge else "on origin"
    found = gh.pr_for(BRANCH, repo, runner)
    if found:
        return f"pull request open {found['url']}"
    return f"{MISSING}; pass --policy {label}=FILE"


# The clone's own checkout is never touched: the file is committed in a scratch worktree at origin.
def propose(clone: Path, text: str, repo: str, runner: git.Runner = git.run) -> str:
    _fetch(clone, runner)
    if _on_origin(clone, runner) is not None:
        return ""
    found = gh.pr_for(BRANCH, repo, runner)
    if found:
        return found["url"]
    # A branch left by an earlier run is reopened as it stands, since a second push is not a fast-forward.
    if git.remote_branch(clone, BRANCH, runner):
        return gh.ensure_pr(BRANCH, repo, TITLE, BODY, False, runner)["url"]
    with git.detached(clone, policy.ORIGIN, runner) as scratch:
        target = scratch / policy.FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        git.call(["git", "add", "--force", "--", policy.FILE], scratch, runner)
        git.call(["git", "commit", "-m", TITLE, "--", policy.FILE], scratch, runner)
        git.push_head(scratch, BRANCH, runner)
        return gh.ensure_pr(BRANCH, repo, TITLE, BODY, False, runner)["url"]
