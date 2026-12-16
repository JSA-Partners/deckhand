from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from deckhand import features, planning, review, signoff, versions
from deckhand.gh import GhError
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.decide import Decide
from deckhand.steps.merge import Merge
from deckhand.store.cached import CachedStore
from deckhand.store.fake import FakeStore
from tests.test_feature_approval import load
from tests.test_step_build import Shell, repo, state
from tests.test_step_review import TEAM, answer, checked, raw
from tests.test_step_signoff import (
    Clock,
    Gh,
    branch_round,
    built,
    gap_text,
    overview,
    ready,
    reviewing,
    save_summary,
    second,
    sign,
    signable,
    two_signers,
    voids,
)

__all__ = ["repo", "state"]


def merge(store: FakeStore, repo: Path, gh: Gh, clock: Clock | None = None) -> None:
    clock = clock or Clock()
    Merge(store, gh, repo, clock.sleep, clock).apply(["s1", *TEAM])


def test_merge_pins_signed_head(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    question = sign(store, repo, state, capsys)
    assert [o["label"] for o in question["options"]] == ["Sign off", "Not yet"]
    assert question["question"] == "Sign off ACME-1?"
    gh = Gh(buckets=[["pending"], ["pass"]])
    clock = Clock()
    merge(store, repo, gh, clock)
    [merged] = gh.ran("gh", "pr", "merge")
    assert merged == ["gh", "pr", "merge", "7", "--repo", "acme/widgets", "--squash", "--match-head-commit", "c2"]
    assert gh.ran("gh", "pr", "ready") == [["gh", "pr", "ready", "7", "--repo", "acme/widgets"]]
    assert "--auto" not in merged and clock.slept == [15]
    assert voids(store) == []


def test_a_signed_story_merges_while_reapproval_is_due(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    planning.save_section(store, load(store), "Invariants", "Totals are positive.", False)
    assert load(store).reapproval_due and features.phase(load(store)) is features.Phase.BUILDING
    gh = Gh(buckets=[["pass"]])
    merge(store, repo, gh)
    merged = ["gh", "pr", "merge", "7", "--repo", "acme/widgets", "--squash", "--match-head-commit", "c2"]
    assert gh.ran("gh", "pr", "merge") == [merged]


def test_a_model_revised_after_the_sign_off_never_merges(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    from deckhand import models
    from tests.test_feature_approval import mapped
    from tests.test_models import TOOLS, model

    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    mapped(store, "s1", "concurrency", "a chart")
    store.put_record("s1", models.record("s1", model(), models.Verdict(True, None, None, None, False), TOOLS))
    gh = Gh(buckets=[["pass"]])
    with pytest.raises(Refusal) as refused:
        merge(store, repo, gh)
    assert (
        str(refused.value) == "ACME-1 has no current sign-off: checks at c2 ran another version of the model of ACME-1"
    )
    assert gh.ran("gh", "pr", "merge") == []
    assert "checks at c2 ran another version of the model of ACME-1" in overview(store, repo, capsys)["missing"]


def test_merge_refuses_when_head_moved(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    assert overview(store, repo, capsys)["missing"] == []
    gh = Gh(pr_head="c3")
    with pytest.raises(Refusal, match="void, head moved"):
        merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == [] and gh.ran("gh", "pr", "ready") == [
        ["gh", "pr", "ready", "7", "--repo", "acme/widgets", "--undo"]
    ]
    [void] = voids(store)
    nonce = signoff.signed(store.records("s1"), "s1").data["nonce"]
    assert (void.subject, void.data["head"], void.data["cause"]) == (f"s1:{nonce}", "c2", "head-moved")
    assert overview(store, repo, capsys)["missing"] == ["the sign-off at c2 is void: " + void.data["reason"]]
    with pytest.raises(Refusal, match="no current sign-off"):
        merge(store, repo, Gh())


@pytest.mark.parametrize("gh", [Gh(pr_head="c3"), Gh(moved=True)], ids=["pull-request-head", "pinned-merge"])
def test_a_head_moved_on_origin_names_the_way_back(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], gh: Gh
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    with pytest.raises(Refusal, match="needs a new sign-off: run build apply ACME-1 sync") as refused:
        merge(store, repo, gh)
    assert "review" in str(refused.value) and "summary" in str(refused.value)


def test_a_fresh_sign_off_after_a_void_is_current(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    with pytest.raises(Refusal, match="checks failed"):
        merge(store, repo, Gh(buckets=[["fail"]]))
    assert not signoff.current(store.records("s1"), "s1", "c2")
    sign(store, repo, state, capsys)
    assert signoff.current(store.records("s1"), "s1", "c2")
    gh = Gh()
    merge(store, repo, gh)
    assert len(gh.ran("gh", "pr", "merge")) == 1


def test_unpushed_signed_head_refuses_without_a_void(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    before = list(store.writes)
    gh = Gh(pr_head="c1", behind=True)
    with pytest.raises(Refusal, match="push the signed head first"):
        merge(store, repo, gh)
    assert store.writes == before and gh.ran("gh", "pr", "ready") == [] and gh.ran("gh", "pr", "merge") == []
    assert ["git", "merge-base", "--is-ancestor", "c1", "c2"] in gh.argvs


def test_checks_failing_after_pending_void_the_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh, clock = Gh(buckets=[["pending"], ["fail"]]), Clock()
    with pytest.raises(Refusal, match="checks failed: check 0"):
        merge(store, repo, gh, clock)
    assert clock.slept == [15] and gh.ran("gh", "pr", "merge") == []
    assert [(v.data["reason"], v.data["cause"]) for v in voids(store)] == [("checks failed: check 0", "checks-failed")]


def test_merge_refuses_when_github_finds_the_head_moved(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    with pytest.raises(Refusal, match="void, head moved"):
        merge(store, repo, Gh(moved=True))
    assert [(v.data["head"], v.data["cause"]) for v in voids(store)] == [("c2", "head-moved")]


def test_merge_refuses_on_failed_checks(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Gh(buckets=[["pass", "fail"]])
    with pytest.raises(Refusal, match="checks failed: check 1"):
        merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == []
    assert [v.data["reason"] for v in voids(store)] == ["checks failed: check 1"]
    assert "void" in overview(store, repo, capsys)["missing"][0]


def test_pending_checks_stop_after_a_hundred_seconds_without_a_record(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    before = list(store.writes)
    gh, clock = Gh(buckets=[["pending"]]), Clock()
    capsys.readouterr()
    merge(store, repo, gh, clock)
    assert "checks pending, run merge apply ACME-1 again" in capsys.readouterr().out
    assert clock.now == 100 and gh.ran("gh", "pr", "merge") == [] and store.writes == before


def test_not_yet_after_sign_off_is_not_current(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    sign(store, repo, state, capsys, "Not yet")
    assert overview(store, repo, capsys)["missing"] == ["the person answered Not yet"]
    with pytest.raises(Refusal, match="no current sign-off"):
        merge(store, repo, Gh())


def summarized(tmp_path: Path, repo: Path) -> FakeStore:
    store = signable(tmp_path, repo, tuicr=False)
    save_summary(store, tmp_path, repo)
    built(store)
    checked(store, "c2")
    return store


def test_proceed_does_not_cover_later_commits(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = summarized(tmp_path, repo)
    for n in (1, 2, 3):
        branch_round(store, raw(severity="P1"), n=n, head="c1")
    cap = ["review-cap", "ACME-1", "--stage", "branch"]
    question = answer(state, Decide(store, runner=Shell(head="c1"), repo=repo), capsys, cap, "Proceed")
    assert question["question"] == "3 review rounds left a P1 open on ACME-1: go on to sign-off?"
    assert "the branch review has not reviewed the signed head c2" in gap_text(store)
    with pytest.raises(Refusal, match="no current sign-off"):
        merge(store, repo, Gh())
    with pytest.raises(Refusal, match="has not reached its cap"):
        Decide(store, runner=Shell(), repo=repo).context([*cap, *TEAM])
    branch_round(store, n=4)
    sign(store, repo, state, capsys)
    merge(store, repo, Gh())


def test_a_sign_off_past_the_last_reviewed_head_never_merges(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = summarized(tmp_path, repo)
    for n in (1, 2, 3):
        branch_round(store, n=n, head="c1")
    gap = "the branch review has not reviewed the signed head c2; run a branch round"
    assert [g.hand for g in signoff.gaps(store.records("s1"), "s1", "c2", "ACME-1")] == [gap]
    held = signoff.version_at(store.records("s1"), "s1", "c2")
    data = {"answer": signoff.SIGN, "nonce": "n1", "by": "viewer-1"}
    store.put_record("s1", Record(signoff.KIND, "s1", held, "person:pat", data))
    gh = Gh()
    with pytest.raises(Refusal, match="has not reviewed the signed head"):
        merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == []


def test_void_returns_pr_to_draft(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Gh(buckets=[["fail"]])
    with pytest.raises(Refusal, match="void, checks failed"):
        merge(store, repo, gh)
    assert gh.ran("gh", "pr", "ready") == [
        ["gh", "pr", "ready", "7", "--repo", "acme/widgets"],
        ["gh", "pr", "ready", "7", "--repo", "acme/widgets", "--undo"],
    ]
    assert len(voids(store)) == 1


def test_merge_context_after_worktree_moved(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    capsys.readouterr()
    Merge(store, Shell(head="c3"), repo).context(["s1", *TEAM])
    out = capsys.readouterr().out
    assert "head moved: the worktree is at c3, signed at c2" in out and "ready" not in out


class Failing(Gh):
    def __init__(self, fails: tuple[str, ...], **kwargs) -> None:
        super().__init__(**kwargs)
        self.fails = fails

    def __call__(self, argv, cwd=None, stdin=None):
        if any(part in argv for part in self.fails):
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        return super().__call__(argv, cwd, stdin)


def test_a_void_whose_draft_call_failed_is_drafted_on_the_next_merge(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    with pytest.raises(Refusal, match="void, checks failed.*may still be ready"):
        merge(store, repo, Failing(("--undo",), buckets=[["fail"]], draft=False))
    assert len(voids(store)) == 1
    gh = Gh(draft=False)
    with pytest.raises(Refusal, match="no current sign-off"):
        merge(store, repo, gh)
    assert gh.ran("gh", "pr", "ready") == [["gh", "pr", "ready", "7", "--repo", "acme/widgets", "--undo"]]


def test_a_local_head_move_is_voided_when_github_cannot_be_reached(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    clock = Clock()
    unreachable = Failing(("view",))
    unreachable.head = "c3"
    with pytest.raises(Refusal, match="void, head moved: the worktree is at c3.*may still be ready") as refused:
        Merge(store, unreachable, repo, clock.sleep, clock).apply(["s1", *TEAM])
    assert "sync" not in str(refused.value)
    assert [(v.data["head"], v.data["cause"]) for v in voids(store)] == [("c2", "head-moved")]


def test_merge_waits_for_second_signoff(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    two_signers(store)
    sign(store, repo, state, capsys)
    gh = Gh()
    written = list(store.writes)
    with pytest.raises(Refusal, match="^ACME-1 is waiting for a second sign-off$"):
        merge(store, repo, gh)
    assert store.writes == written and gh.ran("gh", "pr", "merge") == [] and gh.ran("gh", "pr", "ready") == []
    second(store, repo, state, capsys, "teammate-2", "Sign off")
    merge(store, repo, gh)
    assert len(gh.ran("gh", "pr", "merge")) == 1


def test_second_signoff_does_not_outlive_a_void(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    two_signers(store)
    sign(store, repo, state, capsys)
    second(store, repo, state, capsys, "teammate-2", "Sign off")
    with pytest.raises(Refusal, match="checks failed"):
        merge(store, repo, Gh(buckets=[["fail"]]))
    sign(store, repo, state, capsys)
    gh = Gh()
    with pytest.raises(Refusal, match="^ACME-1 is waiting for a second sign-off$"):
        merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == []
    second(store, repo, state, capsys, "teammate-2", "Sign off")
    merge(store, repo, gh)
    assert len(gh.ran("gh", "pr", "merge")) == 1


def test_merge_context_of_a_merged_story_names_its_after_merge_work(capsys: pytest.CaptureFixture[str]):
    from tests.test_step_decide import feature_store, released

    store = released(feature_store())
    capsys.readouterr()
    Merge(store).context(["ACME-1", *TEAM])
    assert capsys.readouterr().out.splitlines() == [
        "ACME-1 has merged; do its after-merge items from deckhand after context ACME-1"
    ]


def test_merge_context_lists_unfixed_findings_once_signed_for_a_hand(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    from tests.test_step_signoff import UNFIXED, as_hand, with_unfixed

    store = with_unfixed(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    capsys.readouterr()
    Merge(store, Shell(), repo).context(["s1", *TEAM])
    assert UNFIXED not in capsys.readouterr().out.splitlines()
    as_hand(tmp_path, repo, monkeypatch)
    Merge(store, Shell(), repo).context(["s1", *TEAM])
    assert capsys.readouterr().out.splitlines()[1:] == [UNFIXED]


def test_a_sign_off_recorded_before_done_in_tuicr_does_not_merge(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, _ = reviewing(tmp_path, repo, state, capsys)
    held = signoff.version_at(store.records("s1"), "s1", "c2")
    data = {"answer": signoff.SIGN, "nonce": "n1", "by": "viewer-1"}
    store.put_record("s1", Record(signoff.KIND, "s1", held, "person:pat", data))
    before = list(store.writes)
    gh = Gh()
    with pytest.raises(Refusal, match="no current sign-off: the person has not said Done in tuicr"):
        merge(store, repo, gh)
    assert store.writes == before and gh.ran("gh", "pr", "merge") == [] and gh.ran("gh", "pr", "ready") == []


NOT_MERGEABLE = "X Pull request acme/widgets#7 is not mergeable: the merge commit cannot be cleanly created."
NOT_MERGEABLE = "X Pull request acme/widgets#7 is not mergeable."
CONFLICT_REFUSAL = "the sign-off at c2 is void, merge conflict with the default branch; ACME-1 needs a new sign-off"


def test_a_conflicting_pull_request_voids_the_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Gh(mergeable=["CONFLICTING"])
    with pytest.raises(Refusal) as refused:
        merge(store, repo, gh)
    assert refused.value.rule == CONFLICT_REFUSAL
    assert [v.data["cause"] for v in voids(store)] == ["conflict"]
    assert gh.ran("gh", "pr", "ready") == [["gh", "pr", "ready", "7", "--repo", "acme/widgets", "--undo"]]
    assert gh.ran("gh", "pr", "checks") == [] and gh.ran("gh", "pr", "merge") == []


def test_an_unknown_mergeable_state_waits_with_the_checks(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    before = list(store.writes)
    gh, clock = Gh(mergeable=["UNKNOWN"]), Clock()
    capsys.readouterr()
    merge(store, repo, gh, clock)
    assert "mergeability pending, run merge apply ACME-1 again" in capsys.readouterr().out
    assert clock.now == 100 and gh.ran("gh", "pr", "merge") == [] and store.writes == before
    assert all("mergeable" in a[a.index("--json") + 1].split(",") for a in gh.ran("gh", "pr", "list"))
    gh = Gh(mergeable=["UNKNOWN", "UNKNOWN", "MERGEABLE"])
    merge(store, repo, gh)
    assert len(gh.ran("gh", "pr", "merge")) == 1 and voids(store) == []


def test_a_conflict_github_finds_at_merge_time_voids(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Gh(mergeable=["MERGEABLE", "CONFLICTING"], refused=NOT_MERGEABLE)
    with pytest.raises(Refusal) as refused:
        merge(store, repo, gh)
    assert refused.value.rule == CONFLICT_REFUSAL
    assert [v.data["cause"] for v in voids(store)] == ["conflict"]
    assert len(gh.ran("gh", "pr", "list")) == 2


@pytest.mark.parametrize("mergeable", ["MERGEABLE", "UNKNOWN"])
def test_a_not_mergeable_refusal_without_a_conflict_does_not_void(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], mergeable: str
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    before = list(store.writes)
    gh = Gh(mergeable=["MERGEABLE", "MERGEABLE", mergeable], refused=NOT_MERGEABLE)
    with pytest.raises(GhError, match="is not mergeable"):
        merge(store, repo, gh)
    assert voids(store) == [] and store.writes == before
    assert gh.ran("gh", "pr", "ready") == [["gh", "pr", "ready", "7", "--repo", "acme/widgets"]]


def test_a_conflict_found_while_checks_are_pending_voids(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Gh(mergeable=["MERGEABLE", "CONFLICTING"], buckets=[["pending"]])
    with pytest.raises(Refusal) as refused:
        merge(store, repo, gh)
    assert refused.value.rule == CONFLICT_REFUSAL
    assert [v.data["cause"] for v in voids(store)] == ["conflict"] and gh.ran("gh", "pr", "merge") == []


def ignoring(repo: Path, *names: str) -> None:
    listed = ", ".join(f'"{name}"' for name in names)
    (repo / ".claude" / "deckhand.toml").write_text(f'repository_label = "widgets"\nignored_checks = [{listed}]\n')


def test_an_ignored_failing_check_does_not_void_the_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    ignoring(repo, "check 1")
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Gh(buckets=[["pass", "fail"]])
    merge(store, repo, gh)
    [merged] = gh.ran("gh", "pr", "merge")
    assert merged == ["gh", "pr", "merge", "7", "--repo", "acme/widgets", "--squash", "--match-head-commit", "c2"]
    assert voids(store) == []


def test_an_ignored_pending_check_does_not_hold_the_merge(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    ignoring(repo, "check 1")
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh, clock = Gh(buckets=[["pass", "pending"]], draft=False), Clock()
    merge(store, repo, gh, clock)
    assert len(gh.ran("gh", "pr", "merge")) == 1 and clock.slept == []


def test_merge_context_json_prints_the_same_facts(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    from tests.test_step_signoff import UNFIXED, as_hand, with_unfixed

    store = with_unfixed(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    as_hand(tmp_path, repo, monkeypatch)
    capsys.readouterr()
    Merge(store, Shell(), repo).context(["s1", *TEAM])
    lines = capsys.readouterr().out.splitlines()
    Merge(store, Shell(), repo).context(["s1", "--json", *TEAM])
    found = json.loads(capsys.readouterr().out)
    assert found == {"standing": lines[0], "unfixed": lines[1:]} and found["unfixed"] == [UNFIXED]


def test_merge_context_json_of_a_merged_story_names_its_after_merge_work(capsys: pytest.CaptureFixture[str]):
    from tests.test_step_decide import feature_store, released

    store = released(feature_store())
    capsys.readouterr()
    Merge(store).context(["ACME-1", "--json", *TEAM])
    assert json.loads(capsys.readouterr().out) == {
        "merged": "ACME-1 has merged; do its after-merge items from deckhand after context ACME-1"
    }


class NoChecks(Gh):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:3] == ["gh", "pr", "checks"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "no checks reported on the 'deckhand/acme-1' branch")
        return super().__call__(argv, cwd, stdin)


def after_ready(gh: Gh) -> list[list[str]]:
    calls = [argv for argv in gh.argvs if argv[:2] == ["gh", "pr"]]
    return calls[calls.index(["gh", "pr", "ready", "7", "--repo", "acme/widgets"]) :]


SETTLED = [
    ["gh", "pr", "ready", "7", "--repo", "acme/widgets"],
    ["gh", "pr", "checks", "7", "--repo", "acme/widgets", "--json", "name,bucket"],
    ["gh", "pr", "list", "--repo", "acme/widgets", "--head", "acme-1-orders", "--state", "open",
     "--json", "number,url,isDraft,headRefOid,mergeable", "--limit", "1"],
    ["gh", "pr", "checks", "7", "--repo", "acme/widgets", "--json", "name,bucket"],
    ["gh", "pr", "merge", "7", "--repo", "acme/widgets", "--squash", "--match-head-commit", "c2"],
]  # fmt: skip


@pytest.mark.parametrize("make", [Gh, NoChecks], ids=["pass", "no checks reported"])
def test_a_pass_read_right_after_ready_waits_for_the_checks_ready_starts(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], make: type[Gh]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh, clock = make(), Clock()
    merge(store, repo, gh, clock)
    assert after_ready(gh) == SETTLED and clock.slept == [15] and voids(store) == []


def test_a_fail_read_right_after_ready_voids_at_once(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh, clock = Gh(buckets=[["fail"]]), Clock()
    with pytest.raises(Refusal, match="checks failed: check 0"):
        merge(store, repo, gh, clock)
    assert after_ready(gh) == [
        ["gh", "pr", "ready", "7", "--repo", "acme/widgets"],
        ["gh", "pr", "checks", "7", "--repo", "acme/widgets", "--json", "name,bucket"],
        ["gh", "pr", "ready", "7", "--repo", "acme/widgets", "--undo"],
    ]
    assert clock.slept == [] and [v.data["cause"] for v in voids(store)] == ["checks-failed"]


def test_a_pull_request_already_ready_merges_on_its_first_pass(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh, clock = Gh(buckets=[["pass"]], draft=False), Clock()
    merge(store, repo, gh, clock)
    assert gh.ran("gh", "pr", "ready") == [] and clock.slept == []
    assert [argv[:3] for argv in gh.argvs if argv[:2] == ["gh", "pr"]][-2:] == [
        ["gh", "pr", "checks"],
        ["gh", "pr", "merge"],
    ]
    [merged] = gh.ran("gh", "pr", "merge")
    assert merged == ["gh", "pr", "merge", "7", "--repo", "acme/widgets", "--squash", "--match-head-commit", "c2"]


class Slow(Gh):
    def __init__(self, clock: Clock, slow: str) -> None:
        super().__init__()
        self.clock, self.slow = clock, slow

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:3] == ["gh", "pr", self.slow]:
            self.clock.now += 20
        return super().__call__(argv, cwd, stdin)


@pytest.mark.parametrize("slow", ["ready", "checks"])
def test_the_settle_window_runs_from_the_ready_call_returning_to_the_checks_read(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], slow: str
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    clock = Clock()
    gh = Slow(clock, slow)
    merge(store, repo, gh, clock)
    assert after_ready(gh) == SETTLED and clock.slept == [15]


WRITES = (
    *("pass c1", "pass c2", "fail c1", "fail c2", "round c1", "round c2"),
    *("sign c2", "sign c1", "not yet c2", "agent c2", "void c2"),
)
SIGNABLE = ["pass c2", "round c2", "sign c2"]


def written(store: FakeStore, name: str, n: int, me: str) -> Record:
    what, _, head = name.partition(" ")
    if what in ("pass", "fail"):
        return Record("checks", "s1", head, "agent:checks", {"head": head, "passed": what == "pass"})
    if what == "round":
        return review.round_record("s1", "branch", review.RoundPlan(n, False, ""), f"hash{n}", [], head)
    records = store.records("s1")
    held = versions.held(records, signoff.KIND, "s1")
    if what == "void":
        sign = held or Record(signoff.KIND, "s1", "c2:none", "person:s", {"nonce": "none"})
        return signoff.void_record("s1", sign, "checks failed: check 0", signoff.CHECKS_FAILED)
    said = signoff.NOT_YET if what == "not" else signoff.SIGN
    author = "agent:hand" if what == "agent" else "person:s"
    version = signoff.version_at(records, "s1", head) or f"{head}:none"
    return Record(signoff.KIND, "s1", version, author, {"answer": said, "nonce": f"n{n}", "by": me})


def test_merge_marks_ready_only_on_a_current_sign_off(tmp_path: Path, repo: Path, state: Path):
    base = signable(tmp_path, repo, tuicr=False)
    save_summary(base, tmp_path, repo)
    built(base)
    me = base.viewer()["id"]

    @settings(max_examples=200, deadline=None)
    @given(writes=st.lists(st.sampled_from(WRITES), max_size=4).flatmap(lambda more: st.permutations(SIGNABLE + more)))
    def readies(writes: list[str]) -> None:
        store = copy.deepcopy(base)
        for n, name in enumerate(writes, start=1):
            store.put_record("s1", written(store, name, n, me))
        records = store.records("s1")
        gh = Gh()
        try:
            merge(store, repo, gh)
        except Refusal:
            pass
        if [argv for argv in gh.ran("gh", "pr", "ready") if "--undo" not in argv]:
            held = signoff.signed(records, "s1")
            assert held is not None and held.author.startswith(review.PERSON)
            assert (held.data["answer"], signoff.signed_head(held)) == (signoff.SIGN, "c2")
            assert signoff.gaps(records, "s1", "c2", "ACME-1") == []
            assert signoff.voided(records, "s1", held) is None

    readies()


WIDGETS = "https://github.com/acme/widgets/pull/"
PULL = {"number": 7, "url": f"{WIDGETS}7", "state": "MERGED", "headRefName": "acme-1-orders", "headRefOid": "c2"}


class Merged(Gh):
    def __init__(self, *prs: dict, listed: bool = True) -> None:
        super().__init__()
        self.prs, self.listed = [{"repo": "acme/widgets"} | pr for pr in prs or [PULL]], listed

    def __call__(self, argv, cwd=None, stdin=None):
        repo = argv[argv.index("--repo") + 1] if "--repo" in argv else ""
        mine = [pr for pr in self.prs if pr["repo"] == repo]
        if argv[:3] == ["gh", "pr", "list"]:
            self.argvs.append(argv)
            head, wanted = argv[argv.index("--head") + 1], argv[argv.index("--state") + 1]
            found = [pr for pr in mine if pr["headRefName"] == head and pr["state"].lower() == wanted]
            return subprocess.CompletedProcess(argv, 0, json.dumps(found if self.listed else []), "")
        if argv[:3] == ["gh", "pr", "view"]:
            self.argvs.append(argv)
            found = next(pr for pr in mine if pr["number"] == int(argv[3]))
            return subprocess.CompletedProcess(argv, 0, json.dumps(found), "")
        return super().__call__(argv, cwd, stdin)


def merged_records(store: FakeStore) -> list[dict]:
    return [r.data for r in store.records("s1") if r.kind == "merged"]


def test_a_merge_github_took_but_linear_never_linked_is_settled_with_no_status(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    before = store.issues(["s1"])[0]["state"]
    capsys.readouterr()
    merge(store, repo, Merged())
    assert capsys.readouterr().out == "done: ACME-1 merged in pull request #7\n"
    assert merged_records(store) == [{"number": 7, "url": PULL["url"], "head": "c2", "linear_state": before}]
    assert [a["url"] for a in store.attachments_of("s1")] == [PULL["url"]]
    assert store.issues(["s1"])[0]["state"] == before
    assert [w for w in store.writes if w[0] == "set_issue_state"] == []
    written = list(store.writes)
    merge(store, repo, Merged())
    assert capsys.readouterr().out == "done: ACME-1 has merged\n"
    assert store.writes == written


def test_a_merge_records_the_fact_and_links_the_pull_request(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    merge(store, repo, Gh())
    assert merged_records(store) == [
        {"number": 7, "url": "https://example.test/pull/7", "head": "c2", "linear_state": "Backlog"}
    ]
    assert [a["url"] for a in store.attachments_of("s1")] == ["https://example.test/pull/7"]


def test_a_linked_pull_request_of_another_repository_is_not_this_storys_merge(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    store.attach("s1", "https://github.com/acme/infra/pull/7", "Pull request #7", "", {})
    other = PULL | {"headRefName": "acme-9-other", "headRefOid": "c9"}
    infra = PULL | {"repo": "acme/infra", "url": "https://github.com/acme/infra/pull/7"}
    with pytest.raises(Refusal, match="ACME-1 has no open pull request"):
        merge(store, repo, Merged(other, infra))
    assert merged_records(store) == []


def test_a_closed_pull_request_linked_first_does_not_hide_the_merged_one(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    closed = PULL | {"number": 5, "url": f"{WIDGETS}5", "state": "CLOSED", "headRefOid": "c1"}
    for pr in (closed, PULL):
        store.attach("s1", pr["url"], f"Pull request #{pr['number']}", "", {})
    capsys.readouterr()
    merge(store, repo, Merged(closed, PULL, listed=False))
    assert capsys.readouterr().out == "done: ACME-1 merged in pull request #7\n"
    assert [r["number"] for r in merged_records(store)] == [7]


def test_a_story_linear_reopens_after_its_merge_is_not_merged_again(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    merge(store, repo, Merged())
    store.set_issue_state("s1", "Todo")
    [story] = load(store).live[:1]
    assert features.done(story) is False
    written = list(store.writes)
    with pytest.raises(Refusal, match="ACME-1 has no open pull request"):
        merge(store, repo, Merged())
    assert store.writes == written


PINNED = ["gh", "pr", "merge", "7", "--repo", "acme/widgets", "--squash", "--match-head-commit", "c2"]
ON = 'repository_label = "widgets"\nadmin_merge = true\n'
OPEN_PULL = {
    "state": "open",
    "draft": False,
    "mergeable": True,
    "head": {"sha": "c2"},
    "base": {"ref": "main", "repo": {"default_branch": "main"}},
}


def passed(name: str, conclusion: str | None = "success", app: int = 5, n: int = 1) -> dict:
    status = "completed" if conclusion else "queued"
    return {"id": n, "name": name, "status": status, "conclusion": conclusion, "app": {"id": app}}


class Ruled(Gh):
    def __init__(
        self,
        policy: str = ON,
        pull: dict | None = None,
        rules: list[dict] | None = None,
        runs: list[dict] | None = None,
        broken: str = "",
        **rest,
    ) -> None:
        super().__init__(**rest)
        wanted = [{"context": "unit", "integration_id": 5}]
        required = {"type": "required_status_checks", "parameters": {"required_status_checks": wanted}}
        self.broken = broken
        self.answers = {
            "contents/.claude/deckhand.toml": policy,
            "pulls/7": json.dumps(OPEN_PULL | (pull or {})),
            "rules/branches/main": json.dumps([[{"type": "pull_request"}, required, *(rules or [])]]),
            "branches/main": json.dumps({"protection": {"required_status_checks": {"contexts": [], "checks": []}}}),
            "commits/c2/check-runs": json.dumps([{"check_runs": [passed("unit")] if runs is None else runs}]),
            "commits/c2/status": json.dumps([{"statuses": []}]),
        }

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] != ["gh", "api"]:
            return super().__call__(argv, cwd, stdin)
        self.argvs.append(argv)
        path = argv[-1].removeprefix("repos/acme/widgets/").split("?")[0]
        if path == self.broken:
            return subprocess.CompletedProcess(argv, 1, "", "HTTP 502: Bad Gateway")
        return subprocess.CompletedProcess(argv, 0, self.answers[path], "")


def admin(repo: Path, more: str = "") -> None:
    (repo / ".claude" / "deckhand.toml").write_text(ON + more)


def test_admin_merge_adds_the_bypass_to_the_same_pinned_merge(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Ruled()
    merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == [[*PINNED, "--admin"]] and voids(store) == []
    assert "done: merged ACME-1 at c2" in capsys.readouterr().out


def test_without_the_key_no_rule_is_read(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Ruled()
    merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == [PINNED] and gh.ran("gh", "api") == []


def test_a_key_github_does_not_hold_merges_without_the_bypass(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Ruled(policy='repository_label = "widgets"\n')
    merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == [PINNED]


IGNORING = 'ignored_checks = ["unit"]\n'


@pytest.mark.parametrize(
    ("made", "why"),
    [
        ({"runs": []}, "required check unit has not reported"),
        ({"runs": [passed("unit", app=6)]}, "required check unit has not reported"),
        ({"runs": [passed("unit", None)]}, "required check unit has not finished"),
        ({"runs": [passed("unit", "failure")]}, "required check unit did not pass"),
        ({"runs": [passed("unit", "skipped")]}, "required check unit did not pass"),
        ({"runs": [passed("unit", "failure"), passed("unit", n=2)]}, "required check unit did not pass"),
        ({"runs": [passed("unit", "failure")], "policy": ON + IGNORING}, "required check unit did not pass"),
        ({"runs": [], "policy": ON + IGNORING}, "required check unit has not reported"),
        ({"runs": [passed("unit"), passed("docs", "failure")]}, "check docs did not pass"),
        ({"runs": [passed("unit"), passed("unit", "failure", app=6)], "policy": ON}, "check unit did not pass"),
        ({"runs": [passed("unit"), passed("docs", None)]}, "check docs has not finished"),
        ({"rules": [{"type": "workflows"}]}, "the base branch has a rule deckhand does not check: workflows"),
        ({"pull": {"mergeable": False}}, "GitHub does not report it free of conflicts"),
        ({"pull": {"mergeable": None}}, "GitHub does not report it free of conflicts"),
        ({"pull": {"draft": True}}, "the pull request is not open and ready"),
        ({"pull": {"head": {"sha": "c3"}}}, "the pull request is at c3"),
        (
            {"pull": {"base": {"ref": "live", "repo": {"default_branch": "main"}}}},
            "the pull request merges into live, not the default branch main",
        ),
    ],
)
def test_admin_merge_holds_what_the_bypass_would_skip(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], made: dict, why: str
):
    admin(repo, IGNORING)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Ruled(**made)
    with pytest.raises(Refusal) as refused:
        merge(store, repo, gh)
    assert refused.value.rule == f"ACME-1 is not merged: {why}; the sign-off at c2 stands"
    assert gh.ran("gh", "pr", "merge") == [] and voids(store) == []


def test_admin_merge_leaves_out_an_ignored_check_no_rule_requires(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    runs = [passed("unit"), passed("docs", "failure"), passed("extra", "skipped")]
    gh = Ruled(policy=ON + 'ignored_checks = ["docs"]\n', runs=runs)
    merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == [[*PINNED, "--admin"]]


@pytest.mark.parametrize(
    "path",
    [
        "contents/.claude/deckhand.toml",
        "pulls/7",
        "rules/branches/main",
        "branches/main",
        "commits/c2/check-runs",
        "commits/c2/status",
    ],
)
def test_admin_merge_takes_no_failed_read_for_a_pass(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], path: str
):
    admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh = Ruled(broken=path)
    with pytest.raises(Refusal, match="^ACME-1 is not merged: GitHub could not be read, .*502.* stands$"):
        merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == [] and voids(store) == []


def test_admin_merge_reads_the_sign_off_again_after_the_wait(
    tmp_path: Path,
    repo: Path,
    state: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    held = signoff.signed(store.records("s1"), "s1")
    void = signoff.void_record("s1", held, "the person took it back", signoff.HEAD_MOVED)
    gh, clock, read = Ruled(buckets=[["pending"], ["pass"]]), Clock(), store.project_issues

    # Another machine's void reaches this one only with a new read of the feature's issues.
    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        monkeypatch.setattr(store, "project_issues", lambda project: store.put_record("s1", void) and read(project))

    with pytest.raises(Refusal, match="^ACME-1 is not merged, its sign-off changed while the checks ran: "):
        Merge(CachedStore(store), gh, repo, sleep, clock).apply(["s1", *TEAM])
    assert gh.ran("gh", "pr", "merge") == []


def test_admin_merge_waits_for_a_second_sign_off_turned_on_during_the_wait(
    tmp_path: Path,
    repo: Path,
    state: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    gh, clock, team_read = Ruled(buckets=[["pending"], ["pass"]]), Clock(), store.feature_projects

    # A teammate's change reaches this machine only with a read of the team.
    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        monkeypatch.setattr(store, "feature_projects", lambda *args: two_signers(store) or team_read(*args))

    with pytest.raises(Refusal, match="waiting for a second sign-off$"):
        Merge(CachedStore(store), gh, repo, sleep, clock).apply(["s1", *TEAM])
    assert gh.ran("gh", "pr", "merge") == []


@pytest.mark.parametrize("on", [False, True])
def test_a_merge_githubs_rules_block_is_one_plain_sentence(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], on: bool
):
    if on:
        admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    capsys.readouterr()
    gh = Ruled(refused="X Pull request acme/widgets#7 is not mergeable: the base branch policy prohibits the merge.")
    merge(store, repo, gh)
    assert capsys.readouterr().out == (
        "ACME-1 is not merged because GitHub's rules block it; the person can merge "
        "https://example.test/pull/7 on GitHub at the signed head c2, and deckhand will pick that up\n"
    )
    assert voids(store) == [] and not any("--undo" in argv for argv in gh.ran("gh", "pr", "ready"))


def test_a_branch_github_wants_brought_up_to_date_voids_so_its_hand_can_take_main(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    behind = "X Pull request acme/widgets#7 is not mergeable: the head branch is not up to date with the base branch."
    gh = Gh(mergeable=["MERGEABLE"], refused=behind)
    with pytest.raises(
        Refusal, match="is void, GitHub merges only a branch that has main in it.*build apply ACME-1 sync"
    ):
        merge(store, repo, gh)
    assert [v.data["cause"] for v in voids(store)] == ["conflict"]


def test_a_branch_behind_main_keeps_its_sign_off_where_the_bypass_skips_that_rule(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    admin(repo)
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    behind = "X Pull request acme/widgets#7 is not mergeable: the head branch is not up to date with the base branch."
    gh = Ruled(refused=behind)
    merge(store, repo, gh)
    assert gh.ran("gh", "pr", "merge") == [[*PINNED, "--admin"]] and voids(store) == []
