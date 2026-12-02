from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

IDENTITY = ("-c", "user.name=Acme", "-c", "user.email=acme@example.test")


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


def bare_of(clone: Path) -> Path:
    return clone.parent / f"{clone.name}-origin.git"


def commit(clone: Path, files: dict[str, str | None]) -> None:
    bare = bare_of(clone)
    if not bare.exists():
        _git("init", "--quiet", "--bare", "-b", "main", str(bare))
    with tempfile.TemporaryDirectory() as tree:
        place = ("--git-dir", str(bare), "--work-tree", tree)
        for name, text in files.items():
            if text is None:
                _git(*place, "rm", "--quiet", "--cached", "--", name)
                continue
            (Path(tree) / name).parent.mkdir(parents=True, exist_ok=True)
            (Path(tree) / name).write_text(text, encoding="utf-8")
            _git(*place, "add", "--", name)
        _git(*IDENTITY, *place, "commit", "--quiet", "-m", "publish")


def publish(clone: Path, files: dict[str, str | None]) -> None:
    if not (clone / ".git").exists():
        clone.mkdir(parents=True, exist_ok=True)
        _git("init", "--quiet", "-b", "main", cwd=clone)
    for name in files:
        (clone / name).parent.mkdir(parents=True, exist_ok=True)
    commit(clone, files)
    if "origin" not in _git("remote", cwd=clone).split():
        _git("remote", "add", "origin", str(bare_of(clone)), cwd=clone)
    _git("fetch", "--quiet", "origin", cwd=clone)
    _git("remote", "set-head", "origin", "main", cwd=clone)


def answer(argv: list[str], cwd: Path | None) -> subprocess.CompletedProcess[str] | None:
    if argv[:2] != ["git", "show"] or not argv[2].startswith("origin/HEAD:") or cwd is None:
        return None
    path = cwd / argv[2].removeprefix("origin/HEAD:")
    if path.is_file():
        return subprocess.CompletedProcess(argv, 0, path.read_text(encoding="utf-8"), "")
    return subprocess.CompletedProcess(argv, 128, "", f"fatal: path '{argv[2]}' does not exist\n")
