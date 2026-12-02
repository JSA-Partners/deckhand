from __future__ import annotations

import json
import subprocess
from pathlib import Path

from deckhand import cuts, features, merged, order
from deckhand.actions import SettleMerge
from deckhand.features import FEATURE_LABEL
from deckhand.ops import create_id
from deckhand.records import Record
from deckhand.store.fake import FakeStore

P1 = create_id("ACME:Alpha", "feature")
ME = "viewer-1"
PR = {"number": 7, "url": "https://github.com/acme/widgets/pull/7", "state": "MERGED", "headRefOid": "c2"}
CLONES = {"widgets": Path("/w/widgets")}


def alpha() -> FakeStore:
    store = FakeStore()
    store.create_project(P1, "ACME", "Alpha", "", [FEATURE_LABEL])
    store.set_project_dates(P1, "2026-11-16", "2026-11-23")
    store.create_issue("s1", "ACME", "One", "Outcome.", P1, ["widgets"])
    store.create_issue("s2", "ACME", "Two", "Outcome.", P1, ["widgets"])
    store.relate("s1", "s2")
    store.assign("s1", ME)
    return store


def signed(store: FakeStore) -> None:
    store.put_record("s1", Record("sign-off", "s1", "c2:v", "person:s", {"answer": "Sign off", "by": ME}))
    store.put_record("s1", Record("worktree", "s1", "1", "agent:build", {"branch": "acme-1-one"}))


def loaded(store: FakeStore) -> features.Feature:
    return features.of_project(store, "ACME", P1)


class Gh:
    def __init__(self, found: dict | None) -> None:
        self.found, self.argvs = found, []

    def __call__(self, argv, cwd=None, stdin=None):
        self.argvs.append(argv)
        out = json.dumps(self.found if argv[2] == "view" else [self.found] if self.found else [])
        return subprocess.CompletedProcess(argv, 0, out, "")


def test_a_merge_github_reports_keeps_linears_state_and_reads_as_finished():
    store = alpha()
    merged.settle(store, store.issues(["s1"])[0], PR)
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
    store.set_issue_state("s1", "Done")
    merged.settle(store, store.issues(["s1"])[0], PR)
    assert features.MERGED not in loaded(store).live[0]


def test_settle_writes_the_record_and_the_link_once():
    store = alpha()
    story = store.issues(["s1"])[0]
    merged.settle(store, story, PR)
    written = list(store.writes)
    merged.settle(store, story, PR)
    assert store.writes == written
    assert [(w[0], w[1]) for w in written if w[0] == "attach"] == [("attach", "s1")]
    assert [w for w in written if w[0] == "set_issue_state"] == []


def test_find_asks_by_the_linked_pull_request_first_then_by_the_branch():
    store, shell = alpha(), Gh(PR)
    story = store.issues(["s1"])[0]
    assert merged.find(store, story, "acme-1-one", "acme/widgets", shell) == PR
    assert shell.argvs[-1][:4] == ["gh", "pr", "list", "--repo"]
    store.attach("s1", PR["url"], "Pull request #7", "", {})
    assert merged.find(store, story, "acme-1-one", "acme/widgets", shell) == PR
    assert shell.argvs[-1][:4] == ["gh", "pr", "view", "7"]
    assert merged.find(store, story, "acme-1-one", "acme/widgets", Gh(PR | {"state": "OPEN"})) is None


def test_checks_names_only_my_signed_stories_linear_has_not_finished():
    store = alpha()
    assert merged.checks([loaded(store)], ME, CLONES) == []
    signed(store)
    expected = SettleMerge("merged:ACME-1", "s1", "ACME-1", CLONES["widgets"], "acme-1-one")
    assert merged.checks([loaded(store)], ME, CLONES) == [expected]
    assert merged.checks([loaded(store)], "viewer-2", CLONES) == []
    merged.settle(store, store.issues(["s1"])[0], PR)
    assert merged.checks([loaded(store)], ME, CLONES) == []
