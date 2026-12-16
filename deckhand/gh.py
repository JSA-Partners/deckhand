from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from deckhand.git import GitError, Runner, call, run, stderr_tail


class GhError(GitError):
    pass


class HeadMoved(GhError):
    pass


class Conflict(GhError):
    pass


class RuleBlocked(GhError):
    pass


class Behind(RuleBlocked):
    pass


class Malformed(GhError):
    pass


BEHIND = "not up to date with the base branch"
RULE_BLOCKS = (
    "base branch policy prohibits",
    "rule violations found",
    "approving review",
    "required status check",
)
# The rules an admin merge may skip or that deckhand holds itself; any other kind stops one.
HELD_RULES = frozenset(
    {
        "creation",
        "deletion",
        "non_fast_forward",
        "required_linear_history",
        "pull_request",
        "required_status_checks",
    }
)
ANY_APP = -1


@dataclass(frozen=True)
class Checks:
    state: str
    failing: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Target:
    base: str
    default: str
    head: str
    ready: bool
    mergeable: bool


@dataclass(frozen=True)
class Rules:
    checks: frozenset[tuple[str, int | None]]
    unheld: list[str]


@dataclass(frozen=True)
class Reported:
    name: str
    app: int | None
    bucket: str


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


MERGED_FIELDS = "number,url,state,headRefName,headRefOid"


def pr_view(number: int, repo: str, runner: Runner = run) -> dict:
    found = json.loads(gh(["pr", "view", str(number), "--repo", repo, "--json", MERGED_FIELDS], runner))
    return found if isinstance(found, dict) else {}


def merged_prs(branch: str, repo: str, runner: Runner = run) -> list[dict]:
    argv = ["pr", "list", "--repo", repo, "--head", branch, "--state", "merged", "--json", MERGED_FIELDS]
    found = json.loads(gh(argv, runner))
    return found if isinstance(found, list) else []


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


def target(number: int, repo: str, runner: Runner = run) -> Target:
    path = f"repos/{repo}/pulls/{number}"
    found = _api(path, runner)
    try:
        base, ready = found["base"], found["state"] == "open" and found["draft"] is False
        default = base["repo"]["default_branch"]
        return Target(base["ref"], default, found["head"]["sha"], ready, found["mergeable"] is True)
    except (KeyError, TypeError):
        raise _malformed(path) from None


# The rules endpoint names a required check even when nothing has reported it, which gh pr checks cannot.
def rules(repo: str, base: str, runner: Runner = run) -> Rules:
    branch = quote(base, safe="")
    path = f"repos/{repo}/rules/branches/{branch}"
    pages = _pages(path, runner)
    classic = _api(f"repos/{repo}/branches/{branch}", runner)
    try:
        found = [rule for page in pages for rule in page]
        wanted = [
            (check["context"], check.get("integration_id"))
            for rule in found
            if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]
        ]
        older = classic["protection"]["required_status_checks"]
        named = [(check["context"], check["app_id"]) for check in older.get("checks", [])]
        wanted += named
        wanted += [(name, None) for name in older.get("contexts", []) if name not in dict(named)]
        checks = frozenset((name, None if app == ANY_APP else app) for name, app in wanted)
        return Rules(checks, sorted({rule["type"] for rule in found} - HELD_RULES))
    except (AttributeError, KeyError, TypeError):
        raise _malformed(path) from None


def reported(repo: str, head: str, runner: Runner = run) -> list[Reported]:
    path = f"repos/{repo}/commits/{head}"
    run_pages, status_pages = _pages(f"{path}/check-runs", runner), _pages(f"{path}/status", runner)
    try:
        runs = [item for page in run_pages for item in page["check_runs"]]
        rows = [Reported(r["name"], r["app"]["id"], _run_bucket(r)) for r in runs if not _replaced(r, runs)]
        states = {"success": "pass", "pending": "pending"}
        statuses = [item for page in status_pages for item in page["statuses"]]
        return rows + [Reported(s["context"], None, states.get(s["state"], "fail")) for s in statuses]
    except (KeyError, TypeError):
        raise _malformed(path) from None


def default_file(repo: str, path: str, runner: Runner = run) -> str:
    return gh(["api", "-H", "Accept: application/vnd.github.raw+json", f"repos/{repo}/contents/{path}"], runner)


def merge_pinned(number: int, repo: str, head: str, runner: Runner = run, *, admin: bool = False) -> None:
    try:
        gh(
            ["pr", "merge", str(number), "--repo", repo, "--squash",
             "--match-head-commit", head, *(["--admin"] if admin else [])],
            runner,
        )  # fmt: skip
    except GhError as error:
        said = error.stderr_tail.lower()
        if "head branch was modified" in said:
            raise HeadMoved(error.command, error.code, error.stderr_tail) from None
        if BEHIND in said:
            raise Behind(error.command, error.code, error.stderr_tail) from None
        if any(words in said for words in RULE_BLOCKS):
            raise RuleBlocked(error.command, error.code, error.stderr_tail) from None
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


def _malformed(path: str) -> Malformed:
    return Malformed(f"gh api {path}", 0, "its answer is not in the expected shape")


def _api(path: str, runner: Runner, *flags: str) -> Any:
    try:
        return json.loads(gh(["api", *flags, path], runner))
    except json.JSONDecodeError:
        raise _malformed(path) from None


def _pages(path: str, runner: Runner) -> Any:
    return _api(f"{path}?per_page=100", runner, "--paginate", "--slurp")


def _run_bucket(found: dict) -> str:
    if found["status"] != "completed":
        return "pending"
    return {"success": "pass", "skipped": "skipping", "neutral": "skipping"}.get(found["conclusion"], "fail")


# A workflow that cancels its own older runs leaves them on the commit beside the run that counts.
def _replaced(found: dict, runs: list[dict]) -> bool:
    return found["conclusion"] == "cancelled" and any(
        r["id"] > found["id"] and (r["name"], r["app"]["id"]) == (found["name"], found["app"]["id"]) for r in runs
    )


def _rows(stdout: str) -> list[dict] | None:
    try:
        rows = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return rows if isinstance(rows, list) else None
