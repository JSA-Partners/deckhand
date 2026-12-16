from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from deckhand import asks, learning, review, settle
from deckhand.step import Refusal
from deckhand.steps.review import FeatureReview, Review
from deckhand.steps.settle import Settle
from tests.test_feature_approval import P1
from tests.test_implplan import BASE, Git, repo
from tests.test_step_review import (
    PLAN,
    TEAM,
    BranchGit,
    feature_ready,
    finding_id,
    planned,
    raw,
    record_round,
    state,
    submit,
    worktree,
)

__all__ = ["repo", "state"]

SETTLE = ["s1", "--stage", "plan", *TEAM]


def test_settle_apply_writes_the_saved_rounds_settles(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    p3 = raw(severity="P3", settle=raw()["settle"] | {"answer": "Decline", "reason": "a typo"})
    choice = raw(summary="Ships later.", settle=raw()["settle"] | {"product_choice": True, "title": "Ship later"})
    record_round(Review(store, Git(BASE), repo), tmp_path, p3, choice)
    before = store.records("s1")
    Settle(store, Git(BASE), repo).apply(SETTLE)
    held = [r for r in store.records("s1") if r not in before]
    assert sorted((r.kind, r.subject, r.author) for r in held) == sorted(
        [
            (review.DECISION, finding_id(p3), settle.AUTHOR),
            (learning.PLANNABLE, finding_id(p3), settle.AUTHOR),
            (asks.PROPOSAL, finding_id(choice), "agent:review"),
            (learning.PLANNABLE, finding_id(choice), settle.AUTHOR),
        ]
    )
    [decision] = [r for r in held if r.kind == review.DECISION]
    assert decision.data["answer"] == "Decline" and "nonce" not in decision.data
    assert "done: settled 2 findings" in capsys.readouterr().out


def test_settle_apply_names_an_open_p1_to_fix_and_never_a_decline(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    p1, declined = raw(severity="P1", summary="Lost."), raw(settle=raw()["settle"] | {"answer": "Decline"})
    record_round(Review(store, Git(BASE), repo), tmp_path, p1, declined)
    capsys.readouterr()
    Settle(store, Git(BASE), repo).apply(SETTLE)
    assert capsys.readouterr().out.splitlines()[1:] == [f"fix: {finding_id(p1)}"]


def test_settle_names_a_re_raised_p1_and_accept_again(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    step, settling = Review(store, Git(BASE), repo), Settle(store, Git(BASE), repo)
    p1, p2 = raw(severity="P1", summary="Lost."), raw(summary="Gap.")
    record_round(step, tmp_path, p1, p2)
    settling.apply(SETTLE)
    submit(store, tmp_path, repo, PLAN + "\nRevision 1.\n")
    record_round(step, tmp_path, p1, p2)
    capsys.readouterr()
    settling.apply(SETTLE)
    assert capsys.readouterr().out.splitlines()[1:] == [f"fix: {finding_id(p1)}, {finding_id(p2)}"]


def test_settle_apply_twice_writes_nothing(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    record_round(Review(store, Git(BASE), repo), tmp_path, raw(), raw(severity="P1", summary="Lost."))
    step = Settle(store, Git(BASE), repo)
    step.apply(SETTLE)
    before = list(store.writes)
    step.apply(SETTLE)
    assert store.writes == before


def test_settle_context_prints_each_decision_and_writes_nothing(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    record_round(Review(store, Git(BASE), repo), tmp_path, raw())
    before = list(store.writes)
    capsys.readouterr()
    Settle(store, Git(BASE), repo).context(SETTLE)
    out = capsys.readouterr().out
    assert f"- {finding_id(raw())} P2: Accept, A step contradicts" in out
    assert store.writes == before


def test_settle_context_with_no_round_says_so(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    Settle(store, Git(BASE), repo).context(SETTLE)
    assert "no review round is saved" in capsys.readouterr().out


def test_settle_apply_with_no_round_refuses_with_no_write(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    before = list(store.writes)
    with pytest.raises(Refusal, match="no review round is saved"):
        Settle(store, Git(BASE), repo).apply(SETTLE)
    assert store.writes == before


def test_review_context_says_the_agent_declined(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    p3 = raw(severity="P3", settle=raw()["settle"] | {"answer": "Decline", "reason": "a typo"})
    step = Review(store, Git(BASE), repo)
    record_round(step, tmp_path, p3)
    Settle(store, Git(BASE), repo).apply(SETTLE)
    capsys.readouterr()
    step.context(SETTLE)
    assert f"{finding_id(p3)} correctness plan.md:3 A step contradicts a criterion. (declined by the agent)" in (
        capsys.readouterr().out
    )


def test_settle_apply_takes_the_project_for_a_feature_round(tmp_path: Path, capsys):
    store = feature_ready()
    p3 = raw(severity="P3", path="Contract", evidence="Contract")
    record_round(FeatureReview(store), tmp_path, p3)
    Settle(store).apply([P1, "--stage", "feature", *TEAM])
    found = finding_id(p3, "feature")
    for story in ("s1", "s2"):
        assert review.decided(store.records(story)) == {found: "Accept"}


def test_settle_names_what_to_fix_and_the_final_round_leaves_its_accepts_for_sign_off(
    tmp_path: Path, repo: Path, capsys
):
    store = planned(tmp_path, repo)
    step, settling = Review(store, Git(BASE), repo), Settle(store, Git(BASE), repo)
    for n in (1, 2):
        record_round(step, tmp_path, raw(summary=f"Gap {n}."))
        capsys.readouterr()
        settling.apply(SETTLE)
        assert f"fix: {finding_id(raw(summary=f'Gap {n}.'))}" in capsys.readouterr().out.splitlines()
        submit(store, tmp_path, repo, PLAN + f"\nRevision {n}.\n")
    late = raw(severity="P3", summary="A late nit.")
    record_round(step, tmp_path, late)
    capsys.readouterr()
    settling.apply(SETTLE)
    out = capsys.readouterr().out.splitlines()
    assert f"left for sign-off, fix none: {finding_id(late)}" in out
    assert not any(line.startswith("fix:") for line in out)
    step.context(SETTLE)
    out = capsys.readouterr().out
    assert "stop, settled" in out
    assert f"{finding_id(late)} correctness plan.md:3 A late nit. (accepted, left for sign-off)" in out


def later_nit(store, tmp_path: Path, repo: Path, capsys) -> list[str]:
    step, settling = Review(store, Git(BASE), repo), Settle(store, Git(BASE), repo)
    record_round(step, tmp_path, raw(summary="Gap."))
    settling.apply(SETTLE)
    submit(store, tmp_path, repo, PLAN + "\nRevision 1.\n")
    record_round(step, tmp_path, raw(severity="P3", summary="A late nit."))
    capsys.readouterr()
    settling.apply(SETTLE)
    return capsys.readouterr().out.splitlines()[1:]


NIT = finding_id(raw(severity="P3", summary="A late nit."))


def test_a_later_round_with_only_p3s_starts_no_further_round(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    assert later_nit(store, tmp_path, repo, capsys) == [f"left for sign-off, fix none: {NIT}"]
    Review(store, Git(BASE), repo).context(SETTLE)
    assert "stop, clean" in capsys.readouterr().out


@pytest.mark.parametrize(("pattern", "fixed"), [("src/new.py", True), ("src/*.py", True), ("infra/**", False)])
def test_a_later_p3_is_fixed_when_the_plan_changes_a_sensitive_path(
    tmp_path: Path, repo: Path, capsys, pattern: str, fixed: bool
):
    store = planned(tmp_path, repo)
    (repo / ".claude" / "deckhand.toml").write_text(f'repository_label = "widgets"\nsensitive_paths = ["{pattern}"]\n')
    said = "fix" if fixed else "left for sign-off, fix none"
    assert later_nit(store, tmp_path, repo, capsys) == [f"{said}: {NIT}"]


def branch_nit(store, git, tmp_path: Path, repo: Path, capsys) -> list[str]:
    for n, found in ((1, []), (2, [raw(severity="P3", summary="A late nit.")])):
        plan = review.RoundPlan(n, scoped=n > 1, base_hash="")
        parsed = review.parse_findings(json.dumps(found))
        store.put_record("s1", review.round_record("s1", "branch", plan, f"t{n}", parsed, f"c{n}"))
    capsys.readouterr()
    Settle(store, git, repo).apply(["s1", "--stage", "branch", *TEAM])
    return [line.split(":")[0] for line in capsys.readouterr().out.splitlines()[1:]]


class Changed(BranchGit):
    def __init__(self, *paths: str, broken: bool = False) -> None:
        super().__init__("c2", {})
        self.paths, self.broken = paths, broken

    def __call__(self, argv, cwd=None, stdin=None):
        if "--name-only" in argv:
            return subprocess.CompletedProcess(argv, 128 if self.broken else 0, "\n".join(self.paths), "fatal: bad")
        return super().__call__(argv, cwd, stdin)


@pytest.mark.parametrize(
    ("git", "said"),
    [
        (Changed("infra/main.tf"), "fix"),
        (Changed("app.py"), "left for sign-off, fix none"),
        (Changed(broken=True), "fix"),
    ],
)
def test_a_later_branch_p3_is_fixed_when_the_branch_changed_a_sensitive_path(
    tmp_path: Path, repo: Path, capsys, git: Changed, said: str
):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    (repo / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\nsensitive_paths = ["infra/**"]\n')
    assert branch_nit(store, git, tmp_path, repo, capsys) == [said]
