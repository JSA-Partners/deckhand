from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from deckhand import config, models, running, step, versions
from deckhand.cli import main
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.model import ModelStep
from deckhand.store.fake import FakeStore
from tests.test_feature_approval import P1, mapped, reapprove, setup
from tests.test_models import Checker, shape
from tests.test_step_build import Shell

TEAM = ["--team-key", "ACME"]
POLICY = 'repository_label = "widgets"\nmodel = { check = "check the model", violation = [12] }\n'
SHOW = ["git", "show", "origin/HEAD:.claude/deckhand.toml"]
FETCH = ["git", "fetch", "origin", "--prune"]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    found = tmp_path / "repo"
    (found / ".claude").mkdir(parents=True)
    (found / ".claude" / "deckhand.toml").write_text(POLICY)
    return found


@pytest.fixture
def store() -> FakeStore:
    found = setup()
    mapped(found, "s1", "concurrency")
    mapped(found, "s2")
    found.writes.clear()
    return found


@pytest.fixture
def model_file(tmp_path: Path) -> str:
    path = tmp_path / "model.json"
    path.write_text(json.dumps(shape()))
    return str(path)


def apply(store: FakeStore, shell: Shell, repo: Path | None, checker: Checker, *args: str) -> None:
    ModelStep(store, shell, repo, checker, me=lambda: "viewer-1").apply([*args, *TEAM])


def held(store: FakeStore) -> list:
    return [r for r in store.records("s1") if r.kind == "model"]


def scratch_of(shell: Shell) -> str:
    [added] = shell.ran("git", "worktree", "add")
    return added[4]


def test_apply_runs_the_checker_in_a_scratch_checkout_and_records_the_verdict(
    store: FakeStore, repo: Path, model_file: str, capsys: pytest.CaptureFixture[str]
):
    shell, checker = Shell(), Checker()
    apply(store, shell, repo, checker, "ACME-1", "--file", model_file)
    scratch = scratch_of(shell)
    assert shell.argvs == [
        FETCH,
        SHOW,
        ["git", "worktree", "add", "--detach", scratch, "origin/HEAD"],
        ["git", "worktree", "remove", "--force", scratch],
    ]
    assert len(checker.ran) == 5
    assert {c.env["DECKHAND_REPOSITORY"] for c in checker.ran} == {scratch}
    assert not Path(scratch).exists()
    [record] = held(store)
    assert (record.author, record.data["checked"], record.data["model"]) == ("agent:model", True, shape())
    assert (
        capsys.readouterr().out == "done: the model of ACME-1 holds and each of 2 invariants fails on its broken copy\n"
    )


def test_an_unchanged_pass_is_not_written_again(store: FakeStore, repo: Path, model_file: str):
    apply(store, Shell(), repo, Checker(), "ACME-1", "--file", model_file)
    store.writes.clear()
    apply(store, Shell(), repo, Checker(), "ACME-1", "--file", model_file)
    assert store.writes == []
    assert len(held(store)) == 1


def test_a_failed_model_is_recorded_then_refused(store: FakeStore, repo: Path, model_file: str):
    with pytest.raises(Refusal) as caught:
        apply(store, Shell(), repo, Checker({("A.cfg", True): 150}), "ACME-1", "--file", model_file)
    assert caught.value.rule == "ACME-1: invariant A does not fail on its broken copy\nexit 150"
    [record] = held(store)
    assert record.data["checked"] is False
    assert models.gap(store.records("s1"), {"id": "s1", "identifier": "ACME-1"}) == (
        "ACME-1: its model failed: invariant A does not fail on its broken copy"
    )


def test_a_pass_after_a_failure_is_written(store: FakeStore, repo: Path, model_file: str):
    with pytest.raises(Refusal):
        apply(store, Shell(), repo, Checker({("A.cfg", False): 12}), "ACME-1", "--file", model_file)
    store.writes.clear()
    apply(store, Shell(), repo, Checker(), "ACME-1", "--file", model_file)
    assert len(store.writes) == 1
    assert models.held(store.records("s1"), "s1").data["checked"] is True


def test_a_story_below_tier_three_takes_no_model(store: FakeStore, repo: Path, model_file: str):
    shell, checker = Shell(), Checker()
    with pytest.raises(Refusal) as caught:
        apply(store, shell, repo, checker, "ACME-2", "--file", model_file)
    assert caught.value.rule == "ACME-2 is tier 0; only tier 3 takes a model"
    assert (store.writes, shell.argvs, checker.ran) == ([], [], [])


def test_a_story_without_a_tier_takes_no_model(repo: Path, model_file: str):
    store = setup()
    with pytest.raises(Refusal, match="^ACME-1 has no tier in the story map; only tier 3 takes a model$"):
        apply(store, Shell(), repo, Checker(), "ACME-1", "--file", model_file)


def test_a_story_added_after_approval_takes_its_model_while_the_feature_builds(
    store: FakeStore, repo: Path, model_file: str
):
    store.put_record(
        "s1", Record(versions.ADDED, "a", "1", versions.MAP_AUTHOR, {"missed_by": "rule", versions.LATE: True})
    )
    reapprove(store)
    apply(store, Shell(), repo, Checker(), "ACME-1", "--file", model_file)
    assert any(r.kind == models.KIND for r in store.records("s1"))


def test_a_feature_that_is_not_planning_takes_no_model(store: FakeStore, repo: Path, model_file: str):
    reapprove(store)
    store.writes.clear()
    shell = Shell()
    with pytest.raises(Refusal, match="is building, not planning$"):
        apply(store, shell, repo, Checker(), "ACME-1", "--file", model_file)
    assert (store.writes, shell.argvs) == ([], [])


def test_only_the_owner_saves_a_model(store: FakeStore, repo: Path, model_file: str):
    store.set_project_lead(P1, "viewer-2")
    store.writes.clear()
    shell = Shell()
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        apply(store, shell, repo, Checker(), "ACME-1", "--file", model_file)
    assert (store.writes, shell.argvs) == ([], [])


def test_a_story_without_a_clone_refuses(store: FakeStore, model_file: str):
    shell = Shell()
    with pytest.raises(Refusal) as caught:
        apply(store, shell, None, Checker(), "ACME-1", "--file", model_file)
    assert caught.value.rule == f"no clone for widgets in {config.config_dir() / config.FILE}"
    assert (store.writes, shell.argvs) == ([], [])


@pytest.mark.parametrize("bad", ["../../.ssh/x", "/etc/passwd", ".git/config"])
def test_a_model_path_that_escapes_writes_nothing(store: FakeStore, repo: Path, tmp_path: Path, bad: str):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(shape(files=shape()["files"] | {bad: "x"})))
    shell, checker = Shell(), Checker()
    with pytest.raises(Refusal, match="must be relative, inside the repository and outside .git"):
        apply(store, shell, repo, checker, "ACME-1", "--file", str(path))
    assert (store.writes, shell.argvs, checker.ran) == ([], [], [])


def test_apply_without_a_file_refuses(store: FakeStore, repo: Path):
    with pytest.raises(Refusal, match="^--file is required; model takes REF"):
        apply(store, Shell(), repo, Checker(), "ACME-1")


def test_a_clone_without_model_check_refuses_with_the_key(store: FakeStore, repo: Path, model_file: str):
    (repo / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\n')
    shell, checker = Shell(), Checker()
    with pytest.raises(Refusal) as caught:
        apply(store, shell, repo, checker, "ACME-1", "--file", model_file)
    assert caught.value.rule == "model.check is not set in .claude/deckhand.toml of clone widgets"
    assert (store.writes, checker.ran) == ([], [])
    assert shell.argvs == [FETCH, SHOW]


def test_a_clone_whose_fetch_fails_refuses_naming_the_key(store: FakeStore, repo: Path, model_file: str):
    shell = Shell(fetch_fails=True)
    with pytest.raises(Refusal) as caught:
        apply(store, shell, repo, Checker(), "ACME-1", "--file", model_file)
    assert caught.value.rule == (
        "cannot fetch origin in clone widgets for its model.check: fatal: unable to access origin"
    )
    assert (store.writes, shell.argvs) == ([], [FETCH])


def test_a_policy_missing_from_origin_is_described(store: FakeStore, repo: Path, model_file: str):
    (repo / ".claude" / "deckhand.toml").unlink()
    shell = Shell()
    with pytest.raises(Refusal) as caught:
        apply(store, shell, repo, Checker(), "ACME-1", "--file", model_file)
    assert caught.value.rule == (
        ".claude/deckhand.toml is not on origin's default branch of clone widgets; merge the setup pull request"
    )
    assert store.writes == [] and shell.ran("git", "worktree") == []


class Merging(Shell):
    def __init__(self, repo: Path) -> None:
        super().__init__()
        self.repo = repo

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[:2] == ["git", "fetch"]:
            (self.repo / ".claude" / "deckhand.toml").write_text(POLICY)
        return super().__call__(argv, cwd, stdin, timeout)


def test_a_policy_merged_after_the_last_fetch_counts(store: FakeStore, repo: Path, model_file: str):
    (repo / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\n')
    shell = Merging(repo)
    apply(store, shell, repo, Checker(), "ACME-1", "--file", model_file)
    assert shell.argvs.index(FETCH) < shell.argvs.index(SHOW)
    assert held(store)[0].data["checked"] is True


def test_the_same_model_passes_after_its_checker_is_installed(store: FakeStore, repo: Path, model_file: str):
    with pytest.raises(Refusal) as caught:
        apply(store, Shell(), repo, Checker({("Lock.cfg", False): 127}), "ACME-1", "--file", model_file)
    assert caught.value.rule == (
        "the command for model.check in .claude/deckhand.toml of clone widgets was not found (exit 127);"
        " install its tool or fix the key"
    )
    assert held(store)[-1].data["checked"] is False
    apply(store, Shell(), repo, Checker(), "ACME-1", "--file", model_file)
    assert models.held(store.records("s1"), "s1").data["checked"] is True
    assert models.checked(store.records("s1"), "s1") is not None


def test_a_hand_cannot_save_a_model(
    store: FakeStore, repo: Path, model_file: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    shell = Shell()
    monkeypatch.setitem(step.REGISTRY, "model", ModelStep(store, shell, repo, Checker(), me=lambda: "viewer-1"))
    monkeypatch.setenv("DECKHAND_ROLE", "hand")
    monkeypatch.setenv("DECKHAND_STORY", "ACME-1")
    capsys.readouterr()
    assert main(["model", "apply", "ACME-1", "--file", model_file, *TEAM]) == 1
    assert capsys.readouterr().err == "deckhand: a hand cannot run model apply; leave it for the person's captain\n"
    assert (store.writes, shell.argvs) == ([], [])


def test_context_prints_the_shape_and_the_policy_state(
    store: FakeStore, repo: Path, capsys: pytest.CaptureFixture[str]
):
    step_ = ModelStep(store, Shell(), repo, Checker(), me=lambda: "viewer-1")
    step_.context(["ACME-1", *TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert {k: facts[k] for k in ("story", "tier", "checked", "failed", "clone", "policy")} == {
        "story": "ACME-1",
        "tier": 3,
        "checked": False,
        "failed": None,
        "clone": "widgets",
        "policy": "set",
    }
    assert facts["shape"] == models.SHAPE and facts["variables"] == models.VARIABLES
    assert facts["input_folder"]
    step_.context(["ACME-1", *TEAM])
    out = capsys.readouterr().out
    assert "policy: set" in out and "DECKHAND_MODEL_CONFIG" in out and "invariants:" in out
    assert store.writes == []


def test_context_names_the_missing_key_and_never_fails(
    store: FakeStore, repo: Path, capsys: pytest.CaptureFixture[str]
):
    (repo / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\n')
    ModelStep(store, Shell(), repo, Checker()).context(["ACME-1", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["policy"] == (
        "model.check is not set in .claude/deckhand.toml of clone widgets"
    )
    ModelStep(store, Shell(), None, Checker()).context(["ACME-1", *TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert facts["clone"] is None
    assert facts["policy"] == f"no clone for widgets in {config.config_dir() / config.FILE}"


def test_context_after_a_failure_names_it(
    store: FakeStore, repo: Path, model_file: str, capsys: pytest.CaptureFixture[str]
):
    with pytest.raises(Refusal):
        apply(store, Shell(), repo, Checker({("A.cfg", True): 150}), "ACME-1", "--file", model_file)
    capsys.readouterr()
    ModelStep(store, Shell(), repo, Checker()).context(["ACME-1", *TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert (facts["checked"], facts["failed"]) == (False, "invariant A does not fail on its broken copy")


class Ended(Checker):
    def __call__(self, command):
        self.ran.append(command)
        os.kill(os.getpid(), signal.SIGTERM)
        return super().__call__(command)


def test_a_model_run_ended_mid_check_writes_no_record(store: FakeStore, repo: Path, model_file: str):
    with pytest.raises(Refusal, match="the model run for ACME-1 was ended"):
        apply(store, Shell(), repo, Ended(), "ACME-1", "--file", model_file)
    assert held(store) == []


def test_a_model_run_does_not_end_a_checks_run_of_the_same_story(store: FakeStore, repo: Path, model_file: str):
    with running.sole("checks", "s1", "ACME-1", chain={}):
        apply(store, Shell(), repo, Checker(), "ACME-1", "--file", model_file)
    assert len(held(store)) == 1
