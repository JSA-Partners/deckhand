from __future__ import annotations

import fcntl
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from deckhand import config
from deckhand.process import GitError, Runner, run
from deckhand.process import alone as alone
from deckhand.process import trusted_path as trusted_path
from deckhand.step import Refusal, hand_role

TAIL_LINES = 5
EXCLUDE_LINE = "/.worktrees/"
TOKEN = re.compile(r"(gh[pousr]_|github_pat_|lin_api_|lin_oauth_)\w+")
# Without it, status and worktree diffs run git inside a nested repository a hand configured.
UNNESTED = "--ignore-submodules=all"
GITLINK = "160000"
NESTED = "a commit takes no nested repository: {}; remove it or list it in .gitignore"


def stderr_tail(stderr: str, count: int = TAIL_LINES) -> str:
    lines = stderr.strip().splitlines()[-count:]
    return TOKEN.sub("[redacted]", "\n".join(lines))


def call(argv: list[str], cwd: Path | None, runner: Runner, stdin: str | None = None) -> str:
    return streams(argv, cwd, runner, stdin)[0]


def streams(argv: list[str], cwd: Path | None, runner: Runner, stdin: str | None = None) -> tuple[str, str]:
    done = runner(argv, cwd, stdin)
    if done.returncode != 0:
        raise GitError(" ".join(argv[:2]), done.returncode, stderr_tail(done.stderr))
    return done.stdout, done.stderr


def working_directory(runner: Runner = run) -> Path:
    cwd = Path.cwd()
    if not hand_role():
        return cwd
    for clone in config.local().clones.values():
        listing = runner(["git", "worktree", "list", "--porcelain"], clone, None)
        listed = [
            Path(line[len("worktree ") :]) for line in listing.stdout.splitlines() if line.startswith("worktree ")
        ]
        if listing.returncode == 0 and any(path.is_dir() and path.samefile(cwd) for path in listed):
            return cwd
    raise Refusal(f"a hand runs deckhand only from its story worktree, not {cwd}")


def worktree_path(clone: Path, branch: str) -> Path:
    return clone / ".worktrees" / branch


def exclude_worktrees(clone: Path, runner: Runner = run) -> None:
    common = call(["git", "rev-parse", "--git-common-dir"], clone, runner).strip()
    exclude = clone / common / "info" / "exclude"
    held = exclude.read_text() if exclude.exists() else ""
    if EXCLUDE_LINE in held.splitlines():
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text(held + ("" if held.endswith("\n") or not held else "\n") + EXCLUDE_LINE + "\n")


def worktree_add(clone: Path, branch: str, base: str, runner: Runner = run) -> Path:
    path = worktree_path(clone, branch)
    exclude_worktrees(clone, runner)
    if path.exists():
        return path
    known = runner(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], clone, None)
    if known.returncode == 0:
        call(["git", "worktree", "add", str(path), branch], clone, runner)
    else:
        call(["git", "worktree", "add", "-b", branch, str(path), base], clone, runner)
    return path


def worktree_detached(clone: Path, name: str, base: str, runner: Runner = run) -> Path:
    path = worktree_path(clone, name)
    exclude_worktrees(clone, runner)
    if not path.exists():
        call(["git", "worktree", "add", "--detach", str(path), base], clone, runner)
    return path


# Without its own .git file, git in the path walks up and acts on the clone itself.
def is_worktree(clone: Path, path: Path, runner: Runner = run) -> bool:
    if not (path / ".git").is_file():
        return False
    listing = call(["git", "worktree", "list", "--porcelain"], clone, runner)
    listed = [Path(line[len("worktree ") :]) for line in listing.splitlines() if line.startswith("worktree ")]
    return any(entry.resolve() == path.resolve() for entry in listed)


def refresh_detached(clone: Path, path: Path, ref: str, runner: Runner = run) -> str:
    exclude_worktrees(clone, runner)
    if is_worktree(clone, path, runner):
        call(["git", "checkout", "--detach", ref], path, runner)
        return head(path, runner)
    if path.is_dir() and not any(path.iterdir()):
        path.rmdir()
    elif path.exists():
        raise Refusal(f"{path} is not a worktree of {clone} and is not empty; move it aside")
    call(["git", "worktree", "prune"], clone, runner)
    call(["git", "worktree", "add", "--detach", str(path), ref], clone, runner)
    return head(path, runner)


def clone_root(cwd: Path, runner: Runner = run) -> Path:
    try:
        common = call(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd, runner).strip()
    except GitError:
        raise Refusal(f"{cwd} is not in a git repository; run deckhand from the clone or a story worktree") from None
    return Path(common).parent


def head(worktree: Path, runner: Runner = run) -> str:
    return call(["git", "rev-parse", "HEAD"], worktree, runner).strip()


def known_head(worktree: Path, runner: Runner = run) -> str | None:
    try:
        return head(worktree, runner) or None
    except GitError:
        return None


def dirty(worktree: Path, runner: Runner = run) -> bool:
    return bool(changed(worktree, runner))


def changed(worktree: Path, runner: Runner = run) -> list[str]:
    status = call(["git", "status", "--porcelain", UNNESTED], worktree, runner)
    return [line[3:] for line in status.splitlines() if line.strip()]


def diff(worktree: Path, base: str, paths: list[str] | None = None, runner: Runner = run) -> str:
    argv = ["git", "-c", "core.quotePath=false", "diff", f"{base}...HEAD"]
    if paths:
        argv += ["--", *paths]
    return call(argv, worktree, runner)


def diff_since(worktree: Path, commit: str, runner: Runner = run) -> str:
    return call(["git", "diff", f"{commit}..HEAD"], worktree, runner)


# A base merged in since the review is taken out, so the diff holds only the story's own change.
def changed_since(worktree: Path, reviewed: str, base: str, runner: Runner = run) -> str:
    if is_ancestor(worktree, base, reviewed, runner):
        return diff_since(worktree, reviewed, runner)
    tree = call(["git", "merge-tree", "--write-tree", reviewed, base], worktree, runner).split("\n", 1)[0]
    return call(["git", "diff", tree, "HEAD"], worktree, runner)


def commits_between(path: Path, base: str, head: str, runner: Runner = run) -> list[str]:
    return call(["git", "log", "--oneline", f"{base}..{head}"], path, runner).splitlines()


# Without --no-renames a renamed file shows only its new path, so a moved instruction file would go unnamed.
def changed_files(worktree: Path, base: str, runner: Runner = run, *, head: str = "HEAD") -> list[str]:
    out = call(
        ["git", "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", f"{base}...{head}"],
        worktree,
        runner,
    )
    return out.splitlines()


def show(repo: Path, ref: str, path: str, runner: Runner = run) -> str:
    return call(["git", "show", f"{ref}:{path}"], repo, runner)


def ls_files(repo: Path, ref: str, runner: Runner = run) -> list[str]:
    return call(["git", "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", ref], repo, runner).splitlines()


def merge_base(repo: Path, a: str, b: str, runner: Runner = run) -> str:
    return call(["git", "merge-base", a, b], repo, runner).strip()


def is_ancestor(repo: Path, ancestor: str, descendant: str, runner: Runner = run) -> bool:
    return runner(["git", "merge-base", "--is-ancestor", ancestor, descendant], repo, None).returncode == 0


def unmerged(worktree: Path, runner: Runner = run) -> list[str]:
    return call(["git", "diff", "--name-only", "--diff-filter=U", UNNESTED], worktree, runner).splitlines()


def merging(worktree: Path, runner: Runner = run) -> bool:
    return runner(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], worktree, None).returncode == 0


def commit_all(worktree: Path, message: str, runner: Runner = run) -> None:
    # A second commit must never stage onto a gitlink the first has staged and not yet removed.
    with _locked(worktree, runner):
        _refuse_strays(worktree, runner)
        try:
            _stage(worktree, runner)
        finally:
            _refuse_strays(worktree, runner)
        call(["git", "commit", "-F", "-"], worktree, runner, stdin=message)


def _stage(worktree: Path, runner: Runner) -> None:
    argv = ["git", "status", "--porcelain=v2", "-z", "--no-renames", "--untracked-files=all", UNNESTED]
    paths, nested = [], []
    for record in call(argv, worktree, runner).split("\0"):
        # A path whose worktree matches the index is staged already, and git add fails on a staged deletion.
        if record.startswith("1 ") and record[3] != ".":
            paths.append(record.split(" ", 8)[8])
        elif record.startswith("u "):
            paths.append(record.split(" ", 10)[10])
        elif record.startswith("? "):
            (nested if record.endswith("/") else paths).append(record[2:].rstrip("/"))
    if nested:
        raise Refusal(NESTED.format(", ".join(nested)))
    links = {path for path, meta in _entries(["ls-files", "-s"], worktree, runner) if meta.startswith(GITLINK)}
    # A pathspec that reaches an index gitlink makes git add run status inside that repository.
    chosen = [path for path in paths if not any(_overlaps(path, link) for link in links)]
    if chosen:
        pathspecs = "".join(f":(literal){path}\0" for path in chosen)
        call(["git", "add", "--pathspec-from-file=-", "--pathspec-file-nul"], worktree, runner, stdin=pathspecs)


def _overlaps(path: str, link: str) -> bool:
    return path == link or path.startswith(f"{link}/") or link.startswith(f"{path}/")


def _refuse_strays(worktree: Path, runner: Runner) -> None:
    head = dict(_entries(["ls-tree", "-r", "HEAD"], worktree, runner))
    known = {(path, meta.split()[2]) for path, meta in head.items() if meta.startswith(GITLINK)}
    if merging(worktree, runner):
        merged = _entries(["ls-tree", "-r", "MERGE_HEAD"], worktree, runner)
        known |= {(path, meta.split()[2]) for path, meta in merged if meta.startswith(GITLINK)}
    strays = {}
    for path, meta in _entries(["ls-files", "-s"], worktree, runner):
        mode, sha, stage = meta.split()
        if mode == GITLINK and stage == "0" and (path, sha) not in known:
            strays[path] = sha
    if not strays:
        return
    lines = []
    for path, sha in sorted(strays.items()):
        lines.append(f"0 {'0' * len(sha)}\t{path}")
        if path in head:
            mode, _, blob = head[path].split()
            lines.append(f"{mode} {blob} 0\t{path}")
    call(["git", "update-index", "-z", "--index-info"], worktree, runner, stdin="".join(f"{line}\0" for line in lines))
    raise Refusal(NESTED.format(", ".join(sorted(strays))))


def _entries(argv: list[str], worktree: Path, runner: Runner) -> list[tuple[str, str]]:
    records = call(["git", argv[0], "-z", *argv[1:]], worktree, runner).split("\0")
    return [(path, meta) for meta, _, path in (record.partition("\t") for record in records) if path]


# Commits alone take it: a merge stages no hand pathspec, and git's index.lock already guards it.
@contextmanager
def _locked(worktree: Path, runner: Runner) -> Iterator[None]:
    gitdir = Path(call(["git", "rev-parse", "--path-format=absolute", "--git-dir"], worktree, runner).strip())
    with (gitdir / "deckhand-commit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def fetch_unnested(worktree: Path, runner: Runner = run) -> None:
    call(["git", "fetch", "--no-recurse-submodules", "origin"], worktree, runner)


def merge_from(worktree: Path, base: str, runner: Runner = run) -> list[str]:
    done = runner(["git", "merge", "--no-edit", "--ff", base], worktree, None)
    if done.returncode == 0:
        return []
    conflicts = unmerged(worktree, runner)
    if not conflicts:
        raise GitError("git merge", done.returncode, stderr_tail(done.stderr))
    return conflicts


# Merged in the object store alone, so a hand at work in the worktree sees nothing move.
def conflicts(worktree: Path, base: str, runner: Runner = run) -> bool:
    done = runner(["git", "merge-tree", "--write-tree", "HEAD", base], worktree, None)
    if done.returncode not in (0, 1):
        raise GitError("git merge-tree", done.returncode, stderr_tail(done.stderr))
    return done.returncode == 1


def abort_merge(worktree: Path, runner: Runner = run) -> None:
    call(["git", "merge", "--abort"], worktree, runner)


def fetch(clone: Path, runner: Runner = run) -> None:
    call(["git", "fetch", "origin", "--prune"], clone, runner)


def push(worktree: Path, branch: str, runner: Runner = run) -> None:
    call(["git", "push", "--set-upstream", "origin", branch], worktree, runner)


def remote_branch(clone: Path, branch: str, runner: Runner = run) -> bool:
    argv = ["git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"]
    return runner(argv, clone, None).returncode == 0


def push_head(worktree: Path, branch: str, runner: Runner = run) -> None:
    call(["git", "push", "origin", f"HEAD:refs/heads/{branch}"], worktree, runner)


@contextmanager
def detached(clone: Path, ref: str, runner: Runner = run) -> Iterator[Path]:
    scratch = Path(tempfile.mkdtemp(prefix="deckhand-"))
    try:
        call(["git", "worktree", "add", "--detach", str(scratch), ref], clone, runner)
        yield scratch
    finally:
        runner(["git", "worktree", "remove", "--force", str(scratch)], clone, None)
        shutil.rmtree(scratch, ignore_errors=True)


def apply_hunks(clone: Path, base: str, patch: str, message: str, ref: str, runner: Runner = run) -> str:
    with detached(clone, base, runner) as scratch:
        call(["git", "apply", "-"], scratch, runner, stdin=patch)
        call(["git", "add", "-A"], scratch, runner)
        call(["git", "commit", "-m", message], scratch, runner)
        sha = head(scratch, runner)
        call(["git", "update-ref", ref, sha], clone, runner)
        return sha
