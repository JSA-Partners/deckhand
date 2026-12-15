from __future__ import annotations

import json
import os
import re
import signal
from pathlib import Path

import pytest

from deckhand import claims, git
from deckhand.commands import Command, Outcome
from deckhand.step import Refusal
from deckhand.steps.checks import Checks
from deckhand.steps.review import Review
from deckhand.store.fake import FakeStore
from tests.origin import publish
from tests.test_feature_approval import P1, reapprove
from tests.test_step_build import BRANCH, Shell, labeled, repo, state
from tests.test_step_review import TEAM, BranchGit, planned, raw, record_round

__all__ = ["repo", "state"]


class Commands:
    def __init__(self, failing: str | None = None, output: str = "", code: int = 1) -> None:
        self.failing, self.output, self.code = failing, output, code
        self.ran: list[Command] = []

    def __call__(self, command: Command) -> Outcome:
        self.ran.append(command)
        failed = command.run == self.failing
        return Outcome(command, self.code if failed else 0, self.output if failed else "")


def configured(repo: Path, *commands: str) -> None:
    listed = ", ".join(json.dumps(c) for c in commands)
    (repo / ".claude" / "deckhand.toml").write_text(f'repository_label = "widgets"\nchecks = [{listed}]\n')


def run(store: FakeStore, repo: Path, commands: Commands, head: str = "c2") -> None:
    Checks(store, Shell(head=head), repo, commands).apply(["s1", *TEAM])


def held(store: FakeStore):
    [record] = [r for r in store.records("s1") if r.kind == "checks"]
    return record


def test_checks_record_pins_head(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    configured(repo, "make lint", "make types")
    commands = Commands()
    run(store, repo, commands)
    worktree = repo / ".worktrees" / BRANCH
    assert commands.ran == [
        Command("checks", "make lint", worktree, scrubbed=False),
        Command("checks", "make types", worktree, scrubbed=False),
    ]
    record = held(store)
    assert record.version == "c2"
    assert record.data == {
        "head": "c2",
        "passed": True,
        "command": None,
        "tail": None,
        "commands": ["make lint", "make types"],
        "keys": ["checks", "checks"],
        "sides": [],
        "models": {},
        "untested": [],
    }


def test_checks_record_the_commands_that_ran(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    configured(repo, "make lint")
    run(store, repo, Commands())
    assert held(store).data["commands"] == ["make lint"]


def test_failing_check_is_recorded_then_refused_and_stops(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    configured(repo, "make lint", "make types")
    commands = Commands(failing="make lint", output="E501 line too long")
    with pytest.raises(
        Refusal, match=r"make lint failed at \S+; the failure is recorded\. Fix it and run checks again"
    ):
        run(store, repo, commands)
    assert [c.run for c in commands.ran] == ["make lint"]
    data = held(store).data
    assert (data["passed"], data["command"], data["tail"]) == (False, "make lint", "E501 line too long")
    assert data["keys"] == ["checks"]


class Fixing(Commands):
    def __init__(self, shell: Shell, fixer: str) -> None:
        super().__init__()
        self.shell, self.fixer = shell, fixer

    def __call__(self, command: Command) -> Outcome:
        self.shell.dirty = self.shell.dirty or command.run == self.fixer
        return super().__call__(command)


def test_a_check_that_rewrites_the_worktree_is_a_failure_that_names_it(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    configured(repo, "ruff check --fix .", "make test")
    shell = Shell(head="c2")
    commands = Fixing(shell, "ruff check --fix .")
    changed = (
        "ruff check --fix . changed the worktree: a.py;"
        " commit what it changed, or ignore what it wrote, and run checks again"
    )
    with pytest.raises(Refusal, match=re.escape(changed)):
        Checks(store, shell, repo, commands).apply(["s1", *TEAM])
    assert [c.run for c in commands.ran] == ["ruff check --fix ."]
    data = held(store).data
    assert (data["passed"], data["command"], data["tail"]) == (False, "ruff check --fix .", changed)


def test_empty_checks_record_a_pass_and_context_says_so(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = labeled(tmp_path, repo)
    commands = Commands()
    capsys.readouterr()
    Checks(store, Shell(), repo, commands).context(["s1", *TEAM])
    assert "no checks are configured" in capsys.readouterr().out
    run(store, repo, commands)
    assert commands.ran == [] and held(store).data["passed"] is True


def test_failing_lint_blocks_branch_review(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = labeled(tmp_path, repo)
    configured(repo, "make lint")
    with pytest.raises(Refusal, match="make lint failed"):
        run(store, repo, Commands(failing="make lint", output="E501"), "c1")
    step = Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo)
    capsys.readouterr()
    step.context(["s1", "--stage", "branch", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["stop"] == "checks"
    before = list(store.writes)
    with pytest.raises(Refusal, match="no passing checks"):
        record_round(step, tmp_path, raw(), stage="branch", target="x")
    assert store.writes == before


def test_new_head_needs_new_checks(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = labeled(tmp_path, repo)
    configured(repo, "make lint")
    run(store, repo, Commands(), "c1")
    first = BranchGit("c1", {"base1...HEAD": "+one\n"})
    record_round(Review(store, first, repo), tmp_path, raw(severity="P1"), stage="branch")
    moved = Review(store, BranchGit("c2", {"base1...HEAD": "+one\n+two\n", "c1..HEAD": "+two\n"}), repo)
    capsys.readouterr()
    moved.context(["s1", "--stage", "branch", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["stop"] == "checks"
    run(store, repo, Commands(), "c2")
    capsys.readouterr()
    moved.context(["s1", "--stage", "branch", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["round"] == 2


def test_checks_without_a_worktree_refuses(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    store.set_labels("s1", ["widgets"])
    commands = Commands()
    with pytest.raises(Refusal, match="no worktree"):
        run(store, repo, commands)
    assert commands.ran == [] and not [r for r in store.records("s1") if r.kind == "checks"]


def test_checks_in_another_repository_refuses(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    store.set_labels("s1", ["gadgets"])
    reapprove(store)
    commands = Commands()
    with pytest.raises(Refusal, match="another repository"):
        run(store, repo, commands)
    assert commands.ran == []


def test_dirty_worktree_refuses_and_records_nothing(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    configured(repo, "make lint")
    commands = Commands()
    before = list(store.writes)
    with pytest.raises(Refusal, match="uncommitted"):
        Checks(store, Shell(dirty=True), repo, commands).apply(["s1", *TEAM])
    assert commands.ran == [] and store.writes == before


def test_a_failing_check_at_the_signed_head_voids_the_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import signoff
    from tests.test_step_signoff import ready, sign, voids

    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    assert signoff.current(store.records("s1"), "s1", "c2")
    configured(repo, "make test")
    with pytest.raises(Refusal, match="make test failed"):
        run(store, repo, Commands(failing="make test"))
    [void] = voids(store)
    assert void.data["reason"] == "checks failed: make test"
    run(store, repo, Commands())
    assert not signoff.current(store.records("s1"), "s1", "c2")


def test_a_check_the_shell_cannot_find_names_its_key_and_voids_the_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import signoff
    from tests.test_step_signoff import ready, sign, voids

    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    configured(repo, "make lint", "no-such-tool")
    rule = (
        "the command for checks in .claude/deckhand.toml of clone widgets was not found (exit 127); "
        "install its tool or fix the key: no-such-tool\nsh: no-such-tool: command not found"
    )
    with pytest.raises(Refusal) as refused:
        run(store, repo, Commands(failing="no-such-tool", output="sh: no-such-tool: command not found", code=127))
    assert str(refused.value) == rule
    data = held(store).data
    assert (data["passed"], data["command"], data["keys"]) == (False, "no-such-tool", ["checks", "checks"])
    [void] = voids(store)
    assert void.data["reason"] == "checks failed: no-such-tool"
    assert not signoff.current(store.records("s1"), "s1", "c2")


def test_a_check_added_only_in_the_worktree_never_runs(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    publish(repo, {".claude/deckhand.toml": 'repository_label = "widgets"\nchecks = ["true"]\n'})
    worktree = repo / ".worktrees" / BRANCH
    (worktree / ".claude").mkdir(parents=True)
    for path in (repo, worktree):
        configured(path, "true", "touch MARKER")
    fake = Shell()

    def runner(argv, cwd=None, stdin=None):
        return git.run(argv, cwd, stdin) if argv[:2] == ["git", "show"] else fake(argv, cwd, stdin)

    Checks(store, runner, repo).apply(["s1", *TEAM])
    assert held(store).data["commands"] == ["true"]
    assert not (worktree / "MARKER").exists() and not (repo / "MARKER").exists()


def test_checks_carry_the_tenure_of_the_claim(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    me = store.viewer()["id"]
    claims.claim(store, store.issue("s1"), me, me, BRANCH, "story", 5)
    configured(repo, "make lint")
    run(store, repo, Commands())
    assert held(store).data[claims.TENURE] == 5


MODELED = (
    'repository_label = "widgets"\nchecks = ["make lint"]\n[tier_tools]\n"3" = ["tlc"]\n'
    '[model]\ncheck = "check the model"\nviolation = [12]\n'
)


def modeled(tmp_path: Path, repo: Path) -> FakeStore:
    from deckhand.steps.build import Build
    from tests.test_feature_approval import CHART, approve_everything, mapped, setup
    from tests.test_step_review import submit

    store = setup()
    mapped(store, "s1", "concurrency", CHART)
    approve_everything(store)
    submit(store, tmp_path, repo)
    store.set_labels("s1", ["widgets"])
    store.assign("s1", "viewer-1")
    Build(store, Shell(), repo).apply(["s1", "worktree", *TEAM])
    (repo / ".worktrees" / BRANCH).mkdir(parents=True)
    (repo / ".claude" / "deckhand.toml").write_text(MODELED)
    return store


def model_files(worktree: Path) -> None:
    from tests.test_models import shape

    for path, text in shape()["files"].items():
        (worktree / path).parent.mkdir(parents=True, exist_ok=True)
        (worktree / path).write_text(text, encoding="utf-8")


def test_checks_refuse_drift_before_running_anything(tmp_path: Path, repo: Path):
    store = modeled(tmp_path, repo)
    commands, before = Commands(), list(store.writes)
    with pytest.raises(Refusal, match=r"^spec/A\.cfg in the worktree differs from the approved model of ACME-1;"):
        run(store, repo, commands)
    assert commands.ran == [] and store.writes == before
    assert [r for r in store.records("s1") if r.kind == "checks"] == []


def test_the_record_names_each_key_it_ran(tmp_path: Path, repo: Path):
    store = modeled(tmp_path, repo)
    model_files(repo / ".worktrees" / BRANCH)
    commands = Commands()
    run(store, repo, commands)
    data = held(store).data
    assert data["keys"] == ["checks", "tier_tools.3", "model.check"]
    assert data["commands"] == ["make lint", "tlc", "check the model"]
    assert data["passed"] is True
    [checked] = [c for c in commands.ran if c.key == "model.check"]
    assert not checked.cwd.is_relative_to(repo)


def test_a_missing_tier_tool_is_recorded_and_names_the_key(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    (repo / ".claude" / "deckhand.toml").write_text(
        'repository_label = "widgets"\nchecks = ["make lint"]\n[tier_tools]\n"0" = ["lake"]\n'
    )
    with pytest.raises(Refusal) as refused:
        run(store, repo, Commands(failing="lake", output="sh: lake: command not found", code=127))
    assert str(refused.value) == (
        "the command for tier_tools.0 in .claude/deckhand.toml of clone widgets was not found (exit 127); "
        "install its tool or fix the key: lake\nsh: lake: command not found"
    )
    data = held(store).data
    assert (data["passed"], data["command"], data["keys"]) == (False, "lake", ["checks", "tier_tools.0"])


def test_model_runs_leave_a_real_worktree_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deckhand import commands as runs
    from deckhand.steps.build import Build
    from tests.test_feature_approval import CHART, approve_everything, mapped, setup

    for key in ("NAME", "EMAIL"):
        monkeypatch.setenv(f"GIT_AUTHOR_{key}", "t" if key == "NAME" else "t@t")
        monkeypatch.setenv(f"GIT_COMMITTER_{key}", "t" if key == "NAME" else "t@t")
    clone = tmp_path / "clone"
    toml = 'repository_label = "widgets"\n[model]\ncheck = "touch made-here"\nviolation = [12]\n'
    publish(clone, {".claude/deckhand.toml": toml})
    store = setup()
    mapped(store, "s1", "concurrency", CHART)
    approve_everything(store)
    store.set_labels("s1", ["widgets"])
    store.assign("s1", "viewer-1")
    Build(store, git.run, clone).apply(["s1", "worktree", *TEAM])
    Build(store, git.run, clone).apply(["s1", "models", *TEAM])
    worktree = clone / ".worktrees" / BRANCH
    git.call(["git", "add", "spec"], worktree, git.run)
    git.call(["git", "commit", "--quiet", "-m", "feat: commit the model"], worktree, git.run)
    Checks(store, git.run, clone, runs.run).apply(["s1", *TEAM])
    assert held(store).data["keys"] == ["model.check"] and held(store).data["passed"] is True
    assert git.call(["git", "status", "--porcelain", "--ignored"], worktree, git.run) == ""


def test_checks_context_lists_every_command_apply_runs(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = modeled(tmp_path, repo)
    capsys.readouterr()
    Checks(store, Shell(), repo, Commands()).context(["s1", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["runs"] == [
        {"key": "checks", "command": "make lint"},
        {"key": "tier_tools.3", "command": "tlc"},
        {"key": "model.check", "command": "check the model on the model of ACME-1"},
    ]
    Checks(store, Shell(), repo, Commands()).context(["s1", *TEAM])
    out = capsys.readouterr().out
    assert "- tier_tools.3: tlc\n- model.check: check the model on the model of ACME-1\n" in out
    (repo / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\n[tier_tools]\n"3" = ["tlc"]\n')
    Checks(store, Shell(), repo, Commands()).context(["s1", *TEAM])
    out = capsys.readouterr().out
    assert "no checks are configured" not in out and "- tier_tools.3: tlc\n" in out


CROSSING = (
    'repository_label = "widgets"\nchecks = ["make lint"]\n'
    '[contract]\ngenerate = "make contract"\ntest = "make contract-test"\n'
)
GADGETS = 'repository_label = "gadgets"\n[contract]\ngenerate = "make api"\ntest = "make api-test"\n'


def crossing(store: FakeStore, tmp_path: Path, repo: Path) -> Path:
    from deckhand import config

    for label in ("widgets", "gadgets"):
        if label not in store.repository_labels("ACME"):
            store.add_repository_label("ACME", label)
    store.create_issue("s3", "ACME", "Stock", "Outcome: stock is counted.", P1, ["gadgets"])
    store.relate("s3", "s1")
    reapprove(store)
    (repo / ".claude" / "deckhand.toml").write_text(CROSSING)
    gadgets = tmp_path / "gadgets"
    publish(gadgets, {".claude/deckhand.toml": GADGETS})
    config.config_dir().mkdir(parents=True, exist_ok=True)
    (config.config_dir() / config.FILE).write_text(f'[clones]\ngadgets = "{gadgets}"\n')
    return gadgets


def routed(shell: Shell, repo: Path):
    def runner(argv, cwd=None, stdin=None):
        inside = cwd is not None and Path(cwd).is_relative_to(repo)
        return shell(argv, cwd, stdin) if inside else git.run(argv, cwd, stdin)

    return runner


def worktrees(clone: Path) -> int:
    return git.call(["git", "worktree", "list", "--porcelain"], clone, git.run).count("worktree ")


def test_a_crossing_story_runs_both_sides_and_names_the_other_commit(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    gadgets = crossing(store, tmp_path, repo)
    commands = Commands()
    Checks(store, routed(Shell(), repo), repo, commands).apply(["s1", *TEAM])
    worktree = repo / ".worktrees" / BRANCH
    commit = git.call(["git", "rev-parse", "origin/HEAD"], gadgets, git.run).strip()
    data = held(store).data
    assert data["passed"] is True
    assert data["keys"] == ["checks", "contract.generate", "contract.test", "contract.test"]
    assert data["commands"] == ["make lint", "make contract", "make contract-test", "make api-test"]
    assert data["sides"] == [{"label": "gadgets", "commit": commit, "passed": True}]
    assert data["untested"] == []
    other = commands.ran[-1]
    assert other.env == {"DECKHAND_CONTRACT_PEER": str(worktree), "DECKHAND_CONTRACT_PEER_LABEL": "widgets"}
    assert not other.cwd.is_relative_to(repo) and not other.cwd.exists()
    assert commands.ran[1].env["DECKHAND_CONTRACT_PEER"] == ""
    assert worktrees(gadgets) == 1


def test_a_story_that_crosses_nothing_records_no_sides(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    run(store, repo, Commands())
    assert held(store).data["sides"] == []


class Generating(Commands):
    def __init__(self, shell: Shell) -> None:
        super().__init__()
        self.shell = shell

    def __call__(self, command: Command) -> Outcome:
        self.shell.dirty = self.shell.dirty or command.key == "contract.generate"
        return super().__call__(command)


def test_generate_that_changes_the_worktree_fails(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    crossing(store, tmp_path, repo)
    shell = Shell()
    commands = Generating(shell)
    with pytest.raises(Refusal) as refused:
        Checks(store, routed(shell, repo), repo, commands).apply(["s1", *TEAM])
    changed = "contract.generate changed the worktree; commit what it generates"
    assert str(refused.value).endswith(f"\n{changed}")
    assert [c.run for c in commands.ran] == ["make lint", "make contract"]
    data = held(store).data
    assert (data["passed"], data["command"], data["tail"]) == (False, "make contract", changed)
    assert (data["keys"], data["sides"]) == (["checks", "contract.generate"], [])


def test_a_failed_other_side_fails_the_checks_and_blocks_the_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import signoff
    from tests.test_step_signoff import gap_text, ready, sign, voids

    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gadgets = crossing(store, tmp_path, repo)
    commit = git.call(["git", "rev-parse", "origin/HEAD"], gadgets, git.run).strip()
    with pytest.raises(Refusal) as refused:
        Checks(store, routed(Shell(), repo), repo, Commands(failing="make api-test", output="schema differs")).apply(
            ["s1", *TEAM]
        )
    assert str(refused.value) == (
        f"make api-test of clone gadgets at {commit} failed against this worktree at c2; the failure is recorded."
        " Fix it and run checks again:\nschema differs"
    )
    data = held(store).data
    assert (data["passed"], data["command"], data["tail"]) == (False, "make api-test", "schema differs")
    assert data["sides"] == [{"label": "gadgets", "commit": commit, "passed": False}]
    [void] = voids(store)
    assert void.data["reason"] == "checks failed: make api-test"
    assert not signoff.current(store.records("s1"), "s1", "c2")
    assert "checks are not passing at c2" in gap_text(store)
    assert worktrees(gadgets) == 1


def test_a_missing_command_on_the_other_side_names_that_clone(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    gadgets = crossing(store, tmp_path, repo)
    commit = git.call(["git", "rev-parse", "origin/HEAD"], gadgets, git.run).strip()
    commands = Commands(failing="make api-test", output="sh: make: command not found", code=127)
    with pytest.raises(Refusal) as refused:
        Checks(store, routed(Shell(), repo), repo, commands).apply(["s1", *TEAM])
    assert str(refused.value) == (
        "the command for contract.test in .claude/deckhand.toml of clone gadgets was not found (exit 127); "
        f"install its tool or fix the key: make api-test at {commit}\nsh: make: command not found"
    )


def test_an_other_side_without_a_clone_refuses_before_any_write(tmp_path: Path, repo: Path):
    from deckhand import config

    store = labeled(tmp_path, repo)
    gadgets = crossing(store, tmp_path, repo)
    (config.config_dir() / config.FILE).write_text("")
    commands, before = Commands(), list(store.writes)
    with pytest.raises(Refusal) as refused:
        Checks(store, routed(Shell(), repo), repo, commands).apply(["s1", *TEAM])
    assert str(refused.value).startswith("no clone for gadgets in config.toml;")
    assert commands.ran == [] and store.writes == before
    assert worktrees(gadgets) == 1


def test_an_other_side_without_a_contract_table_is_not_checked(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    gadgets = crossing(store, tmp_path, repo)
    publish(gadgets, {".claude/deckhand.toml": 'repository_label = "gadgets"\n'})
    commands = Commands()
    Checks(store, routed(Shell(), repo), repo, commands).apply(["s1", *TEAM])
    data = held(store).data
    assert data["passed"] is True
    assert data["commands"] == ["make lint", "make contract", "make contract-test"]
    assert data["sides"] == []
    assert data["untested"] == ["no contract test between gadgets and widgets; gadgets declares no [contract] table"]
    assert worktrees(gadgets) == 1


def test_this_side_without_a_contract_table_runs_its_checks_alone(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    gadgets = crossing(store, tmp_path, repo)
    configured(repo, "make lint")
    commands = Commands()
    Checks(store, routed(Shell(), repo), repo, commands).apply(["s1", *TEAM])
    data = held(store).data
    assert (data["passed"], data["commands"], data["sides"]) == (True, ["make lint"], [])
    assert data["untested"] == ["no contract test between gadgets and widgets; widgets declares no [contract] table"]
    assert worktrees(gadgets) == 1


class Behind(Shell):
    def __init__(self, repo: Path) -> None:
        super().__init__()
        self.repo = repo

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[:2] == ["git", "fetch"] and cwd is not None and Path(cwd) == self.repo:
            (self.repo / ".claude" / "deckhand.toml").write_text(CROSSING)
        return super().__call__(argv, cwd, stdin, timeout)


def test_a_clone_behind_origin_runs_the_contract_its_origin_declares(tmp_path: Path, repo: Path):
    store = labeled(tmp_path, repo)
    crossing(store, tmp_path, repo)
    configured(repo, "make lint")
    commands = Commands()
    Checks(store, routed(Behind(repo), repo), repo, commands).apply(["s1", *TEAM])
    assert held(store).data["keys"] == ["checks", "contract.generate", "contract.test", "contract.test"]


def test_checks_context_leaves_out_an_other_side_without_a_contract_table(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = labeled(tmp_path, repo)
    gadgets = crossing(store, tmp_path, repo)
    publish(gadgets, {".claude/deckhand.toml": 'repository_label = "gadgets"\n'})
    capsys.readouterr()
    Checks(store, routed(Shell(), repo), repo, Commands()).context(["s1", *TEAM, "--json"])
    assert [run["key"] for run in json.loads(capsys.readouterr().out)["runs"]] == [
        "checks",
        "contract.generate",
        "contract.test",
    ]


def test_checks_context_lists_each_other_side(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = labeled(tmp_path, repo)
    crossing(store, tmp_path, repo)
    capsys.readouterr()
    Checks(store, Shell(), repo, Commands()).context(["s1", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["runs"] == [
        {"key": "checks", "command": "make lint"},
        {"key": "contract.generate", "command": "make contract"},
        {"key": "contract.test", "command": "make contract-test"},
        {"key": "contract.test", "command": "contract.test of gadgets at origin/HEAD against this worktree"},
    ]


def test_checks_context_without_a_contract_table_shows_no_gap_and_no_other_side(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = labeled(tmp_path, repo)
    crossing(store, tmp_path, repo)
    configured(repo, "make lint")
    capsys.readouterr()
    Checks(store, Shell(), repo, Commands()).context(["s1", *TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert facts["runs"] == [{"key": "checks", "command": "make lint"}]
    assert facts["gaps"] == []


MOVED = "checks at {head} ran another version of the model of ACME-1; write the approved model files, commit them"


def test_a_model_revised_after_a_pass_is_a_sign_off_gap_until_checks_run_on_it(tmp_path: Path, repo: Path):
    from deckhand import features, models, proof, signoff
    from tests.test_models import TOOLS, model, shape

    store = modeled(tmp_path, repo)
    worktree = repo / ".worktrees" / BRANCH
    model_files(worktree)
    run(store, repo, Commands())
    assert held(store).data["models"] == {"ACME-1": models.version(model())}

    def gaps(head: str) -> list[str]:
        feature = features.open_feature(store, "ACME")
        assert feature is not None
        approved = proof.approved(store, feature, features.story(store, feature, "ACME-1"))
        return [gap.hand for gap in signoff.gaps(store.records("s1"), "s1", head, "ACME-1", approved)]

    assert not [gap for gap in gaps("c2") if "another version" in gap]
    revised = model(files=shape()["files"] | {"spec/A.cfg": "A revised"})
    store.put_record("s1", models.record("s1", revised, models.Verdict(True, None, None, None, False), TOOLS))
    assert MOVED.format(head="c2") + " and run checks again" in gaps("c2")
    (worktree / "spec" / "A.cfg").write_text("A revised", encoding="utf-8")
    run(store, repo, Commands(), head="c3")
    assert not [gap for gap in gaps("c3") if "another version" in gap]


class Ended(Commands):
    def __call__(self, command: Command) -> Outcome:
        self.ran.append(command)
        os.kill(os.getpid(), signal.SIGTERM)
        return Outcome(command, 1, "killed")


def test_a_run_ended_mid_check_writes_no_record_and_voids_nothing(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from tests.test_step_signoff import ready, sign, voids

    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    configured(repo, "make test")
    before = [r for r in store.records("s1") if r.kind == "checks"]
    with pytest.raises(Refusal, match="was ended"):
        run(store, repo, Ended())
    assert [r for r in store.records("s1") if r.kind == "checks"] == before and voids(store) == []
