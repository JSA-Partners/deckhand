from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from deckhand.git import GitError, Runner, call, run, stderr_tail


class GhError(GitError):
    pass


class HeadMoved(GhError):
    pass


class Conflict(GhError):
    pass


class Malformed(GhError):
    pass


@dataclass(frozen=True)
class Checks:
    state: str
    failing: list[str] = field(default_factory=list)


def gh(argv: list[str], runner: Runner, cwd: Path | None = None) -> str:
    try:
        return call(["gh", *argv], cwd, runner)
    except GitError as error:
        raise GhError(error.command, error.code, error.stderr_tail) from None


def pr_for(branch: str, repo: str, runner: Runner = run) -> dict | None:
    out = gh(
        ["pr", "list", "--repo", repo, "--head", branch, "--state", "open",
         "--json", "number,url,isDraft,headRefOid,mergeable", "--limit", "1"],
        runner,
    )  # fmt: skip
    found = json.loads(out)
    return found[0] if found else None


# GitHub's own fact that a pull request merged, read by its number or by its branch.
def merged_pr(repo: str, runner: Runner = run, number: int | None = None, branch: str = "") -> dict | None:
    fields = "number,url,state,headRefOid"
    if number is not None:
        found = json.loads(gh(["pr", "view", str(number), "--repo", repo, "--json", fields], runner))
        return found if isinstance(found, dict) and found.get("state") == "MERGED" else None
    if not branch:
        return None
    out = gh(
        ["pr", "list", "--repo", repo, "--head", branch, "--state", "merged",
         "--json", fields, "--limit", "1"],
        runner,
    )  # fmt: skip
    found = json.loads(out)
    return found[0] if found else None


def ensure_pr(branch: str, repo: str, title: str, body: str, draft: bool, runner: Runner = run) -> dict:
    existing = pr_for(branch, repo, runner)
    if existing:
        return existing
    flags = ["--draft"] if draft else []
    gh(["pr", "create", "--repo", repo, *flags, "--head", branch, "--title", title, "--body", body], runner)
    created = pr_for(branch, repo, runner)
    if created is None:
        raise GhError("gh pr", 0, "pull request not found after create")
    return created


def close_pr(branch: str, repo: str, runner: Runner = run) -> dict | None:
    found = pr_for(branch, repo, runner)
    if found is not None and found.get("isDraft"):
        gh(["pr", "close", str(found["number"]), "--repo", repo], runner)
    return found


def mark_ready(number: int, repo: str, runner: Runner = run) -> None:
    gh(["pr", "ready", str(number), "--repo", repo], runner)


def mark_draft(number: int, repo: str, runner: Runner = run) -> None:
    gh(["pr", "ready", str(number), "--repo", repo, "--undo"], runner)


def checks(number: int, repo: str, runner: Runner = run, ignored: Sequence[str] = ()) -> Checks:
    argv = ["gh", "pr", "checks", str(number), "--repo", repo, "--json", "name,bucket"]
    try:
        done = runner(argv, None, None)
    except GitError as error:
        raise GhError(error.command, error.code, error.stderr_tail) from None
    rows = _rows(done.stdout)
    if rows is None:
        if "no checks reported" in done.stderr.lower():
            return Checks("pass")
        raise GhError("gh pr", done.returncode, stderr_tail(done.stderr))
    rows = [r for r in rows if r["name"] not in ignored]
    failing = [r["name"] for r in rows if r["bucket"] in ("fail", "cancel")]
    if failing:
        return Checks("fail", failing)
    if any(r["bucket"] == "pending" for r in rows):
        return Checks("pending")
    return Checks("pass")


def merge_pinned(number: int, repo: str, head: str, runner: Runner = run) -> None:
    try:
        gh(
            ["pr", "merge", str(number), "--repo", repo, "--squash",
             "--match-head-commit", head],
            runner,
        )  # fmt: skip
    except GhError as error:
        said = error.stderr_tail.lower()
        if "head branch was modified" in said:
            raise HeadMoved(error.command, error.code, error.stderr_tail) from None
        if "not mergeable" in said:
            raise Conflict(error.command, error.code, error.stderr_tail) from None
        raise


def repo_name(clone: Path, runner: Runner = run) -> str:
    out = gh(["repo", "view", "--json", "nameWithOwner"], runner, cwd=clone)
    try:
        name = json.loads(out)["nameWithOwner"]
    except (json.JSONDecodeError, KeyError, TypeError):
        name = None
    if not isinstance(name, str):
        raise Malformed("gh repo view", 0, "its answer holds no nameWithOwner")
    return name


def _rows(stdout: str) -> list[dict] | None:
    try:
        rows = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return rows if isinstance(rows, list) else None
