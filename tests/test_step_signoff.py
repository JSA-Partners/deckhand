from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from deckhand import (
    answers,
    asks,
    bypass,
    claims,
    decisions,
    features,
    implplan,
    mirror,
    reminder,
    review,
    seen,
    settings,
    signoff,
    talk,
    terminal,
    versions,
    wakes,
)
from deckhand import chat as chats
from deckhand.actions import Attach
from deckhand.policy import FILE, ORIGIN
from deckhand.records import Record
from deckhand.screen import CUT
from deckhand.step import Refusal
from deckhand.steps.ask import Ask
from deckhand.steps.checks import Checks
from deckhand.steps.decide import Decide
from deckhand.steps.merge import Merge
from deckhand.steps.review import Review
from deckhand.steps.signoff import ENGINE, SCREENS, Signoff
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from deckhand.summary import SHAPE, digest
from tests import origin
from tests.test_feature_approval import reapprove
from tests.test_implplan import BASE, Git
from tests.test_step_build import BRANCH, Shell, labeled, repo, state
from tests.test_step_review import CHOICE, PLAN, TEAM, answer, checked, raw, record_round
from tests.test_step_review import submit as submit_plan
from tests.times import without_times

__all__ = ["repo", "state"]

QUOTED = ("git", "-c", "core.quotePath=false")
SOURCE = "".join(f"line {n}\n" for n in range(1, 31))
QUEUE_HUNK = "diff --git a/src/queue.py b/src/queue.py\n--- a/src/queue.py\n+++ b/src/queue.py\n@@ -10,3 +10,4 @@\n"
QUEUE_HUNK += " line 10\n line 11\n+line 12\n line 13\n"


def summary(new_here: int = 1, where: str = "src/queue.py:12") -> dict:
    entries = [{"text": f"new thing {n}", "path": "src/queue.py"} for n in range(new_here)]
    to_check = [{"where": where, "why": "a retry reuses the key"}]
    return {"intents": [], "new_here": entries, "screenshots": [], "state_diagram": None, "to_check": to_check}


class Gh(Shell):
    def __init__(
        self,
        pr_head: str = "c2",
        buckets: list[list[str]] | None = None,
        moved: bool = False,
        behind: bool = False,
        draft: bool = True,
        mergeable: list[str] | None = None,
        refused: str = "",
    ) -> None:
        super().__init__()
        self.pr_head, self.moved, self.behind, self.draft = pr_head, moved, behind, draft
        self.buckets = buckets if buckets is not None else [["pass"]]
        self.mergeable = mergeable if mergeable is not None else ["MERGEABLE"]
        self.refused = refused

    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0 if self.behind else 1, "", "")
        if argv[:3] == ["gh", "pr", "list"]:
            self.argvs.append(argv)
            state = self.mergeable.pop(0) if len(self.mergeable) > 1 else self.mergeable[0]
            pr = {"number": 7, "url": "https://example.test/pull/7", "isDraft": self.draft, "headRefOid": self.pr_head}
            return subprocess.CompletedProcess(argv, 0, json.dumps([pr | {"mergeable": state}]), "")
        if argv[:3] == ["gh", "pr", "checks"]:
            self.argvs.append(argv)
            now = self.buckets.pop(0) if len(self.buckets) > 1 else self.buckets[0]
            rows = [{"name": f"check {n}", "bucket": bucket} for n, bucket in enumerate(now)]
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
        if argv[:3] == ["gh", "pr", "merge"] and self.moved:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "Head branch was modified. Review and try the merge again.")
        if argv[:3] == ["gh", "pr", "merge"] and self.refused:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", self.refused)
        return super().__call__(argv, cwd, stdin)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def branch_round(
    store: FakeStore, *items: dict, n: int = 1, head: str = "c2", carried: list[str] | None = None
) -> None:
    found = review.parse_findings(json.dumps(list(items)))
    plan = review.RoundPlan(n, scoped=n > 1, base_hash="")
    store.put_record("s1", review.round_record("s1", "branch", plan, f"hash{n}", found, head, carried or []))


def save_summary(store: FakeStore, tmp_path: Path, repo: Path, made: dict | None = None) -> None:
    path = tmp_path / "change.json"
    path.write_text(json.dumps(made if made is not None else summary(1)))
    Signoff(store, Diffing(diff=QUEUE_HUNK), repo).apply(["s1", "summary", "--summary", str(path), *TEAM])


def built(store: FakeStore, head: str = "c2") -> None:
    held = signoff.held_summary(store.records("s1"), "s1", head)
    data = {"head": head, "base": "c1", "sha": None, "hunks": [], "summary": digest(held) if held else None}
    store.put_record("s1", Record(signoff.TUICR, "s1", head, "agent:signoff", data))


def signable(tmp_path: Path, repo: Path, tuicr: bool = True) -> FakeStore:
    store = labeled(tmp_path, repo)
    store.assign("s1", store.viewer()["id"])
    record_round(Review(store, Git(BASE), repo), tmp_path)
    if tuicr:
        built(store)
    return store


def ready(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], tuicr: bool = True) -> FakeStore:
    store = signable(tmp_path, repo, tuicr=False)
    save_summary(store, tmp_path, repo)
    if tuicr:
        built(store)
    branch_round(store, raw())
    fixed(store, raw())
    checked(store, "c2")
    return store


def fixed(store: FakeStore, *items: dict, stage: str = "branch") -> None:
    for found in review.parse_findings(json.dumps(list(items))):
        store.put_record("s1", review.accept_record(review.finding_id(found, stage), "hash1"))


def sign(store: FakeStore, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], choice: str = "Sign off"):
    return answer(state, Decide(store, runner=Shell(), repo=repo), capsys, ["sign-off", "ACME-1"], choice)


def gap_text(store: FakeStore, head: str = "c2") -> str:
    return "; ".join(g.hand for g in signoff.gaps(store.records("s1"), "s1", head, "ACME-1"))


def not_ready_options(store: FakeStore, repo: Path, capsys: pytest.CaptureFixture[str]) -> list[str]:
    capsys.readouterr()
    Decide(store, runner=Shell(), repo=repo).context(["sign-off", "ACME-1", *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    return [o["label"] for o in asked["tool_input"]["questions"][0]["options"]]


def voids(store: FakeStore) -> list:
    return [r for r in store.records("s1") if r.kind == signoff.VOID]


def overview(store: FakeStore, repo: Path, capsys: pytest.CaptureFixture[str]) -> dict:
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM, "--json"])
    return json.loads(capsys.readouterr().out)


class Showing(Shell):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:2] == ["git", "show"] and origin.answer(argv, cwd) is None:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, SOURCE, "")
        return super().__call__(argv, cwd, stdin)


def test_a_to_check_entry_outside_the_diff_is_refused(tmp_path: Path, repo: Path):
    store = signable(tmp_path, repo)
    written = list(store.writes)
    made = summary() | {"to_check": [{"where": "src/queue.py:40", "why": "the key"}]}
    with pytest.raises(Refusal, match="to_check entry 0 names src/queue.py:40, which the diff does not show"):
        save_summary(store, tmp_path, repo, made)
    assert store.writes == written


DELETION = "diff --git a/src/old.py b/src/old.py\ndeleted file mode 100644\n--- a/src/old.py\n+++ /dev/null\n"
DELETION += "@@ -1,2 +0,0 @@\n-a\n-b\n"


def summarize(store: FakeStore, tmp_path: Path, repo: Path, made: dict, diff: str) -> None:
    path = tmp_path / "change.json"
    path.write_text(json.dumps(made))
    Signoff(store, Diffing(diff=diff), repo).apply(["s1", "summary", "--summary", str(path), *TEAM])


def test_a_diff_with_no_new_line_takes_an_empty_to_check(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    summarize(store, tmp_path, repo, summary() | {"to_check": []}, DELETION)
    assert signoff.held_summary(store.records("s1"), "s1", "c2") is not None
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM, "--screen", "4"])
    assert capsys.readouterr().out.splitlines()[1:] == ["nothing in the diff shows a new line to check"]


def test_a_diff_with_new_lines_refuses_an_empty_to_check(tmp_path: Path, repo: Path):
    store = signable(tmp_path, repo)
    written = list(store.writes)
    with pytest.raises(Refusal, match="to_check must hold at least one entry"):
        summarize(store, tmp_path, repo, summary() | {"to_check": []}, QUEUE_HUNK)
    assert store.writes == written


def test_screen_four_shows_each_line_to_check_with_its_code(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    shell = Showing()
    capsys.readouterr()
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "4"])
    assert capsys.readouterr().out.splitlines() == [
        "4 what to check for ACME-1 at c2",
        "src/queue.py:12: a retry reuses the key",
        "  11 line 11",
        "> 12 line 12",
        "  13 line 13",
    ]
    assert shell.ran("git", "show", "c2:src/queue.py") == [["git", "show", "c2:src/queue.py"]]


class Changed(Showing):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:5] == [*QUOTED, "diff", "--name-only"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "src/queue.py\nCLAUDE.md\n.claude/rules/x.md\n", "")
        return super().__call__(argv, cwd, stdin)


def test_what_to_check_names_each_changed_instruction_file(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    shell = Changed()
    capsys.readouterr()
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "4"])
    assert capsys.readouterr().out.splitlines()[:4] == [
        "4 what to check for ACME-1 at c2",
        "instruction file changed: CLAUDE.md",
        "instruction file changed: .claude/rules/x.md",
        "src/queue.py:12: a retry reuses the key",
    ]
    assert shell.ran(*QUOTED, "diff", "--name-only") == [
        [*QUOTED, "diff", "--name-only", "--no-renames", f"{ORIGIN}...c2"]
    ]


def test_an_instruction_file_shows_when_nothing_else_is_to_check(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    summarize(store, tmp_path, repo, summary() | {"to_check": []}, DELETION)
    capsys.readouterr()
    Signoff(store, Changed(), repo).context(["s1", *TEAM, "--screen", "4"])
    assert capsys.readouterr().out.splitlines()[1:] == [
        "instruction file changed: CLAUDE.md",
        "instruction file changed: .claude/rules/x.md",
        "nothing in the diff shows a new line to check",
    ]


class PolicyChanged(Showing):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:5] == [*QUOTED, "diff", "--name-only"]:
            self.argvs.append(argv)
            out = "CLAUDE.md\n.claude/deckhand.toml\n.claude/deckhand/lenses/perf.md\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        return super().__call__(argv, cwd, stdin)


def test_what_to_check_names_each_changed_policy_file(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = signable(tmp_path, repo)
    summarize(store, tmp_path, repo, summary() | {"to_check": []}, DELETION)
    capsys.readouterr()
    Signoff(store, PolicyChanged(), repo).context(["s1", *TEAM, "--screen", "4"])
    assert capsys.readouterr().out.splitlines()[1:] == [
        "instruction file changed: CLAUDE.md",
        "policy file changed: .claude/deckhand.toml",
        "policy file changed: .claude/deckhand/lenses/perf.md",
        "nothing in the diff shows a new line to check",
    ]


def test_overview_without_a_worktree_lists_it_as_missing(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = labeled(tmp_path, repo)
    (repo / ".worktrees" / BRANCH).rmdir()
    assert overview(store, repo, capsys)["missing"] == ["ACME-1 has no worktree on this machine"]


def test_commits_after_the_last_branch_round_need_a_review(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo, tuicr=False)
    save_summary(store, tmp_path, repo)
    built(store)
    branch_round(store, raw(), head="c1")
    checked(store, "c2")
    assert re.search("the branch review has not reviewed the signed head c2", gap_text(store))
    branch_round(store, raw(), n=2)
    fixed(store, raw())
    sign(store, repo, state, capsys)
    assert signoff.current(store.records("s1"), "s1", "c2")


def test_not_ready_sign_off_offers_not_yet_and_back_and_records_not_yet(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    save_summary(store, tmp_path, repo)
    assert not_ready_options(store, repo, capsys) == [signoff.NOT_YET, signoff.BACK]
    sign(store, repo, state, capsys, signoff.NOT_YET)
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    assert held.data["answer"] == signoff.NOT_YET
    assert not signoff.current(store.records("s1"), "s1", "c2")


def test_an_early_not_yet_wakes_the_hand(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = signable(tmp_path, repo)
    start = Record(asks.HAND_START, "s1", "v1", "agent:hand", {})
    store.put_record("s1", start)
    save_summary(store, tmp_path, repo)
    assert asks.wake_due(store.records("s1"), "s1") is None
    sign(store, repo, state, capsys, signoff.NOT_YET)
    assert asks.wake_due(store.records("s1"), "s1") is None
    sign(store, repo, state, capsys, "Split the migration out.")
    woken = asks.wake_due(store.records("s1"), "s1")
    assert woken is not None and woken.kind == signoff.KIND


def test_a_sign_off_in_the_persons_own_words_is_not_yet_and_reaches_the_hand(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    store.put_record("s1", Record(asks.HAND_START, "s1", "v1", "agent:hand", {}))
    sign(store, repo, state, capsys, "Tax first, then ship it.")
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    assert (held.data["answer"], held.data["note"]) == (signoff.NOT_YET, "Tax first, then ship it.")
    assert not signoff.current(store.records("s1"), "s1", "c2")
    woken = asks.wake_due(store.records("s1"), "s1")
    assert woken == held
    [item] = talk.items(woken)
    body = wakes.body(store.issue("s1"), [woken], store.records("s1")).splitlines()
    assert f"- {item['id']}: Tax first, then ship it." in body


@pytest.mark.parametrize("words", ["Sign off, Not yet", ""])
def test_labels_or_nothing_typed_as_a_sign_off_are_refused(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], words: str
):
    store = ready(tmp_path, repo, state, capsys)
    store.writes.clear()
    with pytest.raises(Refusal, match="is not one of Sign off, Not yet"):
        sign(store, repo, state, capsys, words)
    assert store.writes == []


def test_sign_off_on_a_not_ready_question_is_refused_and_writes_nothing(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    save_summary(store, tmp_path, repo)
    store.writes.clear()
    with pytest.raises(Refusal, match="is not one of Not yet, Back"):
        sign(store, repo, state, capsys, signoff.SIGN)
    assert store.writes == []
    assert not [r for r in store.records("s1") if r.kind == signoff.KIND]


def test_back_on_the_sign_off_question_records_nothing(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    save_summary(store, tmp_path, repo)
    store.writes.clear()
    sign(store, repo, state, capsys, signoff.BACK)
    assert without_times(store.writes) == []
    assert "no sign-off recorded" in capsys.readouterr().out


def test_a_ready_sign_off_keeps_its_options(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    capsys.readouterr()
    Decide(store, runner=Shell(), repo=repo).context(["sign-off", "ACME-1", *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    assert [o["label"] for o in asked["tool_input"]["questions"][0]["options"]] == [signoff.SIGN, signoff.NOT_YET]


def test_a_summary_is_refused_while_an_accepted_p1_is_open(tmp_path: Path, repo: Path):
    store = signable(tmp_path, repo)
    p1 = raw(severity="P1", path="src/queue.py")
    branch_round(store, p1)
    finding = review.finding_id(review.parse_findings(json.dumps([p1]))[0], "branch")
    store.put_record("s1", Record(review.DECISION, finding, "v1", "person:pat", {"answer": review.ACCEPT}))
    before = store.records("s1")
    with pytest.raises(Refusal, match=f"accepted P1 {finding} is open"):
        save_summary(store, tmp_path, repo)
    assert store.records("s1") == before


def test_sign_off_lists_everything_missing(tmp_path: Path, repo: Path):
    store = signable(tmp_path, repo)
    branch_round(store, raw(severity="P1"))
    with pytest.raises(Refusal) as refused:
        Decide(store, runner=Shell(), repo=repo).context(["sign-off", "ACME-1", *TEAM])
    rule = refused.value.rule
    for gap in ("no change summary", "branch review has not stopped clean", "checks are not"):
        assert gap in rule


def test_a_new_local_commit_leaves_the_sign_off_behind(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    capsys.readouterr()
    Signoff(store, Shell(head="c3"), repo).context(["s1", *TEAM, "--json"])
    missing = json.loads(capsys.readouterr().out)["missing"]
    assert "the head moved to c3" in missing and "checks are not passing at c3" in missing


def test_branch_cap_proceed_clears_the_branch_review(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    for n in (1, 2, 3):
        branch_round(store, raw(severity="P1"), n=n)
    step = Decide(store, runner=Shell(), repo=repo)
    assert re.search("branch review has not stopped clean", gap_text(store))
    question = answer(state, step, capsys, ["review-cap", "ACME-1", "--stage", "branch"], "Proceed")
    assert question["question"] == "3 review rounds left a P1 open on ACME-1: go on to sign-off?"
    assert [r.subject for r in store.records("s1") if r.kind == review.CAP_DECISION] == ["s1:branch:3"]
    sign(store, repo, state, capsys)
    assert signoff.current(store.records("s1"), "s1", "c2")


def test_standing_names_void_reason(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    assert signoff.standing(store.records("s1"), "s1", "c3") == "the head moved to c3"
    with pytest.raises(Refusal, match="checks failed"):
        Merge(store, Gh(buckets=[["fail"]]), repo, Clock().sleep, Clock()).apply(["s1", *TEAM])
    voided = "the sign-off at c2 is void: checks failed: check 0"
    assert signoff.standing(store.records("s1"), "s1", "c3") == voided


def test_cap_question_skips_carry_rounds(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    for n in (1, 2, 3):
        branch_round(store, raw(severity="P1"), n=n)
    last = review.last(review.rounds_of(store.records("s1"), "s1:branch"))
    carry = review.RoundPlan(4, scoped=True, base_hash="hash3", carry=True)
    store.put_record("s1", review.carry_record("s1", "branch", carry, last, "c2"))
    capsys.readouterr()
    Decide(store, Shell(), repo).context(["review-cap", "ACME-1", "--stage", "branch", *TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["chat"][-1] == "3 rounds left a P1 open; 1 P1 open at c2"


def test_findings_screen_folds_doubtful_and_shows_declines(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sure, doubtful = raw(summary="Sure thing.", confidence=0.6), raw(summary="Maybe.", confidence=0.3)
    branch_round(store, raw(severity="P1", summary="Declined."), n=1)
    answer(
        state,
        Decide(store),
        capsys,
        ["finding", "ACME-1", "--finding", _id(raw(severity="P1", summary="Declined."))],
        "Leave it",
    )
    branch_round(store, doubtful, sure, n=2, head="c1")
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM, "--screen", "3"])
    lines = capsys.readouterr().out.splitlines()
    assert lines.index("doubtful:") > next(i for i, line in enumerate(lines) if "Sure thing." in line)
    assert "Maybe." in lines[lines.index("doubtful:") + 1]
    assert "Declined." in lines[lines.index("declined by the person:") + 1]
    assert "reviewed at c1, not this head" in lines


def test_review_commit_is_built_once_per_head(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Diffing()
    for _ in range(2):
        Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert len(shell.ran("git", "commit")) == 1
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM, "--screen", "5"])
    out = capsys.readouterr().out
    assert "tuicr -r c1..c2" in out and "src/a.py: contract site" in out


def test_a_revised_summary_at_the_same_head_rebuilds_the_review_commit(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Diffing()
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    summarize(store, tmp_path, repo, summary(where="src/a.py:1"), ONE_HUNK)
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert len(shell.ran("git", "commit")) == 2
    [hunk] = versions.held(store.records("s1"), signoff.TUICR, "s1").data["hunks"]
    assert hunk["reason"] == "contract site; to check: a retry reuses the key"


SLUG = "acme/widgets@acme-1-orders/commits/c2..c2"


ONE_HUNK = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old\n+new\n"
TWO_HUNKS = ONE_HUNK + "@@ -10 +10 @@\n-old10\n+new10\n"


class Diffing(Shell):
    def __init__(
        self, sessions: list[dict] | None = None, comments: list[dict] | None = None, diff: str = ONE_HUNK
    ) -> None:
        super().__init__()
        self.sessions, self.comments, self.diff = sessions or [], comments or [], diff
        self.broken = ""

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[3:4] == ["diff"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, self.diff, "")
        if argv[:3] == ["git", "branch", "--show-current"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "acme-1-orders\n", "")
        if argv[:2] == ["tuicr", "review"] and self.broken:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 1 if self.broken == "fails" else 0, self.broken, "")
        if argv[:2] == ["tuicr", "review"]:
            self.argvs.append(argv)
            out = {"list": self.sessions, "comments": self.comments}[argv[2]]
            return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")
        return super().__call__(argv, cwd, stdin)


def _id(found: dict) -> str:
    return review.finding_id(review.parse_findings(json.dumps([found]))[0], "branch")


def gaps_at_head(store: FakeStore, repo: Path) -> str:
    return gap_text(store)


def test_sign_off_waits_for_the_person_on_a_delivery_finding(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    delivery = raw(changes_delivery=True, settle=CHOICE)
    branch_round(store, delivery, n=2)
    [gap] = [g for g in signoff.gaps(store.records("s1"), "s1", "c2", "ACME-1") if g.id == _id(delivery)]
    assert gap.hand == f"{_id(delivery)} is a P2 not yet settled; run settle apply ACME-1 --stage branch"
    assert "decide" not in gap.hand
    store.put_record("s1", asks.proposal_record(_id(delivery), "v", "out of scope"))
    assert f"{_id(delivery)} waits for the person's decision" in gaps_at_head(store, repo)
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", _id(delivery)], "Leave it")
    sign(store, repo, state, capsys)
    assert signoff.current(store.records("s1"), "s1", "c2")


def test_sign_off_rechecks_the_plan_review_at_the_current_plan(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    submit_plan(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    assert "the plan review has not stopped clean at the current plan" in gaps_at_head(store, repo)
    record_round(Review(store, Git(BASE), repo), tmp_path)
    sign(store, repo, state, capsys)
    assert signoff.current(store.records("s1"), "s1", "c2")


def test_sign_off_needs_the_review_commit_at_the_head(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    assert "no tuicr review is built at c2" in gaps_at_head(store, repo)
    shell = Diffing()
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    sign(store, repo, state, capsys)
    assert signoff.current(store.records("s1"), "s1", "c2")


def tuicr_held(store: FakeStore) -> Record:
    [held] = [r for r in store.records("s1") if r.kind == signoff.TUICR]
    return held


def said(id: str, content: str) -> dict:
    return {"id": id, "location": "src/a.py:1", "path": "src/a.py", "start_line": 1, "side": "new", "content": content}


def test_the_persons_tuicr_comments_are_shown_apart_from_the_seeded_reasons(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Diffing(sessions=[{"slug": SLUG}], comments=[said("seed1", "contract site"), said("p1", "Rename this.")])
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "5", "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert shown["comments"] == [said("p1", "Rename this.")]
    assert shown["lines"][-2:] == ["your comments:", "- src/a.py:1: Rename this."]
    assert overview(store, repo, capsys)["screens"]["tuicr"] == "built"
    Signoff(store, shell, repo).context(["s1", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert shown["screens"]["tuicr"] == "built, 1 comment from you"
    assert shown["comments"] == [said("p1", "Rename this.")]


@pytest.mark.parametrize("broken", ["fails", "not json"])
def test_the_tuicr_screen_prints_when_tuicr_cannot_be_read(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], broken: str
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Diffing()
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    shell.broken = broken
    capsys.readouterr()
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "5", "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert shown["comments"] == [] and "- src/a.py: contract site" in shown["lines"]


def test_the_tuicr_command_is_printed_from_the_story_worktree(
    tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy")
    spaced = tmp_path / "my repo"
    (spaced / ".claude").mkdir(parents=True)
    (spaced / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\n')
    store = ready(tmp_path, spaced, state, capsys, tuicr=False)
    worktree = shlex.quote(str(spaced / ".worktrees" / BRANCH))
    capsys.readouterr()
    Signoff(store, Diffing(), spaced).apply(["s1", "review", *TEAM])
    assert capsys.readouterr().out.splitlines()[1] == f"{ENGINE}: cd {worktree} && tuicr -r c1..c2"
    Signoff(store, Diffing(), spaced).context(["s1", *TEAM, "--screen", "5"])
    assert capsys.readouterr().out.splitlines()[2] == f"cd {worktree} && tuicr -r c1..c2"


def screen(store: FakeStore, repo: Path, capsys: pytest.CaptureFixture[str], n: int) -> list[str]:
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM, "--screen", str(n)])
    return capsys.readouterr().out.splitlines()


def test_screen_one_shows_each_intent_and_the_new_here_lines(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    intents = [
        {"title": "Charge once", "lines": ["retries reuse the key", "no double charge"]},
        {"title": "Log the retry", "lines": ["one line per attempt"]},
    ]
    save_summary(store, tmp_path, repo, summary(1) | {"intents": intents})
    assert screen(store, repo, capsys, 1) == [
        "1 what changed for ACME-1 at c2",
        "Charge once",
        "  retries reuse the key",
        "  no double charge",
        "Log the retry",
        "  one line per attempt",
        "new here: new thing 0 (src/queue.py)",
    ]


def plan_round(store: FakeStore, target: str, *items: dict) -> list[review.Finding]:
    found = review.parse_findings(json.dumps(list(items)))
    plan = review.RoundPlan(2, scoped=True, base_hash="")
    store.put_record("s1", review.round_record("s1", "plan", plan, target, found))
    return found


def test_findings_screen_lists_the_open_findings_of_the_last_plan_round(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    assert not any(line.startswith("plan round") for line in screen(store, repo, capsys, 3))
    kept, unsure = raw(summary="Kept open."), raw(summary="Unsure plan.", line=7, confidence=0.3)
    found = plan_round(store, "planhash", kept, raw(summary="Declined plan.", line=5), unsure)
    gone = review.finding_id(found[1], "plan")
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", gone], "Decline")
    lines = screen(store, repo, capsys, 3)
    start = lines.index("plan round 2, open:")
    assert start > lines.index("branch round 1") + 1
    section = lines[start + 1 : lines.index("declined by the person:")]
    assert section[0] == "reviewed plan version planhash, not the current one"
    assert "Kept open." in section[1] and section[2] == "doubtful:" and "Unsure plan." in section[3]
    assert len(section) == 4


def test_findings_screen_shows_the_plan_round_before_any_branch_round(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    current = versions.held(store.records("s1"), implplan.PURPOSE, "s1")
    plan_round(store, current.version, raw(summary="Kept open."))
    lines = screen(store, repo, capsys, 3)
    assert lines[1:3] == ["the branch review has not run", "plan round 2, open:"]
    assert len(lines) == 4 and "Kept open." in lines[3]


def test_findings_screen_leaves_out_plan_findings_the_hand_fixed(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = signable(tmp_path, repo)
    current = versions.held(store.records("s1"), implplan.PURPOSE, "s1")
    [fixed] = plan_round(store, current.version, raw(summary="Fixed by the hand."))
    store.put_record("s1", review.accept_record(review.finding_id(fixed, "plan"), "v"))
    assert not any(line.startswith("plan round") for line in screen(store, repo, capsys, 3))


def test_review_apply_prints_each_selected_hunk_and_its_reason(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    capsys.readouterr()
    Signoff(store, Diffing(), repo).apply(["s1", "review", *TEAM])
    held = versions.held(store.records("s1"), signoff.TUICR, "s1")
    out = capsys.readouterr().out.splitlines()
    assert out[2:] == [f"- {h['path']}: {h['reason']}" for h in held.data["hunks"]] and len(out) > 2


def test_sign_off_of_a_story_in_another_repository_refuses(tmp_path: Path, repo: Path):
    store = signable(tmp_path, repo)
    store.set_labels("s1", ["gadgets"])
    reapprove(store)
    with pytest.raises(Refusal, match="another repository"):
        Decide(store, runner=Shell(), repo=repo).context(["sign-off", "ACME-1", *TEAM])


@pytest.mark.parametrize(
    "step,args",
    [
        (Review, ["s1", "round", "--stage", "branch", "--target", "t", "--findings", "f.json"]),
        (Checks, ["s1"]),
        (Signoff, ["s1", "summary", "--summary", "s.json"]),
        (Signoff, ["s1", "reply"]),
        (Merge, ["s1"]),
    ],
)
def test_every_hand_write_refuses_a_story_another_holds(tmp_path: Path, repo: Path, step: type, args: list[str]):
    store = signable(tmp_path, repo)
    store.assign("s1", "bob")
    store.writes.clear()
    with pytest.raises(Refusal, match="^ACME-1 belongs to bob$"):
        step(store, Shell(), repo, me=lambda: "ann").apply([*args, *TEAM])
    assert store.writes == []


def two_signers(store: FakeStore) -> None:
    settings.put(store, "ACME", settings.Settings(1, True))


def second(store: FakeStore, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], by: str, choice: str):
    step = Decide(store, runner=Shell(), repo=repo, me=lambda: by)
    return answer(state, step, capsys, ["second-sign-off", "ACME-1"], choice)


def test_second_signoff_needs_another_person(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    two_signers(store)
    sign(store, repo, state, capsys)
    owner = store.viewer()["id"]
    assert signoff.current(store.records("s1"), "s1", "c2")
    assert not signoff.current(store.records("s1"), "s1", "c2", second=True)
    assert overview(store, repo, capsys)["missing"] == ["waiting for a second sign-off"]
    written = list(store.writes)
    with pytest.raises(Refusal, match=f"ACME-1 belongs to {owner}; a second sign-off comes from someone else"):
        second(store, repo, state, capsys, owner, "Sign off")
    assert store.writes == written
    question = second(store, repo, state, capsys, "teammate-2", "Sign off")
    assert [o["label"] for o in question["options"]] == ["Sign off", "Not yet"]
    [held] = [r for r in store.records("s1") if r.kind == signoff.SECOND]
    assert (held.version, held.data["by"]) == (
        signoff.second_version(signoff.signed(store.records("s1"), "s1")),
        "teammate-2",
    )
    assert signoff.current(store.records("s1"), "s1", "c2", second=True)
    assert overview(store, repo, capsys)["missing"] == []


def test_a_second_sign_off_in_the_persons_own_words_is_not_yet_with_its_reason(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    two_signers(store)
    sign(store, repo, state, capsys)
    second(store, repo, state, capsys, "teammate-2", "The refund path needs a test.")
    [held] = [r for r in store.records("s1") if r.kind == signoff.SECOND]
    assert (held.data["answer"], held.data["note"]) == (signoff.NOT_YET, "The refund path needs a test.")
    assert not signoff.current(store.records("s1"), "s1", "c2", second=True)


def test_the_second_sign_off_chat_block_is_the_reminder(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    two_signers(store)
    sign(store, repo, state, capsys)
    capsys.readouterr()
    Decide(store, runner=Gh(), repo=repo, me=lambda: "teammate-2").context(
        ["second-sign-off", "ACME-1", *TEAM, "--json"]
    )
    shown = json.loads(capsys.readouterr().out)
    assert shown["chat"] == reminded(store, "https://example.test/pull/7")
    assert shown["if_asked_for_more"].startswith("deckhand signoff context ACME-1 --screen 1")


def test_a_second_sign_off_holds_for_the_change_it_asked_for(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    two_signers(store)
    sign(store, repo, state, capsys)
    second(store, repo, state, capsys, "teammate-2", "The refund path needs a test.")
    with pytest.raises(Refusal, match="^ACME-1 waits on its hand, which has your words"):
        Decide(store, runner=Shell(), repo=repo).context(["second-sign-off", "ACME-1", *TEAM, "--json"])


def test_second_signer_screens_from_records(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    (repo / ".worktrees" / BRANCH).rmdir()

    def shown(n: int) -> list[str]:
        capsys.readouterr()
        Signoff(store, Gh(), repo).context(["s1", "--screen", str(n), *TEAM])
        return capsys.readouterr().out.splitlines()

    for n in (1, 2, 3, 4):
        out = shown(n)
        assert out[0] == f"{n} {SCREENS[n - 1]} for ACME-1 at c2"
        assert not any("no worktree" in line or "not this head" in line for line in out)
    assert "checks: passed at this head" in shown(2)
    assert shown(5)[1:] == ["run gh pr diff 7 --repo acme/widgets in a terminal"]


def test_review_names_each_file_s_reason_once(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Diffing(sessions=[{"slug": SLUG}], diff=TWO_HUNKS)
    capsys.readouterr()
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert capsys.readouterr().out.splitlines()[2:] == ["- src/a.py: contract site"]
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "5"])
    assert capsys.readouterr().out.count("- src/a.py: contract site") == 1


def test_every_open_finding_the_hand_left_blocks_sign_off_until_it_is_decided(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    left, doubtful = raw(summary="Left open.", severity="P3"), raw(summary="Unsure.", line=9, confidence=0.2)
    fixed = raw()
    branch_round(store, fixed, left, doubtful)
    ids = [review.finding_id(f, "branch") for f in review.parse_findings(json.dumps([fixed, left, doubtful]))]
    store.put_record("s1", review.accept_record(ids[0], "hash1"))
    plan = versions.held(store.records("s1"), implplan.PURPOSE, "s1")
    plan_left = review.finding_id(plan_round(store, plan.version, raw(summary="Plan left."))[0], "plan")
    missing = overview(store, repo, capsys)["missing"]
    assert missing == [
        *(f"finding {id} waits for the hand" for id in (plan_left, ids[1], ids[2])),
        "the person has not signed off",
    ]
    assert not_ready_options(store, repo, capsys) == [signoff.NOT_YET, signoff.BACK]
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", plan_left], "Decline")
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", ids[1]], "Leave it")
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", ids[2]], "Fix it")
    assert overview(store, repo, capsys)["missing"] == ["the person has not signed off"]


class Logged(Shell):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:3] == ["git", "log", "--oneline"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "c3 third change\nc2 second change\n", "")
        return super().__call__(argv, cwd, stdin)


def test_evidence_names_each_command(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys)
    assert screen(store, repo, capsys, 2)[1:] == ["checks: passed at this head", "no checks are configured"]
    data = {"head": "c2", "passed": True, "command": None, "tail": None, "commands": ["make lint", "make types"]}
    store.put_record("s1", Record("checks", "s1", "c2", "agent:checks", data))
    assert screen(store, repo, capsys, 2)[1:] == ["checks: passed at this head", "ran: make lint", "ran: make types"]


def test_findings_name_each_unreviewed_commit(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    branch_round(store, raw(), n=2, head="c1")
    capsys.readouterr()
    shell = Logged(head="c3")
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "3"])
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("reviewed at c1, not this head")
    assert lines[at + 1 : at + 3] == ["- c3 third change", "- c2 second change"]
    assert shell.ran("git", "log") == [["git", "log", "--oneline", "c1..c3"]]


OTHER_FILE = "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n@@ -1 +1 @@\n-old\n+new\n"


def test_the_tuicr_line_names_hunks_head_and_what_was_left_out(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    capsys.readouterr()
    Signoff(store, Diffing(diff=ONE_HUNK + OTHER_FILE), repo).apply(["s1", "review", *TEAM])
    line = "tuicr shows a review commit of 1 of 2 hunks from head c2; left out: src/b.py"
    assert capsys.readouterr().out.splitlines()[0] == f"done: {line}"
    assert screen(store, repo, capsys, 5)[1] == line
    assert tuicr_held(store).data["total"] == 2 and tuicr_held(store).data["left_out"] == ["src/b.py"]


def test_a_partly_selected_file_is_named_with_its_hunk_count(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    summarize(store, tmp_path, repo, summary(new_here=0), QUEUE_HUNK + "@@ -90 +91 @@\n-old\n+new\n")
    Signoff(store, Diffing(diff=QUEUE_HUNK + "@@ -90 +91 @@\n-old\n+new\n"), repo).apply(["s1", "review", *TEAM])
    line = "tuicr shows a review commit of 1 of 2 hunks from head c2; left out: src/queue.py (1 of 2 hunks)"
    assert screen(store, repo, capsys, 5)[1] == line


def test_findings_say_when_the_unreviewed_commits_cannot_be_read(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    branch_round(store, raw(), n=2, head="c1")
    capsys.readouterr()
    shell = Shell(head="c3")
    real = shell.__call__

    def failing(argv, cwd=None, stdin=None):
        if argv[:2] == ["git", "log"]:
            return subprocess.CompletedProcess(argv, 128, "", "bad revision")
        return real(argv, cwd, stdin)

    Signoff(store, failing, repo).context(["s1", *TEAM, "--screen", "3"])
    assert "the commits since c1 cannot be read here" in capsys.readouterr().out.splitlines()


def test_the_tuicr_line_says_when_nothing_was_left_out(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    Signoff(store, Diffing(), repo).apply(["s1", "review", *TEAM])
    assert (
        screen(store, repo, capsys, 5)[1]
        == "tuicr shows a review commit of 1 of 1 hunks from head c2; nothing left out"
    )


def test_signoff_review_returns_without_polling(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Diffing(sessions=[{"slug": SLUG, "active": True}])
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert shell.ran("tuicr", "review") == []
    with pytest.raises(TypeError):
        Signoff(store, shell, repo, lambda seconds: None)
    with pytest.raises(Refusal, match="unknown argument --watch"):
        Signoff(store, shell, repo).apply(["s1", "review", "--watch", *TEAM])


def test_a_review_commit_built_for_an_older_summary_counts_as_not_built(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    assert "no tuicr review is built" not in gap_text(store)
    summarize(store, tmp_path, repo, summary(2), QUEUE_HUNK)
    assert "no tuicr review is built at c2" in gap_text(store)


def test_a_finding_left_open_in_an_earlier_round_stays_the_persons(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    left = raw(summary="Left open.", severity="P3")
    branch_round(store, raw(), left)
    branch_round(store, n=2)
    plan = versions.held(store.records("s1"), implplan.PURPOSE, "s1")
    plan_left = review.finding_id(plan_round(store, "older", raw(summary="Plan left."))[0], "plan")
    store.put_record("s1", review.round_record("s1", "plan", review.RoundPlan(3, True, ""), plan.version, []))
    missing = "\n".join(overview(store, repo, capsys)["missing"])
    assert f"finding {_id(left)} waits for the hand" in missing
    assert f"finding {plan_left} waits for the hand" in missing
    assert not_ready_options(store, repo, capsys) == [signoff.NOT_YET, signoff.BACK]


OPEN = raw(path="cart.py", line=12, summary="The total skips tax.", fix="Add the tax line.")
UNFIXED = "accepted, not yet fixed: P2 correctness cart.py:12 The total skips tax. Fix: Add the tax line."


def as_hand(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "isolated-config"
    config.mkdir(exist_ok=True)
    (config / "config.toml").write_text(f'[clones]\nwidgets = "{repo}"\n', encoding="utf-8")
    monkeypatch.setenv("DECKHAND_ROLE", "hand")


def with_unfixed(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]) -> FakeStore:
    store = ready(tmp_path, repo, state, capsys)
    branch_round(store, raw(), OPEN, n=2)
    ids = [review.finding_id(found, "branch") for found in review.parse_findings(json.dumps([raw(), OPEN]))]
    for found in ids:
        store.put_record("s1", Record(review.DECISION, found, "hash2", "person:pat", {"answer": review.ACCEPT}))
    branch_round(store, OPEN, n=3, carried=ids)
    return store


def test_signoff_and_merge_contexts_list_unfixed_findings_for_a_hand(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store = with_unfixed(tmp_path, repo, state, capsys)
    assert "unfixed" not in overview(store, repo, capsys)
    Signoff(store, Shell(), repo).context(["s1", *TEAM])
    assert UNFIXED not in capsys.readouterr().out.splitlines()
    as_hand(tmp_path, repo, monkeypatch)
    shown = overview(store, repo, capsys)
    assert [f["summary"] for f in shown["unfixed"]] == ["The total skips tax."]
    Signoff(store, Shell(), repo).context(["s1", *TEAM])
    assert capsys.readouterr().out.splitlines().count(UNFIXED) == 1
    Merge(store, Shell(), repo).context(["s1", *TEAM])
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["ACME-1: the person has not signed off", UNFIXED]


def test_signoff_gaps_name_the_story_ref(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    branch_round(store, raw(changes_delivery=True), raw(severity="P3", summary="Left."), n=2)
    found = signoff.gaps(store.records("s1"), "s1", "c2", "ACME-1")
    assert found
    assert not any("REF" in text for gap in found for text in (gap.hand, gap.person))
    assert any("ACME-1" in gap.hand for gap in found)


def test_the_overview_prints_hand_text_to_a_hand_and_person_text_to_the_person(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store = ready(tmp_path, repo, state, capsys)
    branch_round(store, raw(severity="P3", summary="Left."), n=2)
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM])
    person = capsys.readouterr().out.splitlines()
    as_hand(tmp_path, repo, monkeypatch)
    Signoff(store, Shell(), repo).context(["s1", *TEAM])
    hand = capsys.readouterr().out.splitlines()
    assert person != hand
    assert any("waits for the hand" in line for line in person)
    assert any("settle apply ACME-1 --stage branch" in line for line in hand)
    for lines in (person, hand):
        assert lines[0] == "missing:"
        assert lines.index("missing:") < next(i for i, line in enumerate(lines) if line.startswith("sign-off for"))


def test_a_hand_without_a_change_summary_is_shown_its_shape(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store = signable(tmp_path, repo)
    as_hand(tmp_path, repo, monkeypatch)
    shape = f"- to_check: {SHAPE['to_check']}"
    assert shape in overview(store, repo, capsys)["lines"]
    save_summary(store, tmp_path, repo)
    assert shape not in overview(store, repo, capsys)["lines"]


OPEN_P1 = "the branch review has not stopped clean, a P1 is open"


def signed_then_p1(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]) -> FakeStore:
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys)
    branch_round(store, raw(severity="P1"), n=2)
    return store


def test_a_p1_left_at_the_signed_head_is_named_in_words(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store = signed_then_p1(tmp_path, repo, state, capsys)
    with pytest.raises(Refusal) as refused:
        Merge(store, Gh(), repo, Clock().sleep, Clock()).apply(["s1", *TEAM])
    assert refused.value.rule.startswith(f"ACME-1 has no current sign-off: {OPEN_P1}")
    as_hand(tmp_path, repo, monkeypatch)
    assert signoff.standing(store.records("s1"), "s1", "c2").startswith(f"{OPEN_P1}; fix it")


def test_the_json_overview_names_a_p1_left_at_the_signed_head(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = signed_then_p1(tmp_path, repo, state, capsys)
    assert OPEN_P1 in overview(store, repo, capsys)["missing"]


def test_a_hand_is_told_the_tuicr_review_waits_for_the_person(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    [gap] = [g for g in signoff.gaps(store.records("s1"), "s1", "c2", "ACME-1") if g.id == "tuicr"]
    assert gap.hand == "no tuicr review is built at c2; it waits for the person's tuicr review"
    assert "signoff apply" not in gap.hand


def test_a_sign_off_record_carries_the_repository_and_the_signers_name(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    store.writes.clear()
    sign(store, repo, state, capsys)
    assert without_times(store.writes) == [("put_record", "s1", signoff.KIND, "s1")]
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    assert (held.data["repo"], held.data["name"], held.data["by"]) == ("acme/widgets", "viewer-1", "viewer-1")


class NoRepo(Shell):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(argv, 1, "", "error connecting to api.github.com\n")
        return super().__call__(argv, cwd, stdin)


def test_a_sign_off_gh_cannot_name_still_records_and_is_not_mirrored(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    answer(state, Decide(store, runner=NoRepo(), repo=repo), capsys, ["sign-off", "ACME-1"], signoff.SIGN)
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    assert held.data["answer"] == signoff.SIGN and "repo" not in held.data
    feature = features.current(store, "ACME")
    assert feature is not None
    assert not [a for a in mirror.wanted(feature, "", "viewer-1") if isinstance(a, Attach) and "github.com" in a.url]


WAITING = "waiting for the person to say Done in tuicr"


def in_tuicr(store: FakeStore, shell: Shell, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], choice: str):
    answer(state, Decide(store, runner=shell, repo=repo), capsys, ["tuicr", "ACME-1"], choice)
    return capsys.readouterr().out


def screen_five(store: FakeStore, shell: Shell, repo: Path, capsys: pytest.CaptureFixture[str]) -> dict:
    capsys.readouterr()
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "5", "--json"])
    return json.loads(capsys.readouterr().out)


def reviewing(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], comments: list[dict] | None = None
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Diffing(sessions=[{"slug": SLUG}], comments=[said("p1", "Rename this.")] if comments is None else comments)
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    return store, shell


def test_screen_five_waits_until_tuicr_is_answered_done(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    shown = screen_five(store, shell, repo, capsys)
    assert shown["comments"] == [] and shown["lines"][-1] == WAITING
    assert shell.ran("tuicr", "review", "comments") == []
    assert overview(store, repo, capsys)["screens"]["tuicr"] == "built, waiting for Done"


def test_screen_five_reads_comments_after_done_at_this_head(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    shown = screen_five(store, shell, repo, capsys)
    assert shown["comments"] == [said("p1", "Rename this.")]
    assert shown["lines"][-2:] == ["your comments:", "- src/a.py:1: Rename this."]


def test_a_new_head_waits_again(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    rebuilt = tuicr_held(store).data | {"head": "c3", "sha": "r3"}
    store.put_record("s1", Record(signoff.TUICR, "s1", "c3", "agent:signoff", rebuilt))
    shell.head = "c3"
    shown = screen_five(store, shell, repo, capsys)
    assert shown["comments"] == [] and shown["lines"][-1] == WAITING


def test_later_records_nothing(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    assert in_tuicr(store, shell, repo, state, capsys, "Later").splitlines()[-2:] == [
        "done: answered Later, no tuicr recorded",
        f"say once: {signoff.AGAIN}",
    ]
    assert [r for r in store.records("s1") if r.kind == "tuicr"] == []
    assert screen_five(store, shell, repo, capsys)["lines"][-1] == WAITING


class Rebuilding(Diffing):
    def __init__(self, *shas: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.shas = list(shas)

    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[:2] == ["git", "rev-parse"] and cwd is not None and Path(cwd).name.startswith("deckhand-"):
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, f"{self.shas.pop(0)}\n", "")
        return super().__call__(argv, cwd, stdin)


def test_a_revised_summary_at_the_same_head_waits_for_done_again(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    sessions = [{"slug": f"acme/widgets@acme-1-orders/commits/c1..{sha}"} for sha in ("r1", "r2")]
    shell = Rebuilding("r1", "r2", sessions=sessions, comments=[said("p1", "Rename this.")])
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    shell.argvs.clear()
    summarize(store, tmp_path, repo, summary(where="src/a.py:1"), ONE_HUNK)
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert versions.held(store.records("s1"), signoff.TUICR, "s1").data["sha"] == "r2"
    shown = screen_five(store, shell, repo, capsys)
    assert shown["comments"] == [] and shown["lines"][-1] == WAITING
    assert shell.ran("tuicr", "review", "comments") == []


def test_sign_off_offers_only_not_yet_and_back_until_done_in_tuicr(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    sha = tuicr_held(store).data["sha"]
    assert not_ready_options(store, repo, capsys) == [signoff.NOT_YET, signoff.BACK]
    [gap] = [g for g in signoff.gaps(store.records("s1"), "s1", "c2", "ACME-1") if g.id == "tuicr"]
    assert gap.person == f"the person has not said Done in tuicr on review commit {sha[:12]}"
    assert gap.hand == f"{gap.person}; it waits for the person"
    in_tuicr(store, shell, repo, state, capsys, "Done")
    assert not_ready_options(store, repo, capsys) == [signoff.SIGN, signoff.NOT_YET]


def test_no_selected_hunk_needs_no_done_in_tuicr(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    assert tuicr_held(store).data["sha"] is None
    assert [g for g in signoff.gaps(store.records("s1"), "s1", "c2", "ACME-1") if g.id == "tuicr"] == []


def asked_text(store: FakeStore, shell: Shell, repo: Path, capsys: pytest.CaptureFixture[str], kind: str) -> str:
    capsys.readouterr()
    Decide(store, runner=shell, repo=repo).context([kind, "ACME-1", *TEAM, "--json"])
    shown = json.loads(capsys.readouterr().out)
    return "\n".join([*shown["chat"], shown["tool_input"]["questions"][0]["question"]])


def asked(store: FakeStore, shell: Shell, repo: Path, capsys: pytest.CaptureFixture[str], kind: str) -> dict:
    capsys.readouterr()
    Decide(store, runner=shell, repo=repo).context([kind, "ACME-1", *TEAM, "--json"])
    return json.loads(capsys.readouterr().out)


def reminded(store: FakeStore, url: str = "") -> list[str]:
    feature = features.current(store, "ACME")
    assert feature is not None
    return reminder.chat(store, feature, store.issue("s1"), feature.records["s1"], "c2", url)


def test_the_tuicr_chat_block_is_the_reminder_the_line_then_the_clipboard_note(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    store, shell = reviewing(tmp_path, repo, state, capsys)
    data = tuicr_held(store).data
    terminal.serve(Diffing(), time.time())
    chat = asked(store, shell, repo, capsys, "tuicr")["chat"]
    worktree = shlex.quote(str(repo / ".worktrees" / BRANCH))
    assert chat[-2] == f"Run this in a terminal tab: cd {worktree} && tuicr -r {data['base']}..{data['sha']}"
    assert chat[-1] == "deckhand put the tuicr line for ACME-1 on your clipboard."
    assert chat[:-2] == reminded(store)


def test_review_never_claims_a_copy_and_leaves_the_tuicr_line_to_the_engine(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    store, shell = ready(tmp_path, repo, state, capsys, tuicr=False), Diffing(sessions=[{"slug": SLUG}])
    capsys.readouterr()
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    data = tuicr_held(store).data
    line = f"cd {shlex.quote(str(repo / '.worktrees' / BRANCH))} && tuicr -r {data['base']}..{data['sha']}"
    assert capsys.readouterr().out.splitlines()[1] == f"{ENGINE}: {line}"
    assert shell.ran("pbcopy") == [] and shell.pasteboard == ""
    assert asked(store, shell, repo, capsys, "tuicr")["chat"][-1] == f"Run this in a terminal tab: {line}"
    with LocalState(default_path()) as rows:
        rows.beat(4242, time.time())
    chat = asked(store, shell, repo, capsys, "tuicr")["chat"]
    assert chat[-1] == f"The engine is opening the tuicr line for ACME-1 in a new tab, or copying it: {line}"
    assert not any("clipboard" in said or said.startswith("Run this") for said in chat)
    engine = Diffing()
    terminal.serve(engine, time.time())
    assert engine.pasteboard == line
    assert asked(store, shell, repo, capsys, "tuicr")["chat"][-1] == (
        "deckhand put the tuicr line for ACME-1 on your clipboard."
    )


def test_a_tuicr_tab_the_engine_opened_is_told_once_with_its_line(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    store, shell = ready(tmp_path, repo, state, capsys, tuicr=False), Diffing(sessions=[{"slug": SLUG}])
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    data, worktree = tuicr_held(store).data, repo / ".worktrees" / BRANCH
    engine = Diffing()
    kitty = {"KITTY_LISTEN_ON": "unix:/tmp/kitty-7", "KITTY_WINDOW_ID": "3"}
    terminal.serve(engine, time.time(), kitty)
    terminal.serve(engine, time.time(), kitty)
    opened = [argv for argv in engine.ran("kitten")]
    assert len(opened) == 1 and opened[0][-3:] == ["tuicr", "-r", f"{data['base']}..{data['sha']}"]
    assert opened[0][opened[0].index("--cwd") + 1] == str(worktree)
    line = f"cd {shlex.quote(str(worktree))} && tuicr -r {data['base']}..{data['sha']}"
    chat = asked(store, shell, repo, capsys, "tuicr")["chat"]
    assert chat[-1] == f"deckhand opened the tuicr line for ACME-1 in a new tab: {line}"
    assert not any(said.startswith("Run this") for said in chat)


def test_a_sign_off_with_no_hunk_to_review_carries_the_reminder_and_its_link(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    chat = asked(store, Gh(), repo, capsys, "sign-off")["chat"]
    assert chat == reminded(store, "https://example.test/pull/7")
    assert chat[-1] == "Pull request: https://example.test/pull/7"


def test_done_with_nothing_names_the_sign_off_question(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    assert (
        in_tuicr(store, shell, repo, state, capsys, "Done").splitlines()[-1] == "next: decide context sign-off ACME-1"
    )
    assert asked(store, shell, repo, capsys, "sign-off")["chat"] == ["tuicr and chat left nothing to change in ACME-1."]
    assert [r for r in store.records("s1") if r.kind == signoff.KIND] == []


def held_for_hand(store: FakeStore) -> Record:
    [record] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    return record


NEXT = "next: decide context sign-off ACME-1"
HELD = talk.HEARD.format(key="ACME-1")


def test_done_with_tuicr_comments_holds_sign_off_for_the_hand(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    review_wide = {"id": "p2", "content": "Use a matrix job"}
    store, shell = reviewing(tmp_path, repo, state, capsys, [review_wide, said("p1", "Rename this.")])
    assert in_tuicr(store, shell, repo, state, capsys, "Done").splitlines().count(HELD) == 1
    record = held_for_hand(store)
    assert record.data["answer"] == "Not yet" and record.data["note"] == "Use a matrix job\nsrc/a.py:1: Rename this."
    assert record.version == signoff.version_at(store.records("s1"), "s1", "c2")
    assert record.author == "person:sess" and record.data["by"] == "viewer-1"


def handed_back(store: FakeStore) -> None:
    store.put_record("s1", signoff.change_ended("s1", held_for_hand(store), "c2"))


def test_a_second_done_never_sends_comments_the_hand_already_has(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    handed_back(store)
    assert in_tuicr(store, shell, repo, state, capsys, "Done").splitlines()[-1] == NEXT
    assert signoff.lifted(store.records("s1"), held_for_hand(store))


def test_a_second_done_sends_the_new_comments_with_those_still_unanswered(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    handed_back(store)
    shell.comments = [said("p1", "Rename this."), said("p2", "Thanks, keep it.")]
    assert in_tuicr(store, shell, repo, state, capsys, "Done").splitlines().count(HELD) == 1
    assert held_for_hand(store).data["note"] == "src/a.py:1: Rename this.\nsrc/a.py:1: Thanks, keep it."


def test_a_not_yet_with_words_keeps_the_comments_still_unanswered(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    handed_back(store)
    answer(state, Decide(store, runner=shell, repo=repo), capsys, ["sign-off", "ACME-1"], "Add a test.")
    assert contents(store) == ["Why this name?", "Rename it.", "Add a test."]


def test_a_comment_added_while_the_sign_off_is_open_stops_it_before_any_write(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    shell.comments = [said("p9", "This leaks the token.")]
    before, decide = list(store.writes), Decide(store, runner=shell, repo=repo)
    with pytest.raises(Refusal, match="nothing is signed; next: decide context tuicr ACME-1$"):
        answer(state, decide, capsys, ["sign-off", "ACME-1"], "Sign off")
    assert store.writes == before
    in_tuicr(store, shell, repo, state, capsys, "Done")
    assert contents(store) == ["This leaks the token."]
    replied(tmp_path, store, repo, ["It no longer does."])
    handed_back(store)
    answer(state, decide, capsys, ["sign-off", "ACME-1"], "Sign off")
    assert signoff.current(store.records("s1"), "s1", "c2")


def test_a_sign_off_refused_over_an_unread_comment_is_never_recorded_by_its_old_dialog(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    shell.comments = [said("p9", "This leaks the token.")]
    decide = Decide(store, runner=shell, repo=repo)
    shown = asked(store, shell, repo, capsys, "sign-off")
    question = shown["tool_input"]["questions"][0]
    picked = {"questions": [question], "answers": {question["question"]: "Sign off"}}
    answers.bind("toolu_old", shown["nonce"], state)
    answers.record({"session_id": "sess", "tool_use_id": "toolu_old", "tool_response": picked}, state)
    with pytest.raises(Refusal, match="nothing is signed"):
        decide.apply([shown["nonce"], *TEAM])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    before = list(store.writes)
    with pytest.raises(Refusal, match="pending"):
        decide.apply([shown["nonce"], *TEAM])
    assert store.writes == before


def test_an_edited_comment_is_sent_again(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    handed_back(store)
    shell.comments = [said("p1", "Rename this to total.")]
    assert in_tuicr(store, shell, repo, state, capsys, "Done").splitlines().count(HELD) == 1
    assert held_for_hand(store).data["note"] == "src/a.py:1: Rename this to total."


QUESTIONS = [said("p1", "Why this name?"), {"id": "p2", "location": "src/a.py:1", "content": "Rename it."}]


def replied(tmp_path: Path, store: FakeStore, repo: Path, answers: list[str]) -> None:
    ids = [item["id"] for item in talk.items(held_for_hand(store))]
    (tmp_path / "reply.json").write_text(json.dumps(dict(zip(ids, answers, strict=False))))
    Ask(store, Shell(), repo).apply(["ACME-1", "--reply", "--file", str(tmp_path / "reply.json"), *TEAM])


def conversation(store: FakeStore, repo: Path, capsys: pytest.CaptureFixture[str], head: str = "c2") -> list[str]:
    capsys.readouterr()
    shell = Shell()
    shell.head = head
    Signoff(store, shell, repo).context(["s1", *TEAM])
    lines = capsys.readouterr().out.splitlines()
    return lines[: lines.index("missing:")]


def follows_up(monkeypatch: pytest.MonkeyPatch, store: FakeStore, repo: Path, words: str) -> None:
    monkeypatch.setattr(chats, "typed_since", lambda ref: (words, "sess"))
    Signoff(store, Shell(), repo).apply(["s1", "reply", *TEAM])


class Coding(Diffing):
    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[:2] == ["git", "show"] and origin.answer(argv, cwd) is None:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "total = 0\nfor n in found:\n\ttotal += n\n", "")
        return super().__call__(argv, cwd, stdin)


CODE = ["    > 1 total = 0", "      2 for n in found:"]


def test_a_question_becomes_a_conversation_that_ends_at_the_sign_off_question(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Coding(sessions=[{"slug": SLUG}], comments=[said("p1", "Why this name?")])
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    sha = tuicr_held(store).data["sha"]
    told = in_tuicr(store, shell, repo, state, capsys, "Done").splitlines()
    assert told[-4:] == [HELD, "You: src/a.py:1: Why this name?", *CODE]
    assert [argv for argv in shell.ran("git", "show") if argv[-1] == f"{sha}:src/a.py"]
    assert conversation(store, repo, capsys) == []
    replied(tmp_path, store, repo, ["It names the running total."])
    handed_back(store)
    assert conversation(store, repo, capsys) == [
        "ACME-1's hand answered you:",
        "You: src/a.py:1: Why this name?",
        *CODE,
        "Hand: It names the running total.",
    ]

    follows_up(monkeypatch, store, repo, "Then why not subtotal?")
    assert signoff.held_for_change(signoff.signed(store.records("s1"), "s1"), "c2", store.records("s1"))
    replied(tmp_path, store, repo, ["Subtotal is the sum before tax."])
    handed_back(store)
    assert conversation(store, repo, capsys) == [
        "ACME-1's hand answered you:",
        "You: Then why not subtotal?",
        "Hand: Subtotal is the sum before tax.",
    ]

    terminal.serve(Diffing(), time.time())
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert capsys.readouterr().out == f"done: tuicr is finished at this head; {NEXT}\n"
    engine = Diffing()
    terminal.serve(engine, time.time())
    assert engine.argvs == []
    assert tuicr_held(store).data["sha"] == sha
    shown = asked(store, shell, repo, capsys, "sign-off")
    assert shown["tool_input"]["questions"][0]["options"][0]["label"] == "Sign off"
    assert shown["chat"] == conversation(store, repo, capsys)


def test_a_reply_before_the_hand_answered_keeps_the_comments_it_still_owes(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    follows_up(monkeypatch, store, repo, "And bump the version.")
    left = [i["content"] for i in talk.items(signoff.signed(store.records("s1"), "s1"))]
    assert left == ["Why this name?", "Rename it.", "And bump the version."]


def contents(store: FakeStore) -> list[str]:
    return [i["content"] for i in talk.items(held_for_hand(store))]


def test_a_reply_after_the_hand_stopped_without_answering_keeps_the_comments_it_owes(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    handed_back(store)
    follows_up(monkeypatch, store, repo, "Please answer.")
    assert contents(store) == ["Why this name?", "Rename it.", "Please answer."]


def test_a_reply_before_the_hand_stopped_first_shows_the_answers_it_replaces(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    replied(tmp_path, store, repo, ["The running total.", "Renamed."])
    capsys.readouterr()
    follows_up(monkeypatch, store, repo, "Also a test.")
    assert capsys.readouterr().out.splitlines() == [
        "ACME-1's hand answered you:",
        "You: src/a.py:1: Why this name?",
        "Hand: The running total.",
        "You: src/a.py:1: Rename it.",
        "Hand: Renamed.",
        HELD,
        "You: Also a test.",
    ]
    assert contents(store) == ["Also a test."]


def test_a_reply_after_the_hand_stopped_does_not_repeat_the_answers_already_shown(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("DECKHAND_ROLE", "captain")
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    replied(tmp_path, store, repo, ["The running total.", "Renamed."])
    handed_back(store)
    assert conversation(store, repo, capsys)[0] == "ACME-1's hand answered you:"
    follows_up(monkeypatch, store, repo, "Also a test.")
    assert capsys.readouterr().out.splitlines() == [HELD, "You: Also a test."]


def test_a_comment_added_after_done_is_asked_about_before_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    replied(tmp_path, store, repo, ["The running total.", "Renamed."])
    handed_back(store)
    terminal.serve(Diffing(), time.time())
    shell.comments = [*QUESTIONS, said("p9", "This leaks the token.")]
    capsys.readouterr()
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert capsys.readouterr().out == (
        "done: tuicr holds comments the hand does not have yet; next: decide context tuicr ACME-1\n"
    )
    engine = Diffing()
    terminal.serve(engine, time.time())
    assert engine.argvs == []
    in_tuicr(store, shell, repo, state, capsys, "Done")
    assert contents(store) == ["This leaks the token."]


def test_comments_that_cannot_be_read_after_done_never_pass_as_none(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    shell.broken = "fails"
    with pytest.raises(Refusal, match="the tuicr comments on ACME-1 cannot be read"):
        Signoff(store, shell, repo).apply(["s1", "review", *TEAM])


def test_chat_words_are_not_offered_at_sign_off_after_a_conversation(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    replied(tmp_path, store, repo, ["The running total.", "Renamed."])
    handed_back(store)
    monkeypatch.setattr(chats, "offered", lambda kind, ref: "no, go on")
    shown = asked(store, shell, repo, capsys, "sign-off")
    assert "no, go on" not in json.dumps(shown)
    assert decisions.load_pending(shown["nonce"], state).words == ""


def test_a_reply_never_signs_off_and_is_refused_once_signed(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    store = ready(tmp_path, repo, state, capsys)
    follows_up(monkeypatch, store, repo, "Sign off")
    assert signoff.signed(store.records("s1"), "s1").data["answer"] == signoff.NOT_YET
    handed_back(store)
    sign(store, repo, state, capsys)
    before = list(store.writes)
    with pytest.raises(Refusal, match="^ACME-1 is signed off"):
        follows_up(monkeypatch, store, repo, "One more thing")
    assert store.writes == before


@pytest.mark.parametrize(("words", "role", "match"), [("", "captain", "typed nothing new"), ("Why?", "hand", "a hand")])
def test_a_reply_with_no_words_or_from_a_hand_writes_nothing(
    tmp_path: Path,
    repo: Path,
    state: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    words: str,
    role: str,
    match: str,
):
    store = ready(tmp_path, repo, state, capsys)
    before = list(store.writes)
    monkeypatch.setenv("DECKHAND_ROLE", role)
    with pytest.raises(Refusal, match=match):
        follows_up(monkeypatch, store, repo, words)
    assert store.writes == before


def test_a_hand_that_stops_without_answering_is_shown_as_unanswered(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    handed_back(store)
    assert conversation(store, repo, capsys) == [
        "ACME-1's hand has not answered you yet:",
        "You: src/a.py:1: Why this name?",
        "You: src/a.py:1: Rename it.",
    ]


def test_a_reply_that_leaves_a_comment_unanswered_is_refused_and_writes_nothing(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    before = list(store.writes)
    with pytest.raises(Refusal, match="answer every item"):
        replied(tmp_path, store, repo, ["It names the running total."])
    assert store.writes == before


def test_a_reply_with_no_change_request_waiting_is_refused(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    (tmp_path / "reply.json").write_text(json.dumps({"x": "y"}))
    with pytest.raises(Refusal, match="no comment from the person waits"):
        Ask(store, Shell(), repo).apply(["ACME-1", "--reply", "--file", str(tmp_path / "reply.json"), *TEAM])


def test_a_question_is_refused_while_the_hand_owes_the_person_plain_answers(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    question = {"question": "Keep both as they are?", "options": ["Keep", "Merge"], "why": "Both work."}
    (tmp_path / "question.json").write_text(json.dumps(question))
    before = list(store.writes)
    with pytest.raises(Refusal, match="--reply"):
        Ask(store, Shell(), repo).apply(["ACME-1", "--file", str(tmp_path / "question.json"), *TEAM])
    assert store.writes == before


def test_ask_context_lists_the_items_a_reply_owes(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    capsys.readouterr()
    Ask(store, Shell(), repo).context(["ACME-1", *TEAM, "--json"])
    listed = json.loads(capsys.readouterr().out)["reply"]
    assert [i["content"] for i in listed] == ["Why this name?", "Rename it."]
    assert [i["id"] for i in listed] == [i["id"] for i in talk.items(held_for_hand(store))]


def test_a_reply_to_a_change_that_already_ended_is_refused(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, QUESTIONS)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    handed_back(store)
    before = list(store.writes)
    with pytest.raises(Refusal, match="no comment from the person waits"):
        replied(tmp_path, store, repo, ["It names the running total.", "Renamed it to total."])
    assert store.writes == before


def moved_on(store: FakeStore, tmp_path: Path, repo: Path) -> Diffing:
    shell = Diffing(diff=QUEUE_HUNK)
    shell.head = "c3"
    checked(store, "c3")
    branch_round(store, n=2, head="c3")
    (tmp_path / "moved.json").write_text(json.dumps(summary(1)))
    Signoff(store, shell, repo).apply(["s1", "summary", "--summary", str(tmp_path / "moved.json"), *TEAM])
    built(store, "c3")
    return shell


def test_a_head_moved_with_no_answer_is_told_at_sign_off_and_still_owed(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    sign(store, repo, state, capsys, "Why does tax come first?")
    moved_on(store, tmp_path, repo)
    assert conversation(store, repo, capsys, "c3") == [
        "ACME-1's hand has not answered you yet:",
        "You: Why does tax come first?",
    ]
    question = {"question": "Keep both as they are?", "options": ["Keep", "Merge"], "why": "Both work."}
    (tmp_path / "question.json").write_text(json.dumps(question))
    before = list(store.writes)
    with pytest.raises(Refusal, match="--reply"):
        Ask(store, Shell(), repo).apply(["ACME-1", "--file", str(tmp_path / "question.json"), *TEAM])
    assert store.writes == before
    replied(tmp_path, store, repo, ["Tax changes the total the discount reads."])
    assert conversation(store, repo, capsys, "c3") == [
        "ACME-1's hand answered you:",
        "You: Why does tax come first?",
        "Hand: Tax changes the total the discount reads.",
    ]


def chat_words(monkeypatch: pytest.MonkeyPatch, words: str = "Use a matrix job") -> None:
    monkeypatch.setattr(
        chats, "offered", lambda kind, ref: words if (kind, ref) == (signoff.IN_TUICR, "ACME-1") else ""
    )


def test_tuicr_with_chat_words_offers_them_as_their_own_option(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    chat_words(monkeypatch, "Use a matrix job for every supported Python version and drop the old runner entirely")
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    options = asked(store, shell, repo, capsys, "tuicr")["tool_input"]["questions"][0]["options"]
    assert [o["label"] for o in options] == ["Done", "Send my words", "Later"]
    assert options[0]["description"] == "your tuicr comments are read now; what you said in chat is not sent"
    assert options[1]["description"] == (
        'sends "Use a matrix job for every supported Python version and drop the old runner entirely"'
        " with your tuicr comments"
    )


def test_done_with_chat_words_sends_nothing_but_the_tuicr_comments(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    chat_words(monkeypatch)
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    assert in_tuicr(store, shell, repo, state, capsys, "Done").splitlines()[-1] == NEXT
    assert [r for r in store.records("s1") if r.kind == signoff.KIND] == []
    assert signoff.done_in_tuicr(store.records("s1"), "s1", tuicr_held(store).data["sha"])


def test_the_chat_words_option_holds_sign_off_for_the_hand(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    chat_words(monkeypatch)
    store, shell = reviewing(tmp_path, repo, state, capsys)
    assert in_tuicr(store, shell, repo, state, capsys, "Send my words").splitlines().count(HELD) == 1
    assert held_for_hand(store).data["note"] == "Use a matrix job\nsrc/a.py:1: Rename this."
    assert signoff.done_in_tuicr(store.records("s1"), "s1", tuicr_held(store).data["sha"])


def test_seeded_reasons_are_not_the_persons_comments(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [said("seed1", "contract site")])
    assert (
        in_tuicr(store, shell, repo, state, capsys, "Done").splitlines()[-1] == "next: decide context sign-off ACME-1"
    )
    assert [r for r in store.records("s1") if r.kind == signoff.KIND] == []


def test_a_done_whose_comments_cannot_be_read_records_nothing(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    shell.broken = "fails"
    before = list(store.writes)
    with pytest.raises(Refusal, match="the tuicr comments on ACME-1 cannot be read"):
        in_tuicr(store, shell, repo, state, capsys, "Done")
    assert store.writes == before


def test_sign_off_is_refused_on_a_head_older_than_an_open_change_request(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    with pytest.raises(
        Refusal, match="^ACME-1 waits on its hand, which has your words; sign-off is asked again when it stops$"
    ):
        asked(store, shell, repo, capsys, "sign-off")
    held = talk.asked(store.records("s1"), "s1")
    assert held is not None
    store.put_record("s1", talk.reply_record("s1", held, {i["id"]: "Renamed." for i in talk.items(held)}))
    with pytest.raises(Refusal, match="^ACME-1's hand answered you and is still at work; sign-off is asked again"):
        asked(store, shell, repo, capsys, "sign-off")


def test_sign_off_is_asked_again_at_the_new_head(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Done")
    shell.head, shell.comments = "c3", []
    checked(store, "c3")
    branch_round(store, n=2, head="c3")
    (tmp_path / "change.json").write_text(json.dumps(summary(where="src/a.py:1")))
    Signoff(store, shell, repo).apply(["s1", "summary", "--summary", str(tmp_path / "change.json"), *TEAM])
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert "next: decide context sign-off ACME-1" in in_tuicr(store, shell, repo, state, capsys, "Done")
    assert asked(store, shell, repo, capsys, "sign-off")["chat"] == ["tuicr and chat left nothing to change in ACME-1."]


def test_the_tuicr_question_before_the_review_commit_is_built_refuses_and_writes_nothing(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    before = list(store.writes)
    with pytest.raises(Refusal, match="no tuicr review is built at c2"):
        Decide(store, runner=Diffing(), repo=repo).context(["tuicr", "ACME-1", *TEAM, "--json"])
    assert store.writes == before
    assert not (answers.state_dir() / decisions.PENDING).exists()


BLANK_SOURCE = "".join(f"line {n}\n" if n != 11 else "\n" for n in range(1, 31))


class Blank(Diffing):
    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[:2] == ["git", "show"] and origin.answer(argv, cwd) is None:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, BLANK_SOURCE, "")
        return super().__call__(argv, cwd, stdin)


def copy_safe(text: str) -> bool:
    return all(line == line.rstrip() and line.isprintable() for line in text.splitlines())


def test_a_to_check_entry_beside_a_blank_line_is_copy_safe_and_round_trips(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys, tuicr=False)
    shell = Blank()
    Signoff(store, shell, repo).apply(["s1", "review", *TEAM])
    assert copy_safe(asked_text(store, shell, repo, capsys, "tuicr"))
    in_tuicr(store, shell, repo, state, capsys, "Done")
    assert signoff.done_in_tuicr(store.records("s1"), "s1", tuicr_held(store).data["sha"])


def test_a_failed_check_tail_is_copy_safe_and_the_sign_off_round_trips(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    tail = "FAILED test_orders\r\n\x1b[31mAssertionError\x1b[0m:\tboom  \n\n"
    failed = {"head": "c2", "passed": False, "command": "uv run pytest", "tail": tail}
    store.put_record("s1", Record("checks", "s1", "c2", "agent:checks", failed))
    text = asked_text(store, Shell(), repo, capsys, "sign-off")
    assert copy_safe(text) and "checks: uv run pytest failed" in text and "AssertionError" in text
    assert text.splitlines()[0].startswith("ACME-1 is not ready for sign-off: ")
    sign(store, repo, state, capsys, signoff.NOT_YET)
    assert [r for r in store.records("s1") if r.kind == signoff.KIND]


def test_a_sign_off_carries_the_tenure_of_the_claim(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    me = store.viewer()["id"]
    claims.claim(store, store.issue("s1"), me, me, "acme-1-orders", "story", 3)
    sign(store, repo, state, capsys)
    [held] = [r for r in store.records("s1") if r.kind == signoff.KIND]
    assert held.data[claims.TENURE] == 3
    assert signoff.current(signoff.by_owner(store.records("s1"), me), "s1", "c2")


def test_a_change_summary_carries_the_tenure_of_the_claim(tmp_path: Path, repo: Path):
    store = signable(tmp_path, repo)
    me = store.viewer()["id"]
    claims.claim(store, store.issue("s1"), me, me, "acme-1-orders", "story", 5)
    save_summary(store, tmp_path, repo)
    [held] = [r for r in store.records("s1") if r.kind == signoff.SUMMARY]
    assert held.data[claims.TENURE] == 5


def test_what_to_check_names_a_crossing_that_checks_left_without_a_contract_test(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    line = "no contract test between gadgets and widgets; widgets declares no [contract] table"
    data = {"head": "c2", "passed": True, "untested": [line]}
    store.put_record("s1", Record("checks", "s1", "c2", "agent:checks", data))
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM, "--screen", "4"])
    assert line in capsys.readouterr().out.splitlines()


class Unreadable(Showing):
    def __call__(self, argv, cwd=None, stdin=None):
        if argv[:5] == [*QUOTED, "diff", "--name-only"]:
            return subprocess.CompletedProcess(argv, 128, "", "fatal: bad revision\n")
        return super().__call__(argv, cwd, stdin)


def test_what_to_check_names_an_untested_crossing_when_the_changed_files_cannot_be_read(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    line = "no contract test between gadgets and widgets; widgets declares no [contract] table"
    store.put_record(
        "s1", Record("checks", "s1", "c2", "agent:checks", {"head": "c2", "passed": True, "untested": [line]})
    )
    capsys.readouterr()
    Signoff(store, Unreadable(), repo).context(["s1", *TEAM, "--screen", "4"])
    shown = capsys.readouterr().out.splitlines()
    assert "the changed files cannot be read at c2" in shown and line in shown


class SevenCommits(Diffing):
    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[:2] == ["git", "log"]:
            self.argvs.append(argv)
            return subprocess.CompletedProcess(argv, 0, "".join(f"9a8b7c{n} fix: part {n}\n" for n in range(7)), "")
        return super().__call__(argv, cwd, stdin)


def looked_again(store: FakeStore, shell: Diffing, tmp_path: Path, repo: Path, capsys) -> dict:
    moved = moved_on(store, tmp_path, repo)
    log = SevenCommits(diff=moved.diff)
    log.head = "c3"
    held = tuicr_held(store)
    store.put_record("s1", replace(held, data=held.data | {"sha": "r3"}))
    return asked(store, log, repo, capsys, "tuicr")


def on_screen(shown: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> list[str]:
    from tests.test_hook import run

    ask = {"tool_name": "AskUserQuestion", "tool_use_id": "toolu_1", "tool_input": shown["tool_input"]}
    assert run(monkeypatch, ["ask"], ask) == 0
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    return output["updatedInput"]["questions"][0]["question"].splitlines()


def test_the_tuicr_dialog_itself_shows_what_changed_and_the_command_at_every_look(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    chat_words(monkeypatch)
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    first = on_screen(asked(store, shell, repo, capsys, "tuicr"), monkeypatch, capsys)
    in_tuicr(store, shell, repo, state, capsys, "Send my words")
    again = on_screen(asked(store, shell, repo, capsys, "tuicr"), monkeypatch, capsys)
    moved = on_screen(looked_again(store, shell, tmp_path, repo, capsys), monkeypatch, capsys)
    assert again[1] == seen.SAME
    assert "Changed since you last looked, at c2:" in moved and "You asked: Use a matrix job" in moved
    for screen in (first, again, moved):
        assert any(line.startswith("Run this in a terminal tab: cd ") for line in screen)
        assert screen[-2:] == ["", "Finished reviewing ACME-1 in tuicr?"]


def test_the_command_for_the_whole_account_goes_to_the_captain_and_never_into_the_dialog(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    first = asked(store, shell, repo, capsys, "tuicr")
    in_tuicr(store, shell, repo, state, capsys, "Done")
    for shown in (first, asked(store, shell, repo, capsys, "tuicr")):
        assert shown["if_asked_for_more"].startswith("deckhand signoff context ACME-1 --screen 1")
        assert not any("deckhand signoff" in line for line in shown["chat"])


def test_what_goes_to_the_hand_is_told_with_where_the_answer_comes_back(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [said("p1", "Why this order?")])
    out = in_tuicr(store, shell, repo, state, capsys, "Done").splitlines()
    [at] = [n for n, line in enumerate(out) if line.startswith("What you wrote went to ACME-1's hand")]
    assert "its answers come back here in chat" in out[at]
    assert out[at + 1] == "You: src/a.py:1: Why this order?"


def test_a_new_head_shows_only_what_changed_once_the_person_answered_the_reminder(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    in_tuicr(store, shell, repo, state, capsys, "Done")
    again = asked(store, shell, repo, capsys, "tuicr")["chat"]
    assert again[1] == seen.SAME and reminder.FULL in again
    chat = looked_again(store, shell, tmp_path, repo, capsys)["chat"]
    assert chat[1:8] == [
        "Changed since you last looked, at c2:",
        *(f"- 9a8b7c{n} fix: part {n}" for n in range(5)),
        "and 2 more commits",
    ]
    assert not any(line.startswith("What it does") for line in chat)


def test_a_reminder_nobody_answered_is_shown_in_full_again(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    asked(store, shell, repo, capsys, "tuicr")
    assert any(line.startswith("What it does") for line in looked_again(store, shell, tmp_path, repo, capsys)["chat"])


def test_a_reminder_put_off_with_later_is_shown_in_full_again(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    first = asked(store, shell, repo, capsys, "tuicr")["chat"]
    in_tuicr(store, shell, repo, state, capsys, "Later")
    assert asked(store, shell, repo, capsys, "tuicr")["chat"] == first


def test_a_not_ready_answer_never_counts_as_a_look_at_the_story(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    store.put_record("s1", Record("checks", "s1", "c2", "agent:checks", {"head": "c2", "passed": False}))
    sign(store, repo, state, capsys, "Back")
    checked(store, "c2")
    assert any(line.startswith("What it does") for line in asked(store, Shell(), repo, capsys, "sign-off")["chat"])


def test_a_second_look_says_why_the_head_moved(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    chat_words(monkeypatch)
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    in_tuicr(store, shell, repo, state, capsys, "Send my words")
    assert "You asked: Use a matrix job" in looked_again(store, shell, tmp_path, repo, capsys)["chat"]


def test_an_answer_since_the_last_look_counts_as_a_change_even_at_the_same_head(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    chat_words(monkeypatch)
    store, shell = reviewing(tmp_path, repo, state, capsys, [])
    in_tuicr(store, shell, repo, state, capsys, "Send my words")
    assert asked(store, shell, repo, capsys, "tuicr")["chat"][1] == seen.SAME
    held = talk.asked(store.records("s1"), "s1")
    assert held is not None
    store.put_record("s1", talk.reply_record("s1", held, {i["id"]: "It is one now." for i in talk.items(held)}))
    answered = "You asked: Use a matrix job. Its hand answered: It is one now."
    chat = asked(store, shell, repo, capsys, "tuicr")["chat"]
    assert chat[1:3] == ["Changed since you last looked, at c2:", answered]
    in_tuicr(store, shell, repo, state, capsys, "Later")
    assert asked(store, shell, repo, capsys, "tuicr")["chat"] == chat
    in_tuicr(store, shell, repo, state, capsys, "Done")
    chat = asked(store, shell, repo, capsys, "tuicr")["chat"]
    assert chat[1] == seen.SAME and answered not in chat


def test_the_screens_hold_what_the_reminder_cut(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready(tmp_path, repo, state, capsys)
    items = [{"item": "Which files?", "draft": "The named ones. No others."}]
    store.put_record("s1", Record("stub", "orders", "1", versions.MAP_AUTHOR, {"decisions": items}))
    capsys.readouterr()
    Signoff(store, Shell(), repo).context(["s1", *TEAM, "--screen", "1"])
    assert "- Which files: The named ones. No others." in capsys.readouterr().out.splitlines()


class BypassOn(Diffing):
    def __call__(self, argv, cwd=None, stdin=None, timeout=None):
        if argv[:5] == [*QUOTED, "diff", "--name-only"]:
            return subprocess.CompletedProcess(argv, 0, f"{FILE}\n", "")
        if argv[:4] == [*QUOTED, "ls-tree"]:
            return subprocess.CompletedProcess(argv, 0, f"{FILE}\n" if argv[-1] == "c2" else "", "")
        if argv == ["git", "show", f"c2:{FILE}"]:
            return subprocess.CompletedProcess(argv, 0, "admin_merge = true\n", "")
        return super().__call__(argv, cwd, stdin, timeout)


def test_a_long_tuicr_dialog_keeps_the_command_and_the_bypass_and_hands_the_cut_lines_to_the_captain(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    chat_words(monkeypatch, "one thing\nanother thing\na third thing")
    does = [f"- intent {n}: " + "x" * 150 for n in range(20)]
    monkeypatch.setattr(reminder, "_account", lambda *_: does)
    store, _ = reviewing(tmp_path, repo, state, capsys, [])
    shell = BypassOn(sessions=[{"slug": SLUG}])
    capsys.readouterr()
    Decide(store, runner=shell, repo=repo).context(["tuicr", "ACME-1", *TEAM])
    printed = capsys.readouterr().out
    nonce, _, dialog = printed.partition("nonce: ")[2].partition("\n")
    seen_by_person = on_screen({"tool_input": json.loads(dialog)}, monkeypatch, capsys)
    assert any(line.startswith("Run this in a terminal tab: cd ") for line in seen_by_person)
    assert bypass.ON in seen_by_person and does[0] in seen_by_person and does[-1] not in seen_by_person
    said = printed.partition("nonce: ")[0].splitlines()
    to_say = said[said.index(CUT) + 1 :]
    assert {does[-1], "You said in chat:", "a third thing"} <= set(to_say) and does[0] not in to_say
    whole = state / "pending" / f"{nonce}.txt"
    assert whole.exists()
    in_tuicr(store, shell, repo, state, capsys, "Done")
    assert not whole.exists()
    with LocalState(default_path()) as rows:
        held = rows.get(f"{seen.KEY}s1")["lines"]
    assert does[0] in held and does[-1] not in held


def test_a_story_that_turns_on_the_bypass_is_named_before_tuicr_and_at_sign_off(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store, _ = reviewing(tmp_path, repo, state, capsys, [])
    shell = BypassOn(sessions=[{"slug": SLUG}])
    assert asked(store, shell, repo, capsys, "tuicr")["chat"][-1] == bypass.ON
    in_tuicr(store, shell, repo, state, capsys, "Done")
    assert asked(store, shell, repo, capsys, "sign-off")["chat"][-1] == bypass.ON
    Signoff(store, shell, repo).context(["s1", *TEAM, "--screen", "4"])
    assert bypass.ON in capsys.readouterr().out.splitlines()
