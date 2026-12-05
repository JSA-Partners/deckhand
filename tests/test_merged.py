from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from deckhand import claims, cuts, features, merged, order
from deckhand.actions import SettleMerge
from deckhand.features import FEATURE_LABEL
from deckhand.linear.client import LinearError
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.store.fake import FakeStore
from deckhand.store.linear import LinearStore
from tests.test_clock import started
from tests.test_read_budget import Seeded
from tests.test_shared import Flaky

P1 = create_id("ACME:Alpha", "feature")
ME = "viewer-1"
WIDGETS = "https://github.com/acme/widgets/pull/"
PR = {"number": 7, "url": f"{WIDGETS}7", "state": "MERGED", "headRefName": "acme-1-one", "headRefOid": "c2"}
SIGNED = {"answer": "Sign off", "by": ME, "repo": "acme/widgets"}
CLONES = {"widgets": Path("/w/widgets")}


def alpha() -> FakeStore:
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(store, "2026-11-16T00:00:00Z", P1)
    store.create_issue("s1", "ACME", "One", "Outcome.", P1, ["widgets"])
    store.create_issue("s2", "ACME", "Two", "Outcome.", P1, ["widgets"])
    store.relate("s1", "s2")
    store.assign("s1", ME)
    return store


def signed(store: FakeStore, head: str = "c2", **data: str) -> None:
    store.put_record("s1", Record("sign-off", "s1", f"{head}:v", "person:s", SIGNED | data))
    store.put_record("s1", Record("worktree", "s1", "1", "agent:build", {"branch": "acme-1-one"}))


def loaded(store: FakeStore) -> features.Feature:
    return features.of_project(store, "ACME", P1)


def claimed(store: FakeStore, tenure: int) -> None:
    store.put_record("s1", Record(claims.KIND, "s1", ME, claims.AUTHOR, {"by": ME, claims.TENURE: tenure}))


def settled(store: FakeStore) -> None:
    merged.settle(store, store.issues(["s1"])[0], PR)


def first(store: FakeStore) -> dict:
    return loaded(store).live[0]


class Gh:
    def __init__(self, *prs: dict) -> None:
        self.prs, self.argvs = [{"repo": "acme/widgets"} | pr for pr in prs], []

    def __call__(self, argv, cwd=None, stdin=None):
        self.argvs.append(argv)
        mine = [pr for pr in self.prs if pr["repo"] == argv[argv.index("--repo") + 1]]
        if argv[2] == "view":
            out = next(pr for pr in mine if pr["number"] == int(argv[3]))
        else:
            out = [pr for pr in mine if pr["headRefName"] == argv[argv.index("--head") + 1] and pr["state"] == "MERGED"]
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")


def found(store: FakeStore, shell: Gh, repo: str = "") -> dict | None:
    story = store.issues(["s1"])[0]
    return merged.find(store, story, store.records("s1"), "acme-1-one", shell, repo)


def test_a_merge_github_reports_keeps_linears_state_and_reads_as_finished():
    store = alpha()
    signed(store)
    settled(store)
    feature = loaded(store)
    one, two = feature.live
    assert one["state"] == "Backlog"
    assert (features.done(one), features.finished(one)) == (True, True)
    assert (features.done(two), cuts.open_stories(feature)) == (False, [two])
    assert merged.drift(one) == "ACME-1 merged on GitHub; Linear still shows Backlog, which is Linear's to move"
    assert merged.drift(two) is None
    assert order.ready(two, order.edges(store, feature), {s["id"]: s for s in feature.live})


def test_a_story_linear_already_finished_is_left_as_it_is():
    store = alpha()
    signed(store)
    store.set_issue_state("s1", "Done")
    settled(store)
    assert features.MERGED not in loaded(store).live[0]


def test_settle_writes_the_record_and_the_link_once():
    store = alpha()
    signed(store)
    story = store.issues(["s1"])[0]
    merged.settle(store, story, PR)
    written = list(store.writes)
    merged.settle(store, story, PR)
    assert store.writes == written
    assert [(w[0], w[1]) for w in written if w[0] == "attach"] == [("attach", "s1")]
    assert [w for w in written if w[0] == "set_issue_state"] == []


def test_a_merge_record_counts_only_in_its_tenure_at_the_signed_head_until_a_reopen():
    store = alpha()
    signed(store)
    claimed(store, 1)
    settled(store)
    assert features.done(first(store)) is True
    claimed(store, 2)
    assert features.done(first(store)) is False
    store, moved, reopened = alpha(), alpha(), alpha()
    for held in (store, moved, reopened):
        signed(held)
        settled(held)
    signed(moved, head="c3")
    reopened.set_issue_state("s1", "Todo")
    assert [features.done(first(held)) for held in (store, moved, reopened)] == [True, False, False]


def test_find_tries_every_linked_pull_request_of_the_sign_offs_repository_then_the_branch():
    store = alpha()
    signed(store)
    closed = PR | {"number": 5, "url": f"{WIDGETS}5", "state": "CLOSED", "headRefOid": "c1"}
    store.attach("s1", "https://github.com/acme/infra/pull/9", "Pull request #9", "", {})
    for pr in (closed, PR):
        store.attach("s1", pr["url"], f"Pull request #{pr['number']}", "", {})
    shell = Gh(closed, PR, PR | {"repo": "acme/infra", "number": 9})
    assert found(store, shell) == {"repo": "acme/widgets"} | PR
    assert [argv[3] for argv in shell.argvs] == ["5", "7"]


def test_find_by_the_branch_takes_only_the_signed_head():
    store = alpha()
    signed(store)
    older = PR | {"number": 4, "url": f"{WIDGETS}4", "headRefOid": "c0"}
    shell = Gh(older, PR)
    assert found(store, shell) == {"repo": "acme/widgets"} | PR
    listed = ["gh", "pr", "list", "--repo", "acme/widgets", "--head", "acme-1-one", "--state", "merged"]
    assert shell.argvs == [[*listed, "--json", "number,url,state,headRefName,headRefOid"]]
    assert found(store, Gh(older)) is None


class AttachDown(FakeStore):
    def attach(self, issue: str, url: str, title: str, subtitle: str, metadata: dict[str, str | int]) -> dict:
        raise LinearError("RATELIMITED", "too many requests")


def test_a_link_that_fails_leaves_the_merge_due_so_the_next_check_links_it():
    down = AttachDown()
    down.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    down.set_project_dates(P1, "2026-11-16", "2026-11-23")
    started(down, "2026-11-16T00:00:00Z", P1)
    down.create_issue("s1", "ACME", "One", "Outcome.", P1, ["widgets"])
    down.assign("s1", ME)
    signed(down)
    with pytest.raises(LinearError):
        settled(down)
    expected = SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-one", CLONES["widgets"])
    assert merged.checks(down, [loaded(down)], ME, CLONES) == [expected]


def test_find_asks_nothing_without_a_repository_or_once_a_merge_is_recorded():
    store, shell = alpha(), Gh(PR)
    signed(store, repo="")
    assert (found(store, shell), shell.argvs) == (None, [])
    assert found(store, shell, "acme/widgets") == {"repo": "acme/widgets"} | PR
    signed(store)
    settled(store)
    store.set_issue_state("s1", "In Progress")
    shell = Gh(PR)
    assert (found(store, shell), shell.argvs) == (None, [])


def test_checks_names_only_my_signed_stories_linear_has_not_finished():
    store = alpha()
    assert merged.checks(store, [loaded(store)], ME, CLONES) == []
    signed(store)
    expected = SettleMerge("merged:ACME-1", "s1", "ACME-1", "acme-1-one", CLONES["widgets"])
    assert merged.checks(store, [loaded(store)], ME, CLONES) == [expected]
    assert merged.checks(store, [loaded(store)], "viewer-2", CLONES) == []
    signed(store, repo="")
    assert merged.checks(store, [loaded(store)], ME, {}) == []
    signed(store)
    settled(store)
    assert merged.checks(store, [loaded(store)], ME, CLONES) == []
    store.set_issue_state("s1", "In Review")
    assert merged.checks(store, [loaded(store)], ME, CLONES) == []


def test_linear_moving_a_merged_story_toward_done_keeps_it_merged():
    store = alpha()
    signed(store)
    settled(store)
    shown = []
    for state in ("In Progress", "In Review"):
        store.set_issue_state("s1", state)
        shown.append(features.done(first(store)))
    assert shown == [True, True]


def test_a_merged_story_reopened_to_todo_or_backlog_reads_linear():
    store, review = alpha(), alpha()
    review.set_issue_state("s1", "In Review")
    for held in (store, review):
        signed(held)
        settled(held)
    store.set_issue_state("s1", "In Progress")
    assert features.done(first(store)) is True
    store.set_issue_state("s1", "Todo")
    review.set_issue_state("s1", "Backlog")
    assert [features.done(first(held)) for held in (store, review)] == [False, False]


def test_once_linear_reports_done_the_record_retires_and_a_reopen_reads_linear():
    store = alpha()
    signed(store)
    settled(store)
    store.set_issue_state("s1", "Shipped", "completed")
    assert merged.checks(store, [loaded(store)], ME, {}) == []
    store.set_issue_state("s1", "Done")
    retires = [a for a in merged.checks(store, [loaded(store)], ME, {}) if isinstance(a, merged.RetireMerge)]
    for action in retires:
        merged.retire(store, store.issues([action.story])[0])
    store.set_issue_state("s1", "Backlog")
    assert features.done(first(store)) is False
    assert merged.checks(store, [loaded(store)], ME, {}) == []


def test_a_pull_request_at_the_signed_head_on_another_branch_does_not_count():
    store = alpha()
    signed(store)
    store.attach("s1", PR["url"], "Pull request #7", "", {})
    assert found(store, Gh(PR | {"headRefName": "acme-9-other"})) is None


def test_a_custom_started_state_keeps_the_record_and_a_custom_unstarted_state_voids_it():
    store = alpha()
    signed(store)
    settled(store)
    store.set_issue_state("s1", "QA", "started")
    assert features.done(first(store)) is True
    store.set_issue_state("s1", "Ready", "unstarted")
    assert features.done(first(store)) is False
    store.set_issue_state("s1", "Inbox", "triage")
    assert features.done(first(store)) is False


def test_a_refused_retire_costs_no_issues_read_per_pass_while_it_waits(tmp_path: Path):
    fake = alpha()
    signed(fake)
    settled(fake)
    fake.set_issue_state("s1", "Done")
    client = Flaky(fake)
    client.fail = [LinearError("INPUT_ERROR", "refused")] * 100
    store = LinearStore(client, Seeded(fake, tmp_path / "a.db"), clock=client.clock)

    def engine_pass() -> int:
        for action in merged.checks(store, [loaded(fake)], ME, {}):
            merged.retire(store, store.issues([action.story])[0])
        store.flush(lambda _: None)
        return client.names.count("Issues")

    assert [engine_pass() for _ in range(4)] == [1, 1, 1, 1]


def test_a_queued_sign_off_starts_no_merge_check(tmp_path: Path):
    fake = alpha()
    fake.put_record("s1", Record("worktree", "s1", "1", "agent:build", {"branch": "acme-1-one"}))
    client = Flaky(fake)
    client.fail = [LinearError("INPUT_ERROR", "refused")]
    store = LinearStore(client, Seeded(fake, tmp_path / "a.db"), clock=client.clock)
    store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", SIGNED))
    assert [r.kind for r in store.queued_records("s1")] == ["sign-off"]
    assert merged.checks(store, [loaded(fake)], ME, CLONES) == []
