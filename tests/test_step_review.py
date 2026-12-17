from __future__ import annotations

import io
import json
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from deckhand import (
    answers,
    approval,
    asks,
    claims,
    features,
    implplan,
    planning,
    review,
    review_gaps,
    versions,
    wording,
)
from deckhand.features import FEATURE_LABEL
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.steps.build import WORKTREE
from deckhand.steps.decide import Decide
from deckhand.steps.implplan import ImplPlan
from deckhand.steps.review import FeatureReview, Review
from deckhand.store.fake import FakeStore
from deckhand.store.local import default_path
from deckhand.store.state import LocalState
from tests import origin
from tests.test_clock import started
from tests.test_feature_approval import (
    P1,
    approve_everything,
    approved,
    decided,
    load,
    mapped,
    ready_with_an_algorithm_story,
    reapprove,
    setup,
)
from tests.test_implplan import BASE, Git, manifest, repo
from tests.times import without_times

__all__ = ["repo"]

TEAM = ["--team-key", "ACME"]
PLAN = "# Plan\n\n- [ ] queue the order\n"


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


SETTLED = {
    "answer": "Accept",
    "plannable": False,
    "product_choice": False,
    "title": "A step contradicts a criterion",
    "reason": "cheap",
}
CHOICE = SETTLED | {"product_choice": True}


def raw(**over: object) -> dict:
    item = {
        "lens": "correctness",
        "severity": "P2",
        "path": "plan.md",
        "line": 3,
        "summary": "A step contradicts a criterion.",
        "fix": "Reorder the steps.",
        "evidence": "plan.md:3 with an empty cart",
        "confidence": 0.9,
    }
    found = item | over
    if found.get("same_as") is None and "settle" not in found:
        found["settle"] = SETTLED
    return found


def worktree(store: FakeStore, repo: Path, story: str = "s1") -> Path:
    store.put_record(story, Record(WORKTREE, story, "acme-1-queue", "agent:build", {"branch": "acme-1-queue"}))
    path = repo / ".worktrees" / "acme-1-queue"
    path.mkdir(parents=True, exist_ok=True)
    return path


def checked(store: FakeStore, head: str, story: str = "s1") -> None:
    store.put_record(story, Record("checks", story, head, "agent:checks", {"head": head, "passed": True}))


def finding_id(item: dict, stage: str = "plan") -> str:
    return review.finding_id(review.parse_findings(json.dumps([item]))[0], stage)


def submit(store: FakeStore, tmp_path: Path, repo: Path, text: str = PLAN) -> None:
    plan, found = tmp_path / "plan.md", tmp_path / "manifest.json"
    plan.write_text(text)
    found.write_text(json.dumps(manifest()))
    ImplPlan(store, Git(BASE), repo).apply(["s1", *TEAM, "--plan", str(plan), "--manifest", str(found)])


def planned(tmp_path: Path, repo: Path) -> FakeStore:
    store = setup()
    approve_everything(store)
    submit(store, tmp_path, repo)
    return store


def findings_file(tmp_path: Path, *items: dict) -> str:
    path = tmp_path / "findings.json"
    path.write_text(json.dumps(list(items)))
    return str(path)


def where(step: Review, ref: str, stage: str) -> list[str]:
    return [] if isinstance(step, FeatureReview) else [ref, "--stage", stage]


def target_of(step: Review, ref: str = "s1", stage: str = "plan") -> str:
    out = io.StringIO()
    with redirect_stdout(out):
        step.context([*where(step, ref, stage), *TEAM, "--json"])
    return json.loads(out.getvalue())["target_hash"]


def record_round(
    step: Review, tmp_path: Path, *items: dict, ref: str = "s1", stage: str = "plan", target: str | None = None
) -> None:
    found = where(step, ref, stage)
    pinned = target if target is not None else target_of(step, ref, stage)
    findings = findings_file(tmp_path, *items)
    step.apply([*found[:1], "round", *found[1:], *TEAM, "--findings", findings, "--target", pinned])


def shown(step: Review, capsys: pytest.CaptureFixture[str], *args: str) -> dict:
    capsys.readouterr()
    step.context([*args, *TEAM, "--json"])
    return json.loads(capsys.readouterr().out)


def rounds(store: FakeStore, story: str = "s1", owner: str = "") -> list:
    return [r for r in store.records(story) if r.kind == review.KIND and r.subject.startswith(f"{owner or story}:")]


def answer(state: Path, step: Decide, capsys: pytest.CaptureFixture[str], args: list[str], choice: str) -> dict:
    capsys.readouterr()
    step.context([*args, *TEAM, "--json"])
    asked = json.loads(capsys.readouterr().out)
    question = asked["tool_input"]["questions"][0]
    answers.bind(f"toolu_{asked['nonce']}", asked["nonce"], state)
    picked = {"questions": [question], "answers": {question["question"]: choice}}
    answers.record({"session_id": "sess", "tool_use_id": f"toolu_{asked['nonce']}", "tool_response": picked}, state)
    step.apply([asked["nonce"], *TEAM])
    return question


def test_agent_decline_refuses(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1 = raw(severity="P1")
    delivery = raw(severity="P1", summary="Orders ship a day later.", changes_delivery=True, settle=None)
    record_round(step, tmp_path, p1, delivery)
    before = list(store.writes)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM]
    with pytest.raises(Refusal, match="only the person declines a finding.*--propose-decline"):
        step.apply([*resolve, "--decline", finding_id(p1)])
    found = finding_id(delivery)
    with pytest.raises(
        Refusal, match=f"changes what the story delivers.*--propose-accept {found}.*--propose-decline {found}"
    ):
        step.apply([*resolve, "--accept", finding_id(p1), "--accept", found])
    with pytest.raises(Refusal, match="not a finding of the last round"):
        step.apply([*resolve, "--accept", "000000000000"])
    with pytest.raises(Refusal, match="takes one resolution in a call"):
        step.apply(
            [*resolve, "--accept", finding_id(p1), "--propose-decline", finding_id(p1), "--reason", "r", "--title", "T"]
        )
    assert store.writes == before
    step.apply([*resolve, "--accept", finding_id(p1)])
    [accept] = [r for r in store.records("s1") if r.kind == review.HAND_ACCEPT]
    assert (accept.subject, accept.author, accept.data["answer"]) == (finding_id(p1), "agent:review", "Accept")
    assert review.declined(store.records("s1")) == set()


def test_one_resolve_takes_accepts_and_proposals_together(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1, p2 = raw(severity="P1"), raw(severity="P1", summary="Another gap.")
    delivery = raw(severity="P1", summary="Orders ship a day later.", changes_delivery=True)
    record_round(step, tmp_path, p1, p2, delivery)
    before = len(store.writes)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM, "--accept", finding_id(p1), "--accept", finding_id(p2)]
    step.apply(
        [*resolve, "--propose-accept", finding_id(delivery), "--reason", "The spec allows a day.", "--title", "T"]
    )
    written = store.writes[before:]
    assert len(written) == 3
    held = store.records("s1")
    assert {r.subject for r in held if r.kind == review.HAND_ACCEPT} == {finding_id(p1), finding_id(p2)}
    [proposal] = [r for r in held if r.kind == asks.PROPOSAL]
    assert (proposal.subject, proposal.data) == (
        finding_id(delivery),
        {"reason": "The spec allows a day.", "answer": review.ACCEPT, "title": "T"},
    )
    assert "accepted 2 and proposed 1 findings" in capsys.readouterr().out


def test_a_second_reason_refuses_and_writes_nothing(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    one, two = raw(summary="One.", changes_delivery=True), raw(summary="Two.", changes_delivery=True)
    record_round(step, tmp_path, one, two)
    before = list(store.writes)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM, "--propose-decline", finding_id(one), "--reason", "out"]
    with pytest.raises(
        Refusal, match="one --reason covers the one proposal in the call; propose each finding in its own call"
    ):
        step.apply([*resolve, "--propose-accept", finding_id(two), "--reason", "in"])
    assert store.writes == before


def test_a_delivery_finding_of_an_earlier_round_can_still_be_proposed(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    delivery = raw(severity="P1", summary="Orders ship a day later.", changes_delivery=True, settle=None)
    record_round(step, tmp_path, delivery)
    [first] = rounds(store)
    submit(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    record_round(step, tmp_path)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM]
    step.apply([*resolve, "--propose-decline", finding_id(delivery), "--reason", "out of scope", "--title", "T"])
    [proposal] = [r for r in store.records("s1") if r.kind == asks.PROPOSAL]
    assert (proposal.subject, proposal.version) == (finding_id(delivery), first.version)
    [gap] = review_gaps.delivery_gaps(store.records("s1"), "s1", "plan", "ACME-1")
    assert gap.hand == f"{finding_id(delivery)} waits for the person's decision"


def test_a_re_proposal_after_a_change_of_mind_is_the_newest(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    delivery = raw(severity="P1", summary="Orders ship a day later.", changes_delivery=True)
    record_round(step, tmp_path, delivery)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM, "--title", "T"]
    found = finding_id(delivery)
    step.apply([*resolve, "--propose-decline", found, "--reason", "out of scope"])
    step.apply([*resolve, "--propose-accept", found, "--reason", "in scope"])
    step.apply([*resolve, "--propose-decline", found, "--reason", "out of scope"])
    proposal = asks.proposed(store.records("s1"), found)
    assert proposal is not None and asks.proposed_answer(proposal) == review.DECLINE
    before = list(store.writes)
    step.apply([*resolve, "--propose-decline", found, "--reason", "out of scope"])
    assert store.writes == before


def test_decline_proposal_awaits_person(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1 = raw(severity="P1")
    record_round(step, tmp_path, p1)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM]
    before = list(store.writes)
    with pytest.raises(Refusal, match="--reason"):
        step.apply([*resolve, "--propose-decline", finding_id(p1)])
    with pytest.raises(Refusal, match="not a finding of the last round"):
        step.apply([*resolve, "--propose-decline", "000000000000", "--reason", "noise", "--title", "T"])
    assert store.writes == before
    step.apply(
        [*resolve, "--propose-decline", finding_id(p1), "--reason", "The plan already orders these.", "--title", "T"]
    )
    [proposal] = [r for r in store.records("s1") if r.kind == "decline-proposal"]
    assert (proposal.subject, proposal.author) == (finding_id(p1), "agent:review")
    assert proposal.data["reason"] == "The plan already orders these."
    assert review.declined(store.records("s1")) == set()
    assert shown(step, capsys, "s1", "--stage", "plan")["stop"] != "clean"
    assert [r.subject for r in asks.open_proposals(store.records("s1"))] == [finding_id(p1)]
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", finding_id(p1)], "Decline")
    assert asks.open_proposals(store.records("s1")) == []
    with pytest.raises(Refusal, match="already decided"):
        step.apply([*resolve, "--propose-decline", finding_id(p1), "--reason", "again", "--title", "T"])


def test_person_decline_through_decide(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1 = raw(severity="P1")
    record_round(step, tmp_path, p1)
    question = answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", finding_id(p1)], "Decline")
    assert [o["label"] for o in question["options"]] == ["Fix it", "Leave it"]
    assert "recommended" not in json.dumps(question).lower()
    assert question["question"] == "Fix a step contradicts a criterion in widgets plan.md:3?"
    [decision] = [r for r in store.records("s1") if r.kind == review.DECISION]
    assert (decision.subject, decision.author, decision.data["answer"]) == (finding_id(p1), "person:sess", "Decline")
    assert shown(step, capsys, "s1", "--stage", "plan")["stop"] == "clean"
    submit(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    facts = shown(step, capsys, "s1", "--stage", "plan")
    assert (facts["stop"], facts["round"], facts["scoped"]) == (None, 2, True)


def test_round_recorded_in_confidence_order(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    low, high, mid = raw(confidence=0.3, summary="low"), raw(confidence=0.95, summary="high"), raw(summary="mid")
    record_round(step, tmp_path, low, high, mid)
    [held] = rounds(store)
    assert [f["summary"] for f in held.data["findings"]] == ["high", "mid", "low"]
    assert held.subject == "s1:plan:1"
    step.context(["s1", "--stage", "plan", *TEAM])
    out = capsys.readouterr().out
    assert out.index("high") < out.index("mid") < out.index("doubtful") < out.index("low")


def test_second_submission_of_same_text_has_no_round(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    first = shown(step, capsys, "s1", "--stage", "plan")
    assert (first["round"], first["scoped"], first["stop"]) == (1, False, None)
    assert Path(first["target"]).read_text() == PLAN
    record_round(step, tmp_path, raw(severity="P1"))
    submit(store, tmp_path, repo)
    assert shown(step, capsys, "s1", "--stage", "plan")["stop"] == "unchanged"
    with pytest.raises(Refusal, match="unchanged"):
        record_round(step, tmp_path, raw(severity="P1", summary="Another problem."))
    assert [r.subject for r in rounds(store)] == ["s1:plan:1"]


def test_revised_plan_round_is_scoped_to_its_diff(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    record_round(step, tmp_path, raw(severity="P1"))
    submit(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    found = shown(step, capsys, "s1", "--stage", "plan")
    assert (found["round"], found["scoped"]) == (2, True)
    assert "+- [ ] send the receipt" in found["diff"]
    assert "-# Plan" not in found["diff"]


def test_lenses_resolve_to_files_and_a_missing_project_lens_refuses(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    lenses = shown(step, capsys, "s1", "--stage", "plan")["lenses"]
    assert [lens["name"] for lens in lenses] == ["contract", "correctness", "red-team", "tests", "input-shape"]
    assert all(Path(lens["path"]).is_file() for lens in lenses)
    (repo / ".claude" / "deckhand.toml").write_text('repository_label = "widgets"\nextra_lenses = {plan = ["money"]}\n')
    with pytest.raises(Refusal, match="the lens money has no file"):
        step.context(["s1", "--stage", "plan", *TEAM])
    (repo / ".claude" / "deckhand" / "lenses").mkdir(parents=True)
    (repo / ".claude" / "deckhand" / "lenses" / "money.md").write_text("# Money\n")
    assert shown(step, capsys, "s1", "--stage", "plan")["lenses"][-1]["path"].endswith("money.md")


def test_clean_round_says_nothing_found(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    record_round(step, tmp_path)
    step.context(["s1", "--stage", "plan", *TEAM])
    out = capsys.readouterr().out
    assert "Nothing found." in out
    assert "clean" in out


class BranchGit:
    def __init__(self, head: str, diffs: dict[str, str], ancestor: bool = True) -> None:
        self.head = head
        self.diffs = diffs
        self.ancestor = ancestor
        self.argvs: list[list[str]] = []
        self.calls: list[tuple[list[str], Path | None]] = []

    def __call__(self, argv, cwd=None, stdin=None):
        self.argvs.append(argv)
        self.calls.append((argv, cwd))
        shown = origin.answer(argv, cwd)
        if shown is not None:
            return shown
        words = argv[3:] if argv[1:2] == ["-c"] else argv[1:]
        out = {"merge-base": "base1\n", "rev-parse": f"{self.head}\n", "merge-tree": "tree1\n"}.get(words[0], "")
        if words[0] == "diff":
            out = self.diffs[" ".join(words[1:])]
        code = int(argv[2:3] == ["--is-ancestor"] and not self.ancestor)
        return subprocess.CompletedProcess(argv, code, out, "")


def test_branch_revision_is_scoped_to_the_new_commits(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    git = BranchGit("c1", {"base1...HEAD": "+one\n"})
    checked(store, "c1")
    record_round(Review(store, git, repo), tmp_path, raw(severity="P1"), stage="branch")
    [held] = rounds(store)
    assert (held.subject, held.data["head"], held.version) == ("s1:branch:1", "c1", review.content_hash("+one\n"))
    git = BranchGit("c2", {"base1...HEAD": "+one\n+two\n", "c1..HEAD": "+two\n"})
    checked(store, "c2")
    found = shown(Review(store, git, repo), capsys, "s1", "--stage", "branch")
    assert (found["round"], found["scoped"], found["diff"]) == (2, True, None)
    assert Path(found["target"]).read_text() == "+two\n"
    assert ["git", "diff", "c1..HEAD"] in git.argvs


def test_branch_revision_after_a_sync_leaves_out_the_merged_base(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    checked(store, "c1")
    record_round(Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo), tmp_path, raw(), stage="branch")
    checked(store, "c3")
    git = BranchGit("c3", {"base1...HEAD": "+one\n+fix\n", "tree1 HEAD": "+fix\n"}, ancestor=False)
    found = shown(Review(store, git, repo), capsys, "s1", "--stage", "branch")
    assert (found["round"], Path(found["target"]).read_text()) == (2, "+fix\n")
    assert ["git", "merge-base", "--is-ancestor", "base1", "c1"] in git.argvs
    assert ["git", "merge-tree", "--write-tree", "c1", "base1"] in git.argvs


def test_a_sync_alone_carries_the_last_round_at_the_new_head(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    checked(store, "c1")
    record_round(
        Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo), tmp_path, raw(severity="P1"), stage="branch"
    )
    checked(store, "c2")
    git = BranchGit("c2", {"base1...HEAD": " sibling\n+one\n", "tree1 HEAD": ""}, ancestor=False)
    step = Review(store, git, repo)
    found = shown(step, capsys, "s1", "--stage", "branch")
    assert (found["stop"], found["round"], found["lenses"]) == ("carry", 2, [])
    with pytest.raises(Refusal, match="carries the last round forward"):
        record_round(step, tmp_path, raw(), stage="branch", target=found["target_hash"])
    step.apply(["s1", "round", "--stage", "branch", *TEAM, "--target", found["target_hash"]])
    held = rounds(store)[-1]
    assert (held.subject, held.data["carry"], held.data["head"]) == ("s1:branch:2", True, "c2")
    assert held.data["target_hash"] == found["target_hash"]
    assert shown(step, capsys, "s1", "--stage", "branch")["stop"] == "unchanged"


def test_a_fourth_branch_context_at_the_cap_reads_cap_with_the_head_unchanged(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    diff, git = "", None
    for n in (1, 2, 3):
        diff += f"+line{n}\n"
        git = BranchGit(f"c{n}", {"base1...HEAD": diff, f"c{n - 1}..HEAD": f"+line{n}\n"})
        checked(store, f"c{n}")
        record_round(Review(store, git, repo), tmp_path, raw(severity="P1"), stage="branch")
    assert shown(Review(store, git, repo), capsys, "s1", "--stage", "branch")["stop"] == "cap"


def test_branch_context_without_passing_checks_stops(tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    step = Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo)
    capsys.readouterr()
    step.context(["s1", "--stage", "branch", *TEAM])
    assert "stop, checks: checks have not passed at this commit; run them first" in capsys.readouterr().out
    found = shown(step, capsys, "s1", "--stage", "branch")
    assert (found["stop"], found["round"], found["lenses"], found["target"]) == ("checks", None, [], None)
    before = list(store.writes)
    with pytest.raises(Refusal, match="no passing checks"):
        record_round(step, tmp_path, raw(), stage="branch", target=found["target_hash"])
    assert store.writes == before


def feature_ready() -> FakeStore:
    store = setup()
    mapped(store, "s1")
    mapped(store, "s2")
    return store


def test_the_feature_review_target_is_plain_and_its_hash_raw(state: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_ready()
    planning.save_section(store, load(store), "Contract", "Reads [a.io](<http://a.io>) and x\\_y.", False)
    first = shown(FeatureReview(store), capsys)
    text = Path(first["target"]).read_text()
    assert "Reads a.io and x_y." in text
    assert first["target_hash"] == review.content_hash(approval.review_text(store, load(store)) or "")


def test_the_feature_review_context_refreshes_the_planning_code_first(capsys: pytest.CaptureFixture[str]):
    from tests.test_step_feature import Git as Planning
    from tests.test_step_feature import Offline, configured, refreshed

    clone, runner = configured(), Planning()
    FeatureReview(feature_ready(), runner).context(TEAM)
    out = capsys.readouterr().out
    assert runner.calls[: len(refreshed(clone, add=True))] == refreshed(clone, add=True)
    assert out.startswith(f"read the code in: {clone / '.worktrees' / 'planning'} at abc123\n") and "contract" in out
    FeatureReview(feature_ready(), Offline()).context(TEAM)
    out = capsys.readouterr().out
    assert "widgets could not be refreshed, so this code may be old" in out and "contract" in out
    FeatureReview(feature_ready(), Offline()).context([*TEAM, "--json"])
    assert json.loads(capsys.readouterr().out)["planning"][0]["stale"]


def test_feature_review_p1_is_an_approval_gap(tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_ready()
    step = FeatureReview(store)
    first = shown(step, capsys)
    assert [lens["name"] for lens in first["lenses"]] == ["contract"]
    assert "Orders" in Path(first["target"]).read_text()
    p1 = raw(lens="contract", severity="P1", summary="Receipts read a field orders never write.")
    record_round(step, tmp_path, p1)
    assert [r.subject for r in rounds(store, "s2", P1)] == [f"{P1}:feature:1"]
    gap = f"the feature review holds an open P1 {finding_id(p1, 'feature')}: Receipts read a field orders never write."
    assert approval.approval_gaps(store, "ACME", load(store)) == [gap]
    with pytest.raises(Refusal, match="not ready for approval"):
        Decide(store).context(["feature-approval", P1, *TEAM])
    answer(state, Decide(store), capsys, ["finding", "ACME-2", "--finding", finding_id(p1, "feature")], "Decline")
    assert both_gaps(store) == [[], []]


BEA = "viewer-2"
LATE_P1 = raw(lens="contract", severity="P1", summary="Receipts read a field orders never write.")
LATE_GAP = f"the feature review holds an open P1 {finding_id(LATE_P1, 'feature')}: {LATE_P1['summary']}"


def both_gaps(store: FakeStore) -> list[list[str]]:
    other = store.operator(BEA, "Bea")
    return [approval.approval_gaps(held, "ACME", load(held)) for held in (store, other)]


def outcomes(store: FakeStore) -> list[tuple[int, list]]:
    other = store.operator(BEA, "Bea")
    held = [r for s in ("s1", "s2") for r in other.records(s) if r.kind == review_gaps.KIND]
    return [(r.seq, [p["id"] for p in r.data["p1"]]) for r in held]


def test_the_feature_review_outcome_is_shared_and_versioned(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_ready()
    step = FeatureReview(store)
    assert both_gaps(store) == [["the feature review has not run"]] * 2
    record_round(step, tmp_path, LATE_P1)
    assert both_gaps(store) == [[LATE_GAP]] * 2
    assert outcomes(store) == [(1, [finding_id(LATE_P1, "feature")])]
    planning.save_section(store, load(store), "Contract", "POST /orders returns 202.", False)
    assert (
        both_gaps(store)
        == [["the feature review has not reviewed the current contract and stories; a feature review is due"]] * 2
    )
    store.writes.clear()
    record_round(step, tmp_path)
    assert store.writes == [
        ("put_record", "s1", review.KIND, f"{P1}:feature:2"),
        ("put_record", "s2", review.KIND, f"{P1}:feature:2"),
        ("put_record", "s1", review_gaps.KIND, P1),
    ]
    assert both_gaps(store) == [[], []]
    assert outcomes(store) == [(2, [])]


def test_a_feature_proposal_and_the_cap_answer_reach_every_machine(
    tmp_path: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = feature_ready()
    step = FeatureReview(store)
    for n in (1, 2, 3):
        planning.save_section(store, load(store), "Contract", f"POST /orders returns 20{n}.", False)
        record_round(step, tmp_path, LATE_P1)
    found = finding_id(LATE_P1, "feature")
    step.apply(["resolve", *TEAM, "--propose-decline", found, "--reason", "Orders write it.", "--title", "T"])
    other = store.operator(BEA, "Bea")
    held = approval.review_outcome(load(other))
    assert (held.capped, [(p.id, p.proposed) for p in held.p1]) == (True, [(found, True)])
    store.writes.clear()
    answer(state, Decide(store), capsys, ["review-cap", P1, "--stage", "feature"], "Proceed")
    assert without_times(store.writes) == [
        ("put_record", "s1", review.CAP_DECISION, f"{P1}:feature:3"),
        ("put_record", "s2", review.CAP_DECISION, f"{P1}:feature:3"),
        ("put_record", "s1", review_gaps.KIND, P1),
    ]
    assert both_gaps(store) == [[], []]
    assert approval.review_outcome(load(other)).cap == review.PROCEED


def test_feature_review_refuses_after_approval(tmp_path: Path):
    store = setup()
    approve_everything(store)
    with pytest.raises(Refusal, match="building"):
        FeatureReview(store).apply(["round", *TEAM, "--findings", findings_file(tmp_path), "--target", "x"])
    assert rounds(store) == []


def test_a_feature_round_runs_while_reapproval_is_due(tmp_path: Path):
    store = setup()
    approve_everything(store)
    planning.save_section(store, load(store), "Contract", "POST /orders returns 202.", False)
    assert features.phase(load(store)) is features.Phase.BUILDING
    stale = "the feature review has not reviewed the current contract and stories; a feature review is due"
    assert approval.approval_gaps(store, "ACME", load(store)) == [stale]
    record_round(FeatureReview(store), tmp_path)
    assert approval.approval_gaps(store, "ACME", load(store)) == []


def test_agent_accept_cannot_replace_the_person_decline(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1 = raw(severity="P1")
    record_round(step, tmp_path, p1)
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", finding_id(p1)], "Decline")
    before = list(store.writes)
    with pytest.raises(Refusal, match="the person decided"):
        step.apply(["s1", "resolve", "--stage", "plan", *TEAM, "--accept", finding_id(p1)])
    assert store.writes == before
    assert review.declined(store.records("s1")) == {finding_id(p1)}


def test_plan_revised_after_context_refuses_the_round(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    seen = target_of(step)
    submit(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    before = list(store.writes)
    with pytest.raises(Refusal, match="changed since context"):
        record_round(step, tmp_path, raw(), target=seen)
    assert store.writes == before


def test_branch_commit_after_context_refuses_the_round(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    checked(store, "c1")
    seen = target_of(Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo), stage="branch")
    checked(store, "c2")
    moved = Review(store, BranchGit("c2", {"base1...HEAD": "+one\n+two\n"}), repo)
    before = list(store.writes)
    with pytest.raises(Refusal, match="changed since context"):
        record_round(moved, tmp_path, raw(), stage="branch", target=seen)
    assert store.writes == before


def test_the_feature_cap_is_the_persons_to_decide(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    store = feature_ready()
    step = FeatureReview(store)
    for n in (1, 2, 3, 4):
        planning.save_section(store, load(store), "Contract", f"POST /orders returns 20{n}.", False)
        if n < 4:
            record_round(step, tmp_path, raw(severity="P1", summary=f"Hole {n}."))
    capsys.readouterr()
    step.context([*TEAM])
    out = capsys.readouterr().out
    assert "stop, cap: 3 rounds left a P1 open; the person decides whether to proceed or rework" in out


def test_feature_review_is_mandatory_until_a_round_runs(tmp_path: Path):
    store = feature_ready()
    assert approval.approval_gaps(store, "ACME", load(store)) == ["the feature review has not run"]
    record_round(FeatureReview(store), tmp_path)
    assert approval.approval_gaps(store, "ACME", load(store)) == []
    planning.save_section(store, load(store), "Contract", "POST /orders returns 202.", False)
    assert approval.approval_gaps(store, "ACME", load(store)) == [
        "the feature review has not reviewed the current contract and stories; a feature review is due"
    ]
    record_round(FeatureReview(store), tmp_path)
    assert approval.approval_gaps(store, "ACME", load(store)) == []


def test_feature_resolve_without_live_stories_refuses():
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    before = list(store.writes)
    with pytest.raises(Refusal, match="no stories"):
        FeatureReview(store).apply(["resolve", *TEAM, "--accept", "000000000000"])
    assert store.writes == before


def test_branch_round_without_a_head_reviews_the_whole_diff(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    plan = review.RoundPlan(1, scoped=False, base_hash="")
    found = review.parse_findings(json.dumps([raw(severity="P1")]))
    store.put_record("s1", review.round_record("s1", "branch", plan, "h1", found))
    checked(store, "c2")
    worktree(store, repo)
    step = Review(store, BranchGit("c2", {"base1...HEAD": "+one\n+two\n"}), repo)
    facts = shown(step, capsys, "s1", "--stage", "branch")
    assert (facts["round"], facts["scoped"]) == (2, True)
    assert Path(facts["target"]).read_text() == "+one\n+two\n"
    assert "holds no head" in facts["note"]


def test_scoped_round_carries_the_open_p1s(tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1, p2 = raw(severity="P1"), raw(summary="Minor.", severity="P2")
    record_round(step, tmp_path, p1, p2)
    submit(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    facts = shown(step, capsys, "s1", "--stage", "plan")
    assert facts["scoped"] is True
    assert [(c["id"], c["summary"]) for c in facts["carried"]] == [(finding_id(p1), p1["summary"])]
    capsys.readouterr()
    step.context(["s1", "--stage", "plan", *TEAM])
    out = capsys.readouterr().out
    assert "re-report" in out and finding_id(p1) in out.split("re-report")[1]
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", finding_id(p1)], "Decline")
    facts = shown(step, capsys, "s1", "--stage", "plan")
    assert (facts["round"], facts["scoped"], facts["carried"]) == (2, True, [])


def test_branch_review_runs_from_the_clone_in_the_story_worktree(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    path = worktree(store, repo)
    checked(store, "c1")
    git = BranchGit("c1", {"base1...HEAD": "+one\n"})
    found = shown(Review(store, git, repo), capsys, "s1", "--stage", "branch")
    assert (found["round"], found["diff"], Path(found["target"]).read_text()) == (1, None, "+one\n")
    assert {cwd for argv, cwd in git.calls if argv[1] != "show"} == {path}
    assert {cwd for argv, cwd in git.calls if argv[1] == "show"} == {repo}


def test_branch_review_without_a_worktree_refuses(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    checked(store, "c1")
    with pytest.raises(Refusal, match="has no worktree"):
        Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo).context(["s1", "--stage", "branch", *TEAM])


def test_proceed_at_the_cap_stops_proceeded_and_a_revision_still_gets_a_round(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    for n in (1, 2, 3):
        if n > 1:
            submit(store, tmp_path, repo, PLAN + f"\nRevision {n}.\n")
        record_round(step, tmp_path, raw(severity="P1", summary=f"Gap {n}."))
    submit(store, tmp_path, repo, PLAN + "\nRevision 4.\n")
    assert shown(step, capsys, "s1", "--stage", "plan")["stop"] == "cap"
    submit(store, tmp_path, repo, PLAN + "\nRevision 3.\n")
    assert shown(step, capsys, "s1", "--stage", "plan")["stop"] == "cap"
    answer(state, Decide(store), capsys, ["review-cap", "ACME-1", "--stage", "plan"], "Proceed")
    facts = shown(step, capsys, "s1", "--stage", "plan")
    assert facts["stop"] == "proceeded"
    assert [f["status"] for f in facts["last_round"]["findings"]] == ["waived by the person"]
    submit(store, tmp_path, repo, PLAN + "\nRevision 4.\n")
    facts = shown(step, capsys, "s1", "--stage", "plan")
    assert (facts["stop"], facts["round"], facts["scoped"], facts["carried"]) == (None, 4, True, [])
    record_round(step, tmp_path, raw(severity="P1", summary="A new hole."))
    assert shown(step, capsys, "s1", "--stage", "plan")["stop"] == "unchanged"


def capped_twice(tmp_path: Path, repo: Path, state: Path, capsys, first: str) -> FakeStore:
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    for n in range(1, 7):
        if n > 1:
            submit(store, tmp_path, repo, PLAN + f"\nRevision {n}.\n")
        left = [raw(summary="A name is vague.")] if n == 1 else []
        record_round(step, tmp_path, raw(severity="P1", summary=f"Gap {n}."), *left)
        if n in (3, 6):
            choice = first if n == 3 else "Proceed"
            answer(state, Decide(store), capsys, ["review-cap", "ACME-1", "--stage", "plan"], choice)
    assert len([r for r in store.records("s1") if r.kind == review.CAP_DECISION]) == 2
    return store


def test_a_proceed_after_a_rework_keeps_the_rework_cut(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    records = capped_twice(tmp_path, repo, state, capsys, "Rework").records("s1")
    assert review.counted(records, "s1:plan")[1] == 3
    assert review.waived(records, "s1:plan") == {finding_id(raw(severity="P1", summary="Gap 6."))}
    assert review_gaps.left_open(records, "s1", "plan") == []


def test_a_second_proceed_keeps_the_first_waiver(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    records = capped_twice(tmp_path, repo, state, capsys, "Proceed").records("s1")
    gaps = {finding_id(raw(severity="P1", summary=f"Gap {n}.")) for n in (3, 6)}
    assert review.waived(records, "s1:plan") == gaps


def test_rounds_past_three_without_a_p1_keep_reviewing_and_never_print_cap_clear(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    for n in (1, 2, 3):
        record_round(step, tmp_path, raw(severity="P2", summary=f"Gap {n}."))
        submit(store, tmp_path, repo, PLAN + f"\nRevision {n}.\n")
    capsys.readouterr()
    step.context(["s1", "--stage", "plan", *TEAM])
    out = capsys.readouterr().out
    assert "round 4, scoped to the revision" in out and "cap-clear" not in out
    record_round(step, tmp_path)
    assert shown(step, capsys, "s1", "--stage", "plan")["stop"] == "settled"


def test_a_plan_of_another_repository_refuses_to_save(tmp_path: Path, repo: Path):
    store = setup()
    approve_everything(store)
    store.set_labels("s1", ["gadgets"])
    reapprove(store)
    with pytest.raises(Refusal, match="another repository"):
        submit(store, tmp_path, repo)
    assert [r for r in store.records("s1") if r.kind == "implplan"] == []


def test_a_scoped_round_carries_accepted_findings_and_records_what_it_carried(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1, p2 = raw(severity="P1"), raw(summary="Minor.", severity="P2")
    record_round(step, tmp_path, p1, p2)
    answer(state, Decide(store), capsys, ["finding", "ACME-1", "--finding", finding_id(p2)], "Accept")
    submit(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    facts = shown(step, capsys, "s1", "--stage", "plan")
    assert [c["id"] for c in facts["carried"]] == [finding_id(p1), finding_id(p2)]
    record_round(step, tmp_path, p1)
    latest = max(rounds(store), key=lambda r: r.subject)
    assert latest.data["carried"] == [finding_id(p1), finding_id(p2)]
    assert review.unfixed(store.records("s1")) == []


def test_plan_and_branch_context_carry_the_approved_spec(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    stub = {"decisions": [{"item": "Greeting language", "draft": "English only"}]}
    store.put_record("s1", Record("stub", "orders", "1", versions.MAP_AUTHOR, stub))
    step = Review(store, Git(BASE), repo)
    plan = shown(step, capsys, "s1", "--stage", "plan")
    held = Path(plan["spec"]).read_text()
    assert "The Contract of Alpha." in held
    assert "- Greeting language: English only" in held
    assert plan["spec"] != plan["target"]
    step.context(["s1", "--stage", "plan", *TEAM])
    out = capsys.readouterr().out
    assert out.index(f"target: {plan['target']}") < out.index(f"spec: {plan['spec']}")
    worktree(store, repo)
    checked(store, "c1")
    branch = shown(Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo), capsys, "s1", "--stage", "branch")
    assert Path(branch["spec"]).read_text() == held


def test_a_contract_edit_after_a_round_needs_no_new_round(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    checked(store, "c1")
    git = BranchGit("c1", {"base1...HEAD": "+one\n"})
    plan, branch = Review(store, Git(BASE), repo), Review(store, git, repo)
    record_round(plan, tmp_path)
    record_round(branch, tmp_path, stage="branch")
    before = [shown(plan, capsys, "s1", "--stage", "plan"), shown(branch, capsys, "s1", "--stage", "branch")]
    planning.save_section(store, load(store), "Contract", "POST /orders returns 202.", False)
    approve_everything(store)
    after = [shown(plan, capsys, "s1", "--stage", "plan"), shown(branch, capsys, "s1", "--stage", "branch")]
    assert after == before
    assert [facts["stop"] for facts in after] == ["clean", "clean"]


def test_feature_review_has_no_spec(capsys: pytest.CaptureFixture[str]):
    step = FeatureReview(feature_ready())
    facts = shown(step, capsys)
    assert (facts["round"], facts["spec"]) == (1, None)
    step.context([*TEAM])
    assert "spec:" not in capsys.readouterr().out


def test_only_the_owner_records_a_feature_round(tmp_path: Path):
    store = feature_ready()
    store.set_project_lead(P1, "viewer-2")
    store.writes.clear()
    with pytest.raises(Refusal, match="^only viewer-2, who owns Alpha, plans it$"):
        FeatureReview(store).apply(["round", *TEAM, "--findings", findings_file(tmp_path), "--target", "x"])
    assert store.writes == []


def test_a_story_round_carries_the_tenure_of_the_claim(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    me = store.viewer()["id"]
    claims.claim(store, store.issue("s1"), me, me, "acme-1-orders", "story", 5)
    record_round(Review(store, Git(BASE), repo), tmp_path, raw())
    [held] = rounds(store)
    assert held.data[claims.TENURE] == 5


def test_the_feature_review_with_two_features_open_takes_the_project(state: Path, capsys: pytest.CaptureFixture[str]):
    from tests.test_step_stories import P2, second_feature

    store = feature_ready()
    second_feature(store)
    with pytest.raises(Refusal, match=f"Beta \\({P2}\\), Alpha \\({P1}\\); pass --project ID$"):
        shown(FeatureReview(store), capsys)
    first = shown(FeatureReview(store), capsys, "--project", P1)
    alpha = features.of_project(store, "ACME", P1)
    assert first["target_hash"] == review.content_hash(approval.review_text(store, alpha) or "")


def submitted(store: FakeStore, tmp_path: Path, repo: Path, ref: str, text: str = PLAN) -> None:
    plan, found = tmp_path / f"{ref}-plan.md", tmp_path / f"{ref}-manifest.json"
    plan.write_text(text)
    found.write_text(json.dumps(manifest()))
    ImplPlan(store, Git(BASE), repo).apply([ref, *TEAM, "--plan", str(plan), "--manifest", str(found)])


def held_plan(store: FakeStore, story: str) -> Record | None:
    feature = load(store)
    return implplan.held(feature.records[story], features.story(store, feature, story))


# The live order: plan, review, the person turns Lean on, plan again, then approves the feature again.
def test_a_reapproval_that_changed_the_story_sends_its_plan_back_to_a_whole_review(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready_with_an_algorithm_story()
    decided(store, "lean", "s1", "Not needed", ["s1"])
    approved(store)
    step = Review(store, Git(BASE), repo)
    submitted(store, tmp_path, repo, "s1")
    submitted(store, tmp_path, repo, "s2")
    record_round(step, tmp_path)
    decided(store, "lean", "s1", "Prove it in Lean", ["s1"])
    submitted(store, tmp_path, repo, "s1", PLAN + "- [ ] count the lines\n")
    record_round(step, tmp_path)
    assert held_plan(store, "s1") is not None
    kept = held_plan(store, "s2")
    approved(store)
    assert held_plan(store, "s1") is None
    assert held_plan(store, "s2") == kept
    with pytest.raises(Refusal, match="has no implementation plan saved"):
        target_of(step)
    submitted(store, tmp_path, repo, "s1", PLAN + "- [ ] count the lines\n")
    facts = shown(step, capsys, "s1", "--stage", "plan")
    assert (facts["round"], facts["scoped"]) == (1, False)
    stamp = versions.approved_stamp(load(store).approval, "s1")
    assert held_plan(store, "s1").data[implplan.APPROVED] == stamp
    record_round(step, tmp_path)
    assert [r.data[implplan.APPROVED] for r in rounds(store) if r.data.get(implplan.APPROVED) == stamp] != []


def plans_of(store: FakeStore, story: str) -> list[Record]:
    return [r for r in store.records(story) if r.kind == implplan.PURPOSE]


def test_a_plan_waits_until_the_hand_has_read_the_approval_change(
    tmp_path: Path, repo: Path, state: Path, capsys: pytest.CaptureFixture[str]
):
    store = ready_with_an_algorithm_story()
    decided(store, "lean", "s1", "Not needed", ["s1"])
    approved(store)
    store.put_record("s1", Record(asks.HAND_START, "s1", "", "agent:hand", {"kind": "story", "session": "hand-ACME-1"}))
    decided(store, "lean", "s1", "Prove it in Lean", ["s1"])
    approved(store, "n2")
    changed = "the person approved a change to what ACME-1 builds to, and this hand has not read it yet: "
    with pytest.raises(Refusal, match=changed + "no message waits; end your turn, and the message wakes you"):
        submitted(store, tmp_path, repo, "s1")
    with LocalState(default_path()) as rows:
        rows.post("approved:s1:n2", "hand-ACME-1", "approval", "changed")
    with pytest.raises(Refusal, match=changed + "run deckhand mail context ACME-1, ack it"):
        submitted(store, tmp_path, repo, "s1")
    assert plans_of(store, "s1") == []
    submitted(store, tmp_path, repo, "s2")
    with LocalState(default_path()) as rows:
        rows.ack("hand-ACME-1", rows.pending("hand-ACME-1")[0].seq)
    submitted(store, tmp_path, repo, "s1")
    assert len(plans_of(store, "s1")) == 1


def clones(tmp_path: Path, **found: Path) -> None:
    lines = "".join(f'{label} = "{path}"\n' for label, path in found.items())
    folder = tmp_path / "isolated-config"
    folder.mkdir(exist_ok=True)
    (folder / "config.toml").write_text(f"[clones]\n{lines}")


def test_an_absolute_worktree_path_is_saved_relative_with_its_repo(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    tree = tmp_path / "web" / ".worktrees" / "acme-1-queue"
    (tree / ".git").parent.mkdir(parents=True)
    (tree / ".git").write_text("gitdir: elsewhere\n")
    clones(tmp_path, web=tmp_path / "web")
    record_round(Review(store, Git(BASE), repo), tmp_path, raw(path=str(tree / "vite.config.ts")), raw(summary="b"))
    [item, relative] = rounds(store)[0].data["findings"]
    assert (item["repo"], item["path"]) == ("web", "vite.config.ts")
    assert item["id"] == finding_id(raw(path="vite.config.ts"))
    assert (relative["repo"], relative["path"]) == ("widgets", "plan.md")


def test_a_path_outside_every_clone_is_refused_with_no_write(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    with pytest.raises(Refusal, match="finding 0: path /elsewhere/a.py is in no known clone"):
        record_round(Review(store, Git(BASE), repo), tmp_path, raw(path="/elsewhere/a.py"))
    assert rounds(store) == []


def test_a_plan_round_finding_on_the_plan_document_is_saved_as_the_plan(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    target = shown(step, capsys, "s1", "--stage", "plan")["target"]
    record_round(step, tmp_path, raw(path=target, line=2))
    [item] = rounds(store)[0].data["findings"]
    assert (item["repo"], item["path"]) == ("", "plan")
    assert wording.where(item) == "the plan, line 2"


def test_a_finding_in_another_clone_keeps_its_repo_when_re_reported(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    tree = tmp_path / "web" / ".worktrees" / "acme-1-queue"
    tree.mkdir(parents=True)
    (tree / ".git").write_text("gitdir: elsewhere\n")
    clones(tmp_path, web=tmp_path / "web")
    step = Review(store, Git(BASE), repo)
    record_round(step, tmp_path, raw(severity="P1", path=str(tree / "vite.config.ts")))
    submit(store, tmp_path, repo, PLAN + "- [ ] send the receipt\n")
    record_round(step, tmp_path, raw(severity="P1", path="vite.config.ts"), raw(summary="new", path="src/a.py"))
    [first, second] = [r.data["findings"] for r in rounds(store)]
    assert [(f["repo"], f["path"]) for f in first] == [("web", "vite.config.ts")]
    assert [(f["repo"], f["path"]) for f in second] == [("web", "vite.config.ts"), ("widgets", "src/a.py")]
    assert second[0]["id"] == first[0]["id"]


def test_a_branch_finding_on_the_saved_diff_is_saved_as_the_change(
    tmp_path: Path, repo: Path, capsys: pytest.CaptureFixture[str]
):
    store = planned(tmp_path, repo)
    worktree(store, repo)
    checked(store, "c1")
    step = Review(store, BranchGit("c1", {"base1...HEAD": "+one\n"}), repo)
    target = shown(step, capsys, "s1", "--stage", "branch")["target"]
    record_round(step, tmp_path, raw(path=target, line=4), stage="branch")
    [item] = rounds(store)[0].data["findings"]
    assert (item["repo"], item["path"]) == ("", "change")
    assert wording.where(item) == "the change"


def test_review_context_prints_the_settle_shape_with_limits(tmp_path: Path, repo: Path, capsys):
    store = planned(tmp_path, repo)
    capsys.readouterr()
    Review(store, Git(BASE), repo).context(["s1", "--stage", "plan", *TEAM])
    out = capsys.readouterr().out
    assert "confidence adds, on each finding whose same_as is null:" in out
    assert "- title: at most 40 characters" in out


def test_resolve_refuses_a_p2(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    record_round(step, tmp_path, raw())
    before = list(store.writes)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM]
    settles = "the agent settles P2 and P3 at round save; run settle apply ACME-1 --stage plan"
    with pytest.raises(Refusal, match=settles):
        step.apply([*resolve, "--propose-decline", finding_id(raw()), "--reason", "out", "--title", "Out"])
    assert store.writes == before


def test_a_proposal_title_over_40_is_refused_naming_its_length(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    p1 = raw(severity="P1")
    record_round(step, tmp_path, p1)
    before = list(store.writes)
    resolve = ["s1", "resolve", "--stage", "plan", *TEAM, "--propose-decline", finding_id(p1), "--reason", "out"]
    with pytest.raises(Refusal, match="^--title is 41 characters; at most 40$"):
        step.apply([*resolve, "--title", "x" * 41])
    assert store.writes == before
    step.apply([*resolve, "--title", "Keep the order"])
    [proposal] = [r for r in store.records("s1") if r.kind == asks.PROPOSAL]
    assert proposal.data["title"] == "Keep the order"


def test_a_round_with_an_unsettled_p2_is_refused_with_no_write(tmp_path: Path, repo: Path):
    store = planned(tmp_path, repo)
    step = Review(store, Git(BASE), repo)
    target = target_of(step)
    before = list(store.writes)
    with pytest.raises(Refusal, match="^finding 1 is a P2 with no settle"):
        record_round(step, tmp_path, raw(), raw(summary="Other.", settle=None), target=target)
    assert store.writes == before
