from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from deckhand import git, process, seeding, signoff, tuicr
from deckhand.actions import Seed
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.steps.build import WORKTREE
from deckhand.store.local import LocalRecords

OPEN = seeding.open_session
ME = "viewer-1"
STORY = {"id": "s1", "identifier": "ACME-1", "title": "t", "state": "In Progress", "assignee": ME, "labels": ["api"]}

FAKE = """import json, os, signal, sys, time
from pathlib import Path

here = Path(os.environ["FAKE_TUICR"])
args = sys.argv[1:]
with (here / "calls.log").open("a") as log:
    log.write(json.dumps(args) + "\\n")
sessions = here / "sessions.json"
if args[:1] == ["-r"]:
    if (here / "ignore-term").exists():
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    sys.stdout.write("\\x1b[c")
    sys.stdout.flush()
    last = args[1].split("..")[1][:7]
    sessions.write_text(json.dumps([{{"slug": f"repo@main/commits/{{last}}..{{last}}", "path": str(here / "s.json")}}]))
    while True:
        time.sleep(0.1)
elif args[:2] == ["review", "list"]:
    print("not json" if (here / "bad-json").exists() else (sessions.read_text() if sessions.exists() else "[]"))
elif args[:2] == ["review", "add"]:
    print("{{}}")
"""


def sh(*args: str, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin, here = tmp_path / "bin", tmp_path / "fake-tuicr"
    bin.mkdir()
    here.mkdir()
    (here / "tuicr.py").write_text(FAKE.format())
    script = bin / "tuicr"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{here / "tuicr.py"}" "$@"\n')
    script.chmod(0o755)
    monkeypatch.setattr(process, "_untrusted_roots", lambda extra=(): [])
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin), "/usr/bin", "/bin"]))
    monkeypatch.setenv("FAKE_TUICR", str(here))
    monkeypatch.setattr(seeding, "open_session", OPEN)
    return here


def calls(here: Path) -> list[list[str]]:
    log = here / "calls.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def added(here: Path) -> list[list[str]]:
    return [call[2:] for call in calls(here) if call[:2] == ["review", "add"]]


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str, str]:
    work = tmp_path / "work"
    work.mkdir()
    sh("git", "init", "-q", "-b", "main", cwd=work)
    sh("git", "config", "user.email", "t@t", cwd=work)
    sh("git", "config", "user.name", "t", cwd=work)
    (work / "f.txt").write_text("".join(f"l{n}\n" for n in range(1, 21)))
    sh("git", "add", ".", cwd=work)
    sh("git", "commit", "-qm", "base", cwd=work)
    base = sh("git", "rev-parse", "HEAD", cwd=work)
    lines = [f"l{n}\n" for n in range(1, 21)]
    lines[14] = "changed 15\n"
    lines.insert(16, "added after 16\n")
    (work / "f.txt").write_text("".join(lines))
    (work / "g.txt").write_text("new\n")
    sh("git", "add", ".", cwd=work)
    sh("git", "commit", "-qm", "review: selected hunks", cwd=work)
    return work, base, sh("git", "rev-parse", "HEAD", cwd=work)


def action(work: Path, base: str, sha: str) -> Seed:
    hunks = (("f.txt", "contract site"), ("g.txt", "new here: g"))
    return Seed("seed:ACME-1", "s1", work, base, sha, hunks)


def test_seeding_opens_the_review_range_and_adds_each_reason_on_its_lines(fake: Path, repo: tuple) -> None:
    work, base, sha = repo
    record = seeding.seed(action(work, base, sha))
    assert ["-r", f"{base}..{sha}"] in calls(fake)
    session = str(fake / "s.json")
    head = ["--session", session, "--repo", str(work)]
    assert added(fake) == [
        [*head, "--target-file", "f.txt", "--line", "15", "--end-line", "17", "--username", "deckhand", "--"]
        + ["contract site"],
        [*head, "--target-file", "g.txt", "--line", "1", "--end-line", "1", "--username", "deckhand", "--"]
        + ["new here: g"],
    ]
    assert (record.kind, record.subject, record.version, record.data) == (seeding.KIND, "s1", sha, {"seeded": 2})


def test_seeding_works_through_the_runner_the_engine_uses(fake: Path, repo: tuple) -> None:
    work, base, sha = repo
    record = seeding.seed(action(work, base, sha), git.alone)
    assert record.data == {"seeded": 2}


def test_a_session_the_person_opened_is_seeded_without_opening_another(fake: Path, repo: tuple) -> None:
    work, base, sha = repo
    slug = f"repo@main/commits/{sha[:7]}..{sha[:7]}"
    (fake / "sessions.json").write_text(json.dumps([{"slug": slug, "path": str(fake / "open.json")}]))
    assert seeding.seed(action(work, base, sha)).data == {"seeded": 2}
    assert not any(call[:1] == ["-r"] for call in calls(fake))
    assert all(call[1] == str(fake / "open.json") for call in added(fake))


def test_missing_tuicr_skips_seeding_and_says_why(fake: Path, repo: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    work, base, sha = repo
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    record = seeding.seed(action(work, base, sha))
    assert record.version == sha and record.data["seeded"] == 0 and "tuicr" in record.data["why"]
    assert calls(fake) == []


def test_a_tuicr_that_ignores_sigterm_is_killed_and_the_engine_goes_on(fake: Path, repo: tuple) -> None:
    work, base, sha = repo
    (fake / "ignore-term").touch()
    started = time.monotonic()
    assert seeding.seed(action(work, base, sha)).data == {"seeded": 2}
    assert time.monotonic() - started < seeding.OPEN_WAIT + seeding.QUIT_WAIT + 2


def test_a_tuicr_that_prints_no_json_leaves_comments_unseeded(fake: Path, repo: tuple) -> None:
    work, base, sha = repo
    (fake / "bad-json").touch()
    record = seeding.seed(action(work, base, sha))
    assert record.data["seeded"] == 0 and record.data["why"]
    assert added(fake) == []


def test_a_session_that_never_appears_leaves_comments_unseeded(
    fake: Path, repo: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, base, sha = repo
    monkeypatch.setattr(seeding, "OPEN_WAIT", 0.5)
    record = seeding.seed(action(work, "HEAD~0", "f" * 40))
    assert record.data["seeded"] == 0 and added(fake) == []


def test_a_left_out_hunk_moves_the_line_to_the_review_commits_own() -> None:
    diff = (
        "diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -40,3 +40,4 @@\n l39\n-l40\n+new 40\n+new 41\n l41\n"
    )
    assert seeding.places(diff, (("f.txt", "contract site"),)) == [("f.txt", 41, 42, "contract site")]


def test_a_hunk_with_no_new_line_is_a_file_comment() -> None:
    diff = "diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -3,2 +3,1 @@\n l2\n-l3\n"
    assert seeding.places(diff, (("f.txt", "invariant site"),)) == [("f.txt", None, None, "invariant site")]


def test_hunks_that_no_longer_pair_by_count_fall_back_to_file_comments() -> None:
    diff = "diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n@@ -1,1 +1,2 @@\n l1\n+two\n"
    pairs = (("f.txt", "first"), ("f.txt", "second"))
    assert seeding.places(diff, pairs) == [("f.txt", None, None, "first"), ("f.txt", None, None, "second")]


def built(sha: str | None = "r1", head: str = "c2") -> Record:
    hunks = [{"path": "f.txt", "reason": "contract site"}]
    return Record(signoff.TUICR, "s1", head, "agent:signoff", {"head": head, "base": "b0", "sha": sha, "hunks": hunks})


def held(*records: Record) -> list[Feature]:
    worktree = Record(WORKTREE, "s1", "acme-1-orders", "agent:build", {"branch": "acme-1-orders"})
    return [Feature({"id": "p1", "name": "Orders"}, [STORY], {"s1": [worktree, *records]})]


def test_a_built_review_commit_is_due_for_seeding_once_per_review_sha() -> None:
    clones = {"api": Path("/clone")}
    expected = Seed(
        "seed:ACME-1", "s1", Path("/clone/.worktrees/acme-1-orders"), "b0", "r1", (("f.txt", "contract site"),)
    )
    assert seeding.due(held(built()), ME, clones) == [expected]
    done = Record(seeding.KIND, "s1", "r1", "agent:engine", {"seeded": 1})
    assert seeding.due(held(built(), done), ME, clones) == []
    assert seeding.due(held(built(), done, built("r2")), ME, clones)[0].sha == "r2"


def test_nothing_is_due_without_a_review_commit_a_clone_or_the_story_being_mine() -> None:
    clones = {"api": Path("/clone")}
    assert seeding.due(held(built(sha=None)), ME, clones) == []
    assert seeding.due(held(built()), ME, {}) == []
    assert seeding.due(held(built()), "viewer-2", clones) == []


def test_run_writes_the_record_locally_and_never_seeds_a_sha_twice(fake: Path, repo: tuple, tmp_path: Path) -> None:
    work, base, sha = repo
    records = LocalRecords(tmp_path / "db")
    seeding.run(records, action(work, base, sha))
    seeding.run(records, action(work, base, sha))
    assert len(added(fake)) == 2
    assert [r.data for r in records.records("s1") if r.kind == seeding.KIND] == [{"seeded": 2}]


def test_any_unexpected_failure_still_records_one_line_and_no_text_of_it(
    fake: Path, repo: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, base, sha = repo

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("secret /Users/me/path")

    monkeypatch.setattr(tuicr, "session_for", broken)
    assert seeding.seed(action(work, base, sha)).data == {"seeded": 0, "why": "tuicr failed: RuntimeError"}


def test_a_many_line_tuicr_error_is_said_on_one_line(fake: Path, repo: tuple) -> None:
    work, base, sha = repo
    (fake / "tuicr.py").write_text("import sys\nprint('first\\nsecond', file=sys.stderr)\nsys.exit(3)\n")
    why = seeding.seed(action(work, base, sha)).data["why"]
    assert "\n" not in why and "first" in why and "second" in why
