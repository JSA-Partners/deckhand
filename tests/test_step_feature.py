from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from deckhand import clock, cuts, features, git, launch, planning, settings
from deckhand.features import FEATURE_LABEL
from deckhand.linear.client import LinearError
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.feature import Feature
from deckhand.store.fake import FakeStore
from deckhand.store.linear import LinearStore
from deckhand.store.local import LocalRecords
from tests.fake_graphql import FakeGraphQL
from tests.test_clock import started as clocked
from tests.test_feature_approval import approve_everything, load
from tests.test_feature_approval import setup as approved_setup
from tests.test_step_decide import Connected, roles_connected

TEAM = ["--team-key", "ACME"]
NOW = datetime(2026, 11, 20, 9, 15, tzinfo=UTC)


class Git:
    def __init__(self, *listed: Path) -> None:
        self.listed = listed
        self.calls: list[tuple[list[str], Path | None]] = []

    def __call__(self, argv, cwd=None, stdin=None):
        self.calls.append((argv, cwd))
        out = ""
        if argv[:2] == ["git", "rev-parse"]:
            out = "abc123\n"
        elif argv[:3] == ["git", "worktree", "list"]:
            out = "".join(f"worktree {path}\nHEAD abc123\ndetached\n\n" for path in (cwd, *self.listed))
        return subprocess.CompletedProcess(argv, 0, out, "")


def configured() -> Path:
    folder = Path(os.environ["DECKHAND_CONFIG_DIR"])
    clone = folder.parent / "widgets"
    folder.mkdir(exist_ok=True)
    (folder / "config.toml").write_text(f'[clones]\nwidgets = "{clone}"\n')
    return clone


def step(store: FakeStore, runner=None) -> Feature:
    if runner is None:
        configured()
    return Feature(store, lambda: NOW, runner or Git())


def refreshed(clone: Path, add: bool) -> list[tuple[list[str], Path | None]]:
    planning = clone / ".worktrees" / "planning"
    added = [
        (["git", "worktree", "prune"], clone),
        (["git", "worktree", "add", "--detach", str(planning), "origin/HEAD"], clone),
    ]
    moved = [
        (["git", "worktree", "list", "--porcelain"], clone),
        (["git", "checkout", "--detach", "origin/HEAD"], planning),
    ]
    return [
        (["git", "fetch", "origin", "--prune"], clone),
        (["git", "rev-parse", "--verify", "--quiet", "origin/HEAD"], clone),
        (["git", "rev-parse", "--git-common-dir"], clone),
        *(added if add else moved),
        (["git", "rev-parse", "HEAD"], planning),
    ]


P1 = create_id("ACME:Alpha", "feature")
P2 = create_id("ACME:Beta", "feature")


def parked(store: FakeStore, name: str = "Alpha") -> str:
    id = create_id(f"ACME:{name}", "feature")
    store.create_project(id, "ACME", name, "Budget: 9 weeks.", [FEATURE_LABEL])
    return id


def test_pick_refuses_while_another_feature_is_open():
    store = FakeStore()
    parked(store, "Alpha")
    parked(store, "Beta")
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    clocked(store, "2026-11-16T00:00:00Z", P1)
    store.writes.clear()
    with pytest.raises(Refusal, match="1 features are open against the team's limit of 1"):
        step(store).apply(["pick", *TEAM, "--project", P2])
    assert store.writes == []


def test_pick_refuses_at_the_limit_and_passes_under_it():
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings(2, False))
    for name in ("Alpha", "Beta", "Gamma"):
        parked(store, name)
    p3 = create_id("ACME:Gamma", "feature")
    step(store).apply(["pick", *TEAM, "--project", P1])
    step(store).apply(["pick", *TEAM, "--project", P2])
    store.writes.clear()
    with pytest.raises(Refusal) as refused:
        step(store).apply(["pick", *TEAM, "--project", p3])
    assert str(refused.value) == (
        f"2 features are open against the team's limit of 2; finish or park one first: Beta ({P2}), Alpha ({P1})"
    )
    assert store.writes == []


def test_new_counts_against_the_team_limit_too():
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings(2, False))
    step(store).apply(["new", *TEAM, "--name", "Alpha"])
    step(store).apply(["new", *TEAM, "--name", "Beta"])
    store.writes.clear()
    with pytest.raises(Refusal, match="2 features are open against the team's limit of 2"):
        step(store).apply(["new", *TEAM, "--name", "Gamma"])
    assert store.writes == []


def test_new_park_while_a_feature_is_open(capsys):
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    clocked(store, "2026-11-16T00:00:00Z", P1)
    store.writes.clear()
    step(store, Git()).apply(["new", *TEAM, "--name", "Beta", "--park", "--reference", "https://example.com/a"])
    assert store.writes == [("create_project", create_id("ACME:Beta", "feature"))]
    held = store.project(create_id("ACME:Beta", "feature"))
    assert (held["labels"], held["start_date"], held["target_date"], held["lead"]) == (
        [FEATURE_LABEL],
        None,
        None,
        None,
    )
    assert held["description"] == "Reference (not a decision):\n- https://example.com/a"
    assert capsys.readouterr().out == f"done: parked Beta ({create_id('ACME:Beta', 'feature')})\n"


@pytest.mark.parametrize("started", [True, False])
def test_new_park_refuses_the_name_of_a_feature_already_picked(started: bool):
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    if started:
        store.set_project_dates(P1, "2026-11-16", "2026-11-23")
        clocked(store, "2026-11-16T00:00:00Z", P1)
    store.writes.clear()
    if not started:
        step(store, Git()).apply(["new", *TEAM, "--name", "Alpha", "--park"])
        assert store.writes == []
        return
    with pytest.raises(Refusal) as refused:
        step(store, Git()).apply(["new", *TEAM, "--name", "Alpha", "--park"])
    assert str(refused.value) == f"Alpha ({P1}) is planning, not parked; a picked feature is not parked by its name"
    assert store.writes == []


LEAD = ("set_project_lead", P1, "viewer-1")
SETTINGS = settings.issue_id("ACME")
ENSURED = [("create_issue", SETTINGS), ("cancel_issue", SETTINGS), ("put_record", SETTINGS, "team-settings", "ACME")]


def test_pick_starts_the_clock_with_one_week():
    store = FakeStore()
    parked(store)
    step(store).apply(["pick", *TEAM, "--project", P1])
    clocked = ("put_record", SETTINGS, "clock", P1)
    assert store.writes[-6:] == [LEAD, *ENSURED, clocked, ("set_project_dates", P1, "2026-11-20", "2026-11-27")]


def test_pick_and_create_set_the_lead():
    store = FakeStore()
    step(store).apply(["new", *TEAM, "--name", "Alpha"])
    step(store).apply(["new", *TEAM, "--name", "Alpha"])
    assert [w for w in store.writes if w[0] == "set_project_lead"] == [LEAD]
    step(store).apply(["park", *TEAM, "--project", P1])
    other = store.operator("viewer-2", "Bea")
    parked(other, "Beta")
    other.writes.clear()
    step(other).apply(["pick", *TEAM, "--project", P2])
    assert other.writes == [
        ("set_project_lead", P2, "viewer-2"),
        ("put_record", SETTINGS, "clock", P2),
        ("set_project_dates", P2, "2026-11-20", "2026-11-27"),
    ]
    assert (other.project(P2)["lead"], store.project(P1)["lead"]) == ("viewer-2", "viewer-1")


def test_reference_marked_as_reference_in_description():
    store = FakeStore()
    args = ["new", *TEAM, "--name", "Alpha", "--reference", "ACME-4"]
    step(store).apply(args)
    step(store).apply(args)
    [made] = store.team_projects("ACME")
    assert made["id"] == create_id("ACME:Alpha", "feature")
    assert "Reference (not a decision):\n- ACME-4" in made["description"]
    assert made["labels"] == ["deckhand"]
    clocked = [("put_record", SETTINGS, "clock", P1), ("set_project_dates", P1, "2026-11-20", "2026-11-27")]
    assert store.writes == [("create_project", P1), LEAD, *ENSURED, *clocked]


def test_new_refuses_while_another_is_open():
    store = FakeStore()
    step(store).apply(["new", *TEAM, "--name", "Alpha"])
    store.writes.clear()
    with pytest.raises(Refusal, match="1 features are open against the team's limit of 1; finish or park one first"):
        step(store).apply(["new", *TEAM, "--name", "Beta"])
    assert store.writes == []


def test_new_labels_a_project_an_older_run_left_unlabeled():
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "")
    step(store).apply(["new", *TEAM, "--name", "Alpha"])
    assert store.project(P1)["labels"] == ["deckhand"]
    assert [w[0] for w in store.writes] == [
        "create_project",
        "set_project_labels",
        "set_project_lead",
        "create_issue",
        "cancel_issue",
        "put_record",
        "put_record",
        "set_project_dates",
    ]


def test_park_refuses_with_an_approved_story():
    store = FakeStore()
    parked(store)
    step(store).apply(["pick", *TEAM, "--project", P1])
    store.create_issue("i1", "ACME", "t", "", P1, [])
    store.put_record("i1", Record("feature-approval", P1, "1", "person:s", {}))
    store.writes.clear()
    with pytest.raises(Refusal, match="feature-approval"):
        step(store).apply(["park", *TEAM, "--project", P1])
    assert store.writes == []


def test_park_clears_dates():
    store = FakeStore()
    parked(store)
    step(store).apply(["pick", *TEAM, "--project", P1])
    step(store).apply(["park", *TEAM, "--project", P1])
    assert store.writes[-1] == ("set_project_dates", P1, None, None)


def test_context_json_has_phase_budget_and_parked(capsys: pytest.CaptureFixture[str]):
    store = FakeStore()
    parked(store, "Alpha")
    parked(store, "Beta")
    step(store).apply(["pick", *TEAM, "--project", P1])
    capsys.readouterr()
    step(store).context([*TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert facts["open"][0]["phase"] == "planning"
    assert facts["open"][0]["budget"] == {
        "days_used": 0,
        "budget_days": 7,
        "half": False,
        "over": False,
        "set": False,
        "recorded": True,
    }
    assert facts["parked"] == [{"id": P2, "name": "Beta"}]


def test_context_prints_the_priority_linear_holds(capsys: pytest.CaptureFixture[str]):
    store = FakeStore()
    parked(store, "Alpha")
    step(store).apply(["pick", *TEAM, "--project", P1])
    capsys.readouterr()
    step(store).context(TEAM)
    assert "priority: No priority" in capsys.readouterr().out.splitlines()
    store.set_project_priority(P1, 2)
    step(store).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["open"][0]["priority"] == "High"


def test_parked_features_list_higher_priority_first(capsys: pytest.CaptureFixture[str]):
    store = FakeStore()
    parked(store, "Alpha")
    parked(store, "Beta")
    store.set_project_priority(P2, 1)
    step(store).context([*TEAM, "--json"])
    assert [p["name"] for p in json.loads(capsys.readouterr().out)["parked"]] == ["Beta", "Alpha"]


def test_feature_context_prints_the_ready_line_while_reapproval_is_due(capsys: pytest.CaptureFixture[str]):
    store = approved_setup()
    approve_everything(store)
    planning.save_section(store, load(store), "Invariants", "Totals are positive.", False)
    capsys.readouterr()
    step(store).context([*TEAM, "--json"])
    held = json.loads(capsys.readouterr().out)["open"][0]
    assert (held["phase"], held["gaps"], held["approval_void"]) == ("building", [], True)
    planning.save_section(store, load(store), "Contract", "POST /orders returns 202.", False)
    step(store).context(TEAM)
    out = capsys.readouterr().out
    assert "open feature: Alpha" in out and ", building, 2 stories" in out
    assert "approval: the feature changed after it was approved; approve it again" in out
    stale = "the feature review has not reviewed the current contract and stories; run a feature round"
    assert f"gap: {stale}" in out


def test_a_feature_name_cannot_forge_a_heading_in_feature_context(capsys: pytest.CaptureFixture[str]):
    store = approved_setup()
    store._projects[P1]["name"] = "Alpha\n## ● ACME-9 needs you"
    capsys.readouterr()
    step(store).context(TEAM)
    shown = capsys.readouterr().out.splitlines()
    assert f"open feature: Alpha ## ● ACME-9 needs you ({P1}), planning, 2 stories" in shown
    assert not [line for line in shown if line.startswith("##")]


def test_context_with_two_open_features_reports_both(capsys: pytest.CaptureFixture[str]):
    store = FakeStore()
    for id, name in ((P1, "Alpha"), (P2, "Beta")):
        store.create_project(id, "ACME", name, "", [FEATURE_LABEL])
        store.set_project_dates(id, "2026-11-16", "2026-11-23")
        clocked(store, "2026-11-16T00:00:00Z", id)
    step(store).context([*TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert [f["id"] for f in facts["open"]] == sorted([P1, P2])
    assert "more than one feature is open" in facts["anomaly"]
    step(store).context(TEAM)
    assert "more than one feature is open" in capsys.readouterr().out


def test_a_hand_made_project_with_dates_is_not_a_feature(capsys: pytest.CaptureFixture[str]):
    store = FakeStore()
    store.create_project("hand", "ACME", "Hand made", "")
    store.set_project_dates("hand", "2026-11-16", "2026-11-23")
    parked(store)
    capsys.readouterr()
    step(store).context([*TEAM, "--json"])
    facts = json.loads(capsys.readouterr().out)
    assert (facts["open"], facts["parked"]) == ([], [{"id": P1, "name": "Alpha"}])
    step(store).apply(["new", *TEAM, "--name", "Beta"])
    assert store.writes[-1] == ("set_project_dates", P2, "2026-11-20", "2026-11-27")


@pytest.mark.parametrize("action", [["pick"], ["park"]])
def test_pick_and_park_refuse_another_teams_feature_and_a_hand_made_project(action: list[str]):
    store = FakeStore()
    step(store).apply(["new", "--team-key", "OTHER", "--name", "Alpha"])
    store.create_project("hand", "ACME", "Hand made", "")
    store.writes.clear()
    for project in (create_id("OTHER:Alpha", "feature"), "hand"):
        with pytest.raises(Refusal, match="not a feature of team ACME"):
            step(store).apply([action[0], *TEAM, "--project", project, *action[1:]])
    assert store.writes == []


def test_feature_writes_as_person(monkeypatch: pytest.MonkeyPatch):
    roles = roles_connected(monkeypatch)
    with pytest.raises(Connected):
        Feature().apply(["new", *TEAM, "--name", "Alpha"])
    assert roles == ["person"]


def test_context_names_the_input_folder_it_makes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    step(FakeStore()).context(TEAM)
    folder = tmp_path / launch.INPUT
    assert f"input folder: {folder}" in capsys.readouterr().out.splitlines()
    assert folder.is_dir()
    step(FakeStore()).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["input_folder"] == str(folder)


class Unreachable:
    def __getattr__(self, name: str):
        raise LinearError("network", "could not reach Linear")


def test_context_names_the_input_folder_before_any_linear_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(LinearError):
        Feature(Unreachable()).context(TEAM)
    assert capsys.readouterr().out == f"input folder: {tmp_path / launch.INPUT}\n"


def test_new_fetches_and_moves_the_planning_worktree_to_origin(capsys: pytest.CaptureFixture[str]):
    clone, runner, store = configured(), Git(), FakeStore()
    step(store, runner).apply(["new", *TEAM, "--name", "Alpha"])
    assert runner.calls == refreshed(clone, add=True)
    assert f"read the code in: {clone / '.worktrees' / 'planning'} at abc123" in capsys.readouterr().out


def test_pick_fetches_and_moves_the_planning_worktree():
    clone, runner, store = configured(), Git(), FakeStore()
    parked(store)
    step(store, runner).apply(["pick", *TEAM, "--project", P1])
    assert runner.calls == refreshed(clone, add=True)


def test_a_refused_new_fetches_nothing():
    configured()
    runner, store = Git(), FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    clocked(store, "2026-11-16T00:00:00Z", P1)
    with pytest.raises(Refusal):
        step(store, runner).apply(["new", *TEAM, "--name", "Beta"])
    assert runner.calls == []


def test_fetch_moves_an_existing_planning_worktree(capsys: pytest.CaptureFixture[str]):
    clone = configured()
    planning = clone / ".worktrees" / "planning"
    planning.mkdir(parents=True)
    (planning / ".git").write_text("gitdir: elsewhere\n")
    runner, store = Git(planning), FakeStore()
    step(store, runner).apply(["fetch", *TEAM])
    assert runner.calls == refreshed(clone, add=False)
    assert store.writes == []
    assert capsys.readouterr().out == f"read the code in: {planning} at abc123\n"


def test_fetch_adds_a_worktree_in_place_of_an_empty_unlisted_directory():
    clone = configured()
    planning = clone / ".worktrees" / "planning"
    planning.mkdir(parents=True)
    runner = Git()
    step(FakeStore(), runner).apply(["fetch", *TEAM])
    assert runner.calls == refreshed(clone, add=True)
    assert not planning.exists()


@pytest.mark.parametrize("action", [["fetch"], ["new", "--name", "Alpha"]])
def test_without_a_clone_fetch_and_new_refuse_before_any_write(action: list[str]):
    runner, store = Git(), FakeStore()
    with pytest.raises(Refusal, match="no clone is configured"):
        step(store, runner).apply([action[0], *TEAM, *action[1:]])
    assert (runner.calls, store.writes) == ([], [])


def test_without_a_clone_pick_refuses_before_any_write():
    runner, store = Git(), FakeStore()
    parked(store)
    store.writes.clear()
    with pytest.raises(Refusal, match="no clone is configured"):
        step(store, runner).apply(["pick", *TEAM, "--project", P1])
    assert (runner.calls, store.writes) == ([], [])


def test_feature_context_moves_the_planning_worktree_to_origin_before_naming_it(capsys: pytest.CaptureFixture[str]):
    clone, runner = configured(), Git()
    planning = clone / ".worktrees" / "planning"
    step(FakeStore(), runner).context(TEAM)
    assert runner.calls == refreshed(clone, add=True)
    out = capsys.readouterr().out
    assert f"read the code in: {planning} at abc123" in out.splitlines() and "may be old" not in out
    step(FakeStore(), runner).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["planning"] == [
        {"label": "widgets", "path": str(planning), "sha": "abc123", "stale": ""}
    ]


class Offline(Git):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(argv, 1, "", "fatal: could not resolve host")
        return super().__call__(argv, cwd, stdin)


def test_feature_context_says_the_code_may_be_old_when_origin_cannot_be_fetched(capsys: pytest.CaptureFixture[str]):
    clone = configured()
    planning = clone / ".worktrees" / "planning"
    step(FakeStore(), Offline()).context(TEAM)
    out = capsys.readouterr().out
    assert "read the code in: no planning worktree for widgets yet; fetch one" in out and "no feature is open" in out
    planning.mkdir(parents=True)
    (planning / ".git").write_text("gitdir: elsewhere\n")
    step(FakeStore(), Offline(planning)).context(TEAM)
    said = capsys.readouterr().out.splitlines()
    at = said.index(f"read the code in: {planning} at abc123")
    assert said[at + 1] == (
        "note: widgets could not be refreshed, so this code may be old; tell the person: "
        "cannot fetch origin: fatal: could not resolve host"
    )


def test_a_worktree_that_lost_its_git_file_never_moves_or_names_the_clone(capsys: pytest.CaptureFixture[str]):
    clone = configured()
    commit = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "i"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True)
    subprocess.run(commit, cwd=clone, check=True)
    planning = git.worktree_path(clone, "planning")
    git.worktree_detached(clone, "planning", "main")
    (planning / ".git").unlink()
    Feature(FakeStore(), lambda: NOW).context(TEAM)
    out = capsys.readouterr().out
    assert "read the code in: no planning worktree for widgets yet; fetch one" in out
    assert git.head(clone) not in out
    git.refresh_detached(clone, planning, "main")
    branch = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], cwd=clone, capture_output=True, text=True)
    assert branch.stdout.strip() == "main"
    assert git.is_worktree(clone, planning)


def test_new_starts_the_clock_with_one_week(capsys: pytest.CaptureFixture[str]):
    clone, runner, store = configured(), Git(), FakeStore()
    step(store, runner).apply(["new", *TEAM, "--name", "Alpha"])
    assert runner.calls == refreshed(clone, add=True)
    assert store.writes == [
        ("create_project", P1),
        LEAD,
        ("create_issue", SETTINGS),
        ("cancel_issue", SETTINGS),
        ("put_record", SETTINGS, "team-settings", "ACME"),
        ("put_record", SETTINGS, "clock", P1),
        ("set_project_dates", P1, "2026-11-20", "2026-11-27"),
    ]
    [held] = [r for r in store.records(SETTINGS) if r.kind == "clock"]
    assert held.data == {"started": "2026-11-20T09:15:00Z", "by": "viewer-1"}
    assert capsys.readouterr().out.splitlines()[-1] == f"done: opened Alpha ({P1}), target 2026-11-27"


def test_budget_and_priority_are_saved_from_chat():
    store = FakeStore()
    parked(store)
    step(store).apply(["pick", *TEAM, "--project", P1])
    store.writes.clear()
    step(store).apply(["budget", *TEAM, "--project", P1, "--weeks", "2"])
    step(store).apply(["priority", *TEAM, "--project", P1, "--level", "high"])
    started = NOW.date()
    assert store.writes == [
        ("set_project_dates", P1, started.isoformat(), (started + timedelta(days=14)).isoformat()),
        ("put_record", settings.issue_id("ACME"), "budget", P1),
        ("set_project_priority", P1, 2),
    ]


@pytest.mark.parametrize(
    "args,rule",
    [(["budget", "--weeks", "3"], "--weeks takes 1 or 2"), (["priority", "--level", "Top"], "--level takes")],
)
def test_a_budget_or_priority_off_its_values_is_refused(args: list[str], rule: str):
    store = FakeStore()
    parked(store)
    store.writes.clear()
    with pytest.raises(Refusal, match=rule):
        step(store).apply([*args, *TEAM, "--project", P1])
    assert store.writes == []


def opened(store: FakeStore) -> None:
    configured()
    Feature(store, lambda: NOW - timedelta(days=7), Git()).apply(["new", *TEAM, "--name", "Alpha"])


def canceled(store: FakeStore) -> None:
    store.create_issue("s1", "ACME", "t", "", P1, [])
    store.cancel_issue("s1")
    cuts.retire(store, "ACME", features.load(store, store.project(P1) or {}))


def cut(store: FakeStore) -> None:
    store.create_issue("s1", "ACME", "t", "", P1, [])
    cuts.cut(store, "ACME", features.load(store, store.project(P1) or {}), "withdrawn", "viewer-1", "n1")


def emptied(store: FakeStore) -> None:
    cuts.retire(store, "ACME", features.load(store, store.project(P1) or {}))


def released(store: FakeStore) -> None:
    store.create_issue("s1", "ACME", "t", "", P1, [])
    store.set_issue_state("s1", "Done")


ENDINGS = [canceled, cut, emptied, released]


@pytest.mark.parametrize("park", [[], ["--park"]])
@pytest.mark.parametrize("ending", ENDINGS)
def test_new_refuses_the_name_of_a_feature_that_already_ran(ending, park: list[str]):
    store = FakeStore()
    opened(store)
    ending(store)
    store.writes.clear()
    with pytest.raises(Refusal, match="a feature named Alpha already ran; choose another name"):
        step(store).apply(["new", *TEAM, "--name", "Alpha", *park])
    assert store.writes == []


@pytest.mark.parametrize("ending", [canceled, cut, released])
def test_pick_refuses_a_feature_that_already_ran(ending):
    store = FakeStore()
    opened(store)
    ending(store)
    store.set_project_labels(P1, [FEATURE_LABEL])
    store.writes.clear()
    with pytest.raises(Refusal, match="a feature named Alpha already ran; choose another name"):
        step(store).apply(["pick", *TEAM, "--project", P1])
    assert store.writes == []


def test_pick_refuses_a_parked_feature_with_an_approval():
    store = FakeStore()
    parked(store)
    store.create_issue("s1", "ACME", "t", "", P1, [])
    store.put_record("s1", Record("feature-approval", P1, "1", "person:s", {}))
    store.writes.clear()
    with pytest.raises(Refusal, match="a feature named Alpha already ran; choose another name"):
        step(store).apply(["pick", *TEAM, "--project", P1])
    assert store.writes == []


def test_pick_starts_a_parked_feature_that_holds_a_drafted_story_again():
    store = FakeStore()
    parked(store)
    step(store).apply(["pick", *TEAM, "--project", P1])
    store.create_issue("s1", "ACME", "t", "", P1, [])
    store.put_record("s1", Record("draft-taken", "s1", "1", "agent:engine", {}))
    step(store).apply(["park", *TEAM, "--project", P1])
    store.writes.clear()
    step(store).apply(["pick", *TEAM, "--project", P1])
    assert store.writes[-2:] == [
        ("put_record", SETTINGS, "clock", P1),
        ("set_project_dates", P1, "2026-11-20", "2026-11-27"),
    ]


def test_park_stops_the_clock():
    store = FakeStore()
    settings.put(store, "ACME", settings.Settings())
    parked(store)
    step(store).apply(["pick", *TEAM, "--project", P1])
    store.writes.clear()
    step(store).apply(["park", *TEAM, "--project", P1])
    assert store.writes == [("put_record", SETTINGS, "clock", P1), ("set_project_dates", P1, None, None)]
    [held] = [r for r in store.records(SETTINGS) if r.kind == "clock"]
    assert held.data["started"] == ""


def test_context_says_the_budget_is_not_set_and_past_its_deadline(capsys: pytest.CaptureFixture[str]):
    store = FakeStore()
    parked(store)
    step(store).apply(["pick", *TEAM, "--project", P1])
    capsys.readouterr()
    Feature(store, lambda: NOW + timedelta(days=8), Git()).context(TEAM)
    out = capsys.readouterr().out.splitlines()
    assert "budget: 8 of 7 days used" in out and "past its deadline" in out
    assert "budget not set: one week unless the person wants two" in out


def test_feature_context_names_each_unread_spike_answer(capsys: pytest.CaptureFixture[str]):
    from deckhand import spikes

    store = approved_setup()
    question = "Does the queue keep order?"
    key = spikes.key(P1, question)
    store.put_document(spikes.answer_id(P1, key), P1, spikes.TITLE + question, "Yes.", True)
    capsys.readouterr()
    step(store).context(TEAM)
    line = f"unread spike: {key} {spikes.TITLE}{question}; read it with deckhand plan context spike {key}"
    assert line in capsys.readouterr().out.splitlines()
    step(store).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["open"][0]["unread_spikes"] == [
        {"key": key, "title": spikes.TITLE + question}
    ]


def test_new_counts_a_teammates_start_the_cache_has_not_seen(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    configured()
    fake = FakeStore(viewer="viewer-2")
    teammate = LinearStore(FakeGraphQL(fake), LocalRecords(tmp_path / "teammate.db"))
    settings.ensure(teammate, "ACME")
    settings.put(teammate, "ACME", settings.Settings(1, False))
    mine = LinearStore(FakeGraphQL(fake), LocalRecords(tmp_path / "mine.db"))
    assert settings.read(mine, "ACME") == (settings.Settings(1, False), None)
    teammate.create_project(P2, "ACME", "Beta", "", [FEATURE_LABEL])
    clock.start(teammate, "ACME", teammate.project(P2) or {}, NOW)
    step(mine).context([*TEAM, "--json"])
    assert [f["id"] for f in json.loads(capsys.readouterr().out)["open"]] == [P2]
    with pytest.raises(Refusal, match="1 features are open against the team's limit of 1"):
        step(mine).apply(["new", *TEAM, "--name", "Gamma"])


def test_context_notes_a_crossing_with_no_contract_test(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from tests.test_approval import CHOICE, crossing

    store = crossing(tmp_path, "")

    class Showing(Git):
        def __call__(self, argv, cwd=None, stdin=None):
            shown = (
                subprocess.run(argv, cwd=cwd, capture_output=True, text=True) if argv[:2] == ["git", "show"] else None
            )
            return shown if shown is not None else super().__call__(argv, cwd, stdin)

    capsys.readouterr()
    Feature(store, lambda: NOW, Showing()).context(TEAM)
    assert f"note: {CHOICE}" in capsys.readouterr().out.splitlines()
