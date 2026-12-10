from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest

from deckhand import git, tuicr
from deckhand.step import Refusal


class Fake:
    def __init__(self, *replies: tuple[int, str, str]) -> None:
        self.calls: list[tuple[list[str], Path | None, str | None]] = []
        self.replies = list(replies)

    def __call__(self, argv, cwd=None, stdin=None):
        self.calls.append((argv, cwd, stdin))
        code, out, err = self.replies.pop(0) if self.replies else (0, "", "")
        return subprocess.CompletedProcess(argv, code, out, err)

    @property
    def argvs(self) -> list[list[str]]:
        return [c[0] for c in self.calls]


WT = Path("/clone/.worktrees/b")


def test_head_reads_rev_parse() -> None:
    fake = Fake((0, "abc123\n", ""))
    assert git.head(WT, fake) == "abc123"
    assert fake.calls == [(["git", "rev-parse", "HEAD"], WT, None)]


def test_a_head_that_cannot_be_read_is_unknown() -> None:
    assert git.known_head(WT, Fake((0, "abc123\n", ""))) == "abc123"
    assert git.known_head(WT, Fake((128, "", "fatal: not a git repository"))) is None


def test_dirty_reads_porcelain_status() -> None:
    fake = Fake((0, " M a.py\n", ""), (0, "", ""))
    assert git.dirty(WT, fake) is True
    assert git.dirty(WT, fake) is False
    assert fake.argvs[0] == ["git", "status", "--porcelain", "--ignore-submodules=all"]


def test_diff_with_and_without_paths() -> None:
    fake = Fake((0, "d1", ""), (0, "d2", ""))
    assert git.diff(WT, "main", runner=fake) == "d1"
    assert git.diff(WT, "main", ["a.py"], runner=fake) == "d2"
    assert fake.argvs == [
        ["git", "-c", "core.quotePath=false", "diff", "main...HEAD"],
        ["git", "-c", "core.quotePath=false", "diff", "main...HEAD", "--", "a.py"],
    ]


def test_changed_files_and_ls_files_split_lines() -> None:
    fake = Fake((0, "a.py\nb.py\n", ""), (0, "x\ny\n", ""))
    assert git.changed_files(WT, "main", fake) == ["a.py", "b.py"]
    assert git.ls_files(Path("/clone"), "main", fake) == ["x", "y"]
    assert fake.argvs == [
        ["git", "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", "main...HEAD"],
        ["git", "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", "main"],
    ]


def test_push_sets_upstream() -> None:
    fake = Fake()
    git.push(WT, "b", fake)
    assert fake.calls == [(["git", "push", "--set-upstream", "origin", "b"], WT, None)]


def repo_with_story(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("NAME", "EMAIL"):
        monkeypatch.setenv(f"GIT_AUTHOR_{key}", "t" if key == "NAME" else "t@t")
        monkeypatch.setenv(f"GIT_COMMITTER_{key}", "t" if key == "NAME" else "t@t")
    clone = tmp_path / "clone"
    clone.mkdir()

    def git_(*args: str) -> None:
        subprocess.run(["git", *args], cwd=clone, check=True, capture_output=True)

    git_("init", "-q", "-b", "main")
    (clone / "a.txt").write_text("one\n")
    git_("add", "a.txt")
    git_("commit", "-q", "-m", "base")
    return clone


def test_a_renamed_file_names_its_old_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = repo_with_story(tmp_path, monkeypatch)
    (clone / "CLAUDE.md").write_text("rules\n")
    subprocess.run(["git", "add", "CLAUDE.md"], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "rules"], cwd=clone, check=True)
    base = git.head(clone)
    subprocess.run(["git", "mv", "CLAUDE.md", "notes.md"], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "move"], cwd=clone, check=True)
    assert sorted(git.changed_files(clone, base, head=git.head(clone))) == ["CLAUDE.md", "notes.md"]


def test_a_non_ascii_path_is_named_as_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = repo_with_story(tmp_path, monkeypatch)
    base = git.head(clone)
    (clone / "caf\u00e9.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "caf\u00e9.py"], cwd=clone, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "cafe"], cwd=clone, check=True)
    assert git.changed_files(clone, base) == ["caf\u00e9.py"]
    assert git.ls_files(clone, "HEAD") == ["a.txt", "caf\u00e9.py"]


def test_apply_hunks_builds_in_a_scratch_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = repo_with_story(tmp_path, monkeypatch)
    story = git.worktree_add(clone, "story", "main")
    (story / "b.txt").write_text("extra\n")
    subprocess.run(["git", "add", "b.txt"], cwd=story, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "story"], cwd=story, check=True)
    before = git.head(story)
    patch = "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1,2 @@\n one\n+two\n"
    sha = git.apply_hunks(clone, "main", patch, "scratch", "refs/deckhand/reviewed/x")

    def out(*args: str, cwd: Path = clone) -> str:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

    assert git.head(story) == before
    assert out("branch", "--show-current", cwd=story) == "story"
    assert out("rev-parse", "refs/deckhand/reviewed/x") == sha
    assert out("diff", "--name-only", "main", sha) == "a.txt"
    assert out("show", f"{sha}:a.txt") == "one\ntwo"
    assert out("worktree", "list", "--porcelain").count("worktree ") == 2


def test_a_non_ascii_path_parses_to_its_own_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = repo_with_story(tmp_path, monkeypatch)
    story = git.worktree_add(clone, "story", "main")
    name = "caf\u00e9.py"
    (story / name).write_text("one\n")
    subprocess.run(["git", "add", name], cwd=story, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "story"], cwd=story, check=True)
    assert [hunk.path for hunk in tuicr.parse_hunks(git.diff(story, "main"))] == [name]


def reviewed_story(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sibling: str = "s.txt") -> tuple[Path, Path, str]:
    clone = repo_with_story(tmp_path, monkeypatch)
    story = git.worktree_add(clone, "story", "main")

    def commit(where: Path, name: str, text: str) -> None:
        (where / name).write_text(text)
        subprocess.run(["git", "add", name], cwd=where, check=True)
        subprocess.run(["git", "commit", "-q", "-m", name], cwd=where, check=True)

    commit(story, "b.txt", "one\ntwo\n")
    reviewed = git.head(story)
    commit(clone, sibling, "sibling\n")
    subprocess.run(["git", "merge", "-q", "--no-edit", "-X", "ours", "main"], cwd=story, check=True)
    commit(story, "b.txt", "one\nthree\n")
    return clone, story, reviewed


def test_changed_since_leaves_out_a_merged_sibling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, story, reviewed = reviewed_story(tmp_path, monkeypatch)
    changed = git.changed_since(story, reviewed, "main")
    assert "+three" in changed and "-two" in changed
    assert "s.txt" not in changed


def test_changed_since_without_a_new_base_is_the_plain_diff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone, story, reviewed = reviewed_story(tmp_path, monkeypatch)
    subprocess.run(["git", "merge", "-q", "--no-edit", "story"], cwd=clone, check=True)
    synced = git.head(story)
    assert git.changed_since(story, synced, "main") == git.diff_since(story, synced)
    assert git.changed_since(story, reviewed, git.merge_base(story, reviewed, "main")) == git.diff_since(
        story, reviewed
    )


def test_changed_since_a_sync_of_another_hunk_of_the_same_file_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = repo_with_story(tmp_path, monkeypatch)
    story = git.worktree_add(clone, "story", "main")

    def commit(where: Path, text: str) -> None:
        (where / "b.txt").write_text(text)
        subprocess.run(["git", "add", "b.txt"], cwd=where, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "b"], cwd=where, check=True)

    lines = [f"line {n}\n" for n in range(1, 7)]
    commit(clone, "".join(lines))
    subprocess.run(["git", "merge", "-q", "--no-edit", "main"], cwd=story, check=True)
    commit(story, "".join(["story\n", *lines[1:]]))
    reviewed, before = git.head(story), git.diff(story, "main")
    commit(clone, "".join([*lines[:2], "sibling\n", *lines[3:]]))
    subprocess.run(["git", "merge", "-q", "--no-edit", "main"], cwd=story, check=True)
    assert git.head(story) != reviewed
    assert git.diff(story, "main") != before
    assert git.changed_since(story, reviewed, "main") == ""


def test_changed_since_a_conflicting_base_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, story, reviewed = reviewed_story(tmp_path, monkeypatch, sibling="b.txt")
    with pytest.raises(git.GitError, match="merge-tree"):
        git.changed_since(story, reviewed, "main")


def test_apply_hunks_removes_the_scratch_worktree_when_apply_fails() -> None:
    fake = Fake((0, "", ""), (1, "", "error: patch failed"), (0, "", ""))
    with pytest.raises(git.GitError):
        git.apply_hunks(Path("/clone"), "main", "bad", "m", "refs/x", fake)
    assert fake.argvs[0][:5] == ["git", "worktree", "add", "--detach", fake.argvs[0][4]]
    assert fake.argvs[-1][:4] == ["git", "worktree", "remove", "--force"]
    assert fake.argvs[-1][4] == fake.argvs[0][4]
    assert not any(a[:2] == ["git", "update-ref"] for a in fake.argvs)


def test_failure_raises_git_error_with_tail() -> None:
    fake = Fake((128, "", "l1\nl2\nl3\nl4\nl5\nl6\nl7\n"))
    with pytest.raises(git.GitError) as caught:
        git.head(WT, fake)
    assert caught.value.code == 128
    assert caught.value.stderr_tail == "l3\nl4\nl5\nl6\nl7"


@pytest.mark.parametrize(
    "token",
    ["ghp_abcDEF123456", "gho_abc123", "github_pat_11AAA_bbb222", "lin_api_Zz09Zz09"],
)
def test_git_error_carries_no_secret(token: str) -> None:
    fake = Fake((128, "", f"fatal: https://x:{token}@github.com/a/b denied"))
    with pytest.raises(git.GitError) as caught:
        git.push(WT, "b", fake)
    assert token not in str(caught.value)
    assert token not in caught.value.stderr_tail
    assert token not in caught.value.command


def test_worktree_add_twice_is_one_worktree(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
    ):
        subprocess.run(argv, cwd=clone, check=True)
    first = git.worktree_add(clone, "story", "main")
    second = git.worktree_add(clone, "story", "main")
    assert first == second == clone / ".worktrees" / "story"
    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=clone, capture_output=True, text=True
    ).stdout
    assert listing.count("worktree ") == 2


def init_clone(tmp_path: Path) -> Path:
    clone = tmp_path / "clone"
    clone.mkdir()
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
    ):
        subprocess.run(argv, cwd=clone, check=True)
    return clone


def test_a_first_worktree_leaves_the_clone_status_clean(tmp_path: Path) -> None:
    clone = init_clone(tmp_path)
    git.worktree_add(clone, "story", "main")
    status = subprocess.run(["git", "status", "--porcelain"], cwd=clone, capture_output=True, text=True)
    assert status.stdout == ""


def test_the_exclude_line_is_written_once(tmp_path: Path) -> None:
    clone = init_clone(tmp_path)
    git.worktree_add(clone, "one", "main")
    git.worktree_detached(clone, "two", "main")
    git.exclude_worktrees(clone)
    lines = (clone / ".git" / "info" / "exclude").read_text().splitlines()
    assert lines.count("/.worktrees/") == 1


def test_a_linked_worktree_writes_the_exclude_into_the_common_dir(tmp_path: Path) -> None:
    clone = init_clone(tmp_path)
    linked = git.worktree_add(clone, "story", "main")
    git.exclude_worktrees(linked)
    assert (clone / ".git" / "info" / "exclude").read_text().splitlines().count("/.worktrees/") == 1
    assert not (clone / ".git" / "worktrees" / "story" / "info" / "exclude").exists()


def test_worktree_add_reuses_an_existing_branch(tmp_path: Path) -> None:
    fake = Fake((0, ".git\n", ""), (0, "", ""), (0, "", ""))
    git.worktree_add(tmp_path, "b", "main", fake)
    assert fake.argvs[2] == ["git", "worktree", "add", f"{tmp_path}/.worktrees/b", "b"]


def test_worktree_add_creates_a_new_branch(tmp_path: Path) -> None:
    fake = Fake((0, ".git\n", ""), (1, "", ""), (0, "", ""))
    git.worktree_add(tmp_path, "b", "main", fake)
    assert fake.argvs[2] == ["git", "worktree", "add", "-b", "b", f"{tmp_path}/.worktrees/b", "main"]


def test_merge_base_reads_the_common_ancestor() -> None:
    fake = Fake((0, "abc123\n", ""))
    assert git.merge_base(WT, "HEAD", "origin/HEAD", fake) == "abc123"
    assert fake.calls == [(["git", "merge-base", "HEAD", "origin/HEAD"], WT, None)]


def test_clone_root_outside_a_repository_names_the_rule() -> None:
    fake = Fake((128, "", "fatal: not a git repository (or any of the parent directories): .git\n"))
    with pytest.raises(Refusal, match="run deckhand from the clone or a story worktree"):
        git.clone_root(Path("/tmp/scratch"), fake)


def test_worktree_detached_adds_a_headless_worktree_once(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"],
    ):
        subprocess.run(argv, cwd=clone, check=True)
    first = git.worktree_detached(clone, "spike-abc", "main")
    second = git.worktree_detached(clone, "spike-abc", "main")
    assert first == second == clone / ".worktrees" / "spike-abc"
    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=clone, capture_output=True, text=True
    ).stdout
    assert listing.count("worktree ") == 2
    assert "detached" in listing


def test_worktree_detached_never_makes_a_branch(tmp_path: Path) -> None:
    fake = Fake((0, ".git\n", ""), (0, "", ""))
    git.worktree_detached(tmp_path, "spike-abc", "origin/HEAD", fake)
    assert fake.argvs[1:] == [["git", "worktree", "add", "--detach", f"{tmp_path}/.worktrees/spike-abc", "origin/HEAD"]]


def test_two_commits_in_one_worktree_take_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone = repo_with_story(tmp_path, monkeypatch)
    worktree = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "story", str(worktree)], cwd=clone, check=True)
    parked, release, entered = threading.Event(), threading.Event(), threading.Event()
    calls: list[tuple[str, list[str]]] = []
    failures: list[BaseException] = []

    def runner(argv, cwd=None, stdin=None):
        name = threading.current_thread().name
        calls.append((name, argv[:2]))
        if name == "A" and argv[:2] == ["git", "add"]:
            parked.set()
            release.wait(5)
        if name == "B" and argv[:2] == ["git", "ls-tree"]:
            entered.set()
        return git.run(argv, cwd, stdin)

    def commit(message: str) -> None:
        try:
            git.commit_all(worktree, message, runner)
        except BaseException as problem:
            failures.append(problem)

    (worktree / "one.txt").write_text("1\n")
    first = threading.Thread(target=commit, args=("feat: one\n",), name="A")
    first.start()
    assert parked.wait(5)
    (worktree / "two.txt").write_text("2\n")
    second = threading.Thread(target=commit, args=("feat: two\n",), name="B")
    second.start()
    assert not entered.wait(0.5)
    assert [argv for name, argv in calls if name == "B"] == [["git", "rev-parse"]]
    release.set()
    first.join(5)
    second.join(5)
    assert failures == []
    assert calls.index(("A", ["git", "commit"])) < calls.index(("B", ["git", "ls-tree"]))
    log = subprocess.run(["git", "log", "--format=%s"], cwd=worktree, check=True, capture_output=True, text=True)
    assert log.stdout.split("\n")[:3] == ["feat: two", "feat: one", "base"]


def test_fetch_prunes_origin_and_raises_on_failure() -> None:
    fake = Fake((0, "", ""), (128, "", "fatal: unable to access origin"))
    git.fetch(Path("/clone"), fake)
    assert fake.calls[0][:2] == (["git", "fetch", "origin", "--prune"], Path("/clone"))
    with pytest.raises(git.GitError) as raised:
        git.fetch(Path("/clone"), fake)
    assert raised.value.stderr_tail == "fatal: unable to access origin"


def test_commits_between_lists_the_range_newest_first() -> None:
    fake = Fake((0, "c3 third\nc2 second\n", ""))
    assert git.commits_between(Path("/w"), "c1", "c3", fake) == ["c3 third", "c2 second"]
    assert fake.calls[0][0] == ["git", "log", "--oneline", "c1..c3"]
    assert fake.calls[0][1] == Path("/w")


def test_refresh_detached_adds_then_moves_the_worktree(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    commit = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"]
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=clone, check=True)
    subprocess.run(commit, cwd=clone, check=True)
    path = git.worktree_path(clone, "planning")
    first = git.refresh_detached(clone, path, "main")
    subprocess.run(commit, cwd=clone, check=True)
    second = git.refresh_detached(clone, path, "main")
    assert first != second == git.head(clone) == git.head(path)


def test_refresh_detached_never_moves_the_clone_through_a_plain_directory(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    commit = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"]
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=clone, check=True)
    subprocess.run(commit, cwd=clone, check=True)
    path = git.worktree_path(clone, "planning")
    path.mkdir(parents=True)
    (path / "left.txt").write_text("x")
    with pytest.raises(Refusal, match="not a worktree"):
        git.refresh_detached(clone, path, "main")
    (path / "left.txt").unlink()
    sha = git.refresh_detached(clone, path, "main")
    branch = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], cwd=clone, capture_output=True, text=True)
    assert branch.stdout.strip() == "main"
    assert git.is_worktree(clone, path)
    assert sha == git.head(clone) == git.head(path)


def test_refresh_detached_never_moves_the_clone_through_a_worktree_without_its_git_file(tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    commit = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"]
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=clone, check=True)
    subprocess.run(commit, cwd=clone, check=True)
    path = git.worktree_detached(clone, "planning", "main")
    (path / "kept.txt").write_text("x")
    (path / ".git").unlink()
    assert not git.is_worktree(clone, path)
    with pytest.raises(Refusal, match="not a worktree"):
        git.refresh_detached(clone, path, "main")
    (path / "kept.txt").unlink()
    sha = git.refresh_detached(clone, path, "main")
    branch = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], cwd=clone, capture_output=True, text=True)
    assert branch.stdout.strip() == "main"
    assert sha == git.head(path)


def test_refresh_detached_leaves_the_clone_status_clean(tmp_path: Path) -> None:
    clone = init_clone(tmp_path)
    git.refresh_detached(clone, git.worktree_path(clone, "planning"), "HEAD")
    status = subprocess.run(["git", "status", "--porcelain"], cwd=clone, capture_output=True, text=True)
    assert status.stdout == ""


def test_detached_removes_its_worktree_when_the_body_raises() -> None:
    fake = Fake()
    with pytest.raises(RuntimeError, match="body"), git.detached(Path("/clone"), "origin/HEAD", fake) as scratch:
        assert scratch.is_dir()
        raise RuntimeError("body")
    assert fake.calls == [
        (["git", "worktree", "add", "--detach", str(scratch), "origin/HEAD"], Path("/clone"), None),
        (["git", "worktree", "remove", "--force", str(scratch)], Path("/clone"), None),
    ]
    assert not scratch.exists()


def test_detached_removes_its_folder_when_the_add_fails() -> None:
    fake = Fake((128, "", "fatal: invalid reference"))
    with pytest.raises(git.GitError), git.detached(Path("/clone"), "origin/HEAD", fake):
        pass
    [add, remove] = fake.argvs
    assert remove == ["git", "worktree", "remove", "--force", add[4]]
    assert not Path(add[4]).exists()
