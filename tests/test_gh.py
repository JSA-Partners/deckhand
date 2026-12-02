from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from deckhand import gh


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


PR = {"number": 7, "url": "u", "isDraft": True, "headRefOid": "h"}
REPO = "acme/widgets"


def test_pr_for_returns_first_or_none() -> None:
    fake = Fake((0, json.dumps([PR]), ""), (0, "[]", ""))
    assert gh.pr_for("b", REPO, fake) == PR
    assert gh.pr_for("b", REPO, fake) is None
    assert fake.argvs[0] == [
        "gh", "pr", "list", "--repo", REPO, "--head", "b", "--state", "open",
        "--json", "number,url,isDraft,headRefOid,mergeable", "--limit", "1",
    ]  # fmt: skip


def test_ensure_pr_creates_a_draft_when_missing() -> None:
    fake = Fake((0, "[]", ""), (0, "", ""), (0, json.dumps([PR]), ""))
    assert gh.ensure_pr("b", REPO, "T", "B", True, fake) == PR
    assert fake.argvs[1] == [
        "gh", "pr", "create", "--repo", REPO, "--draft", "--head", "b", "--title", "T",
        "--body", "B",
    ]  # fmt: skip


def test_ensure_pr_creates_a_ready_one_when_not_a_draft() -> None:
    fake = Fake((0, "[]", ""), (0, "", ""), (0, json.dumps([PR]), ""))
    assert gh.ensure_pr("b", REPO, "T", "B", False, fake) == PR
    assert fake.argvs[1] == ["gh", "pr", "create", "--repo", REPO, "--head", "b", "--title", "T", "--body", "B"]


def test_ensure_pr_reuses_an_open_one() -> None:
    fake = Fake((0, json.dumps([PR]), ""))
    assert gh.ensure_pr("b", REPO, "T", "B", True, fake) == PR
    assert len(fake.calls) == 1


def test_close_pr_closes_the_open_draft_by_its_number() -> None:
    fake = Fake((0, json.dumps([PR]), ""))
    assert gh.close_pr("b", REPO, fake) == PR
    assert fake.argvs[1:] == [["gh", "pr", "close", "7", "--repo", REPO]]


def test_close_pr_leaves_a_pull_request_that_is_not_a_draft() -> None:
    fake = Fake((0, json.dumps([PR | {"isDraft": False}]), ""))
    assert gh.close_pr("b", REPO, fake) == PR | {"isDraft": False}
    assert [argv[:3] for argv in fake.argvs] == [["gh", "pr", "list"]]


def test_close_pr_with_none_open_closes_nothing() -> None:
    fake = Fake((0, "[]", ""))
    assert gh.close_pr("b", REPO, fake) is None
    assert [argv[:3] for argv in fake.argvs] == [["gh", "pr", "list"]]


def test_mark_ready_argv() -> None:
    fake = Fake()
    gh.mark_ready(7, REPO, fake)
    assert fake.argvs == [["gh", "pr", "ready", "7", "--repo", REPO]]


def test_mark_draft_argv() -> None:
    fake = Fake()
    gh.mark_draft(7, REPO, fake)
    assert fake.argvs == [["gh", "pr", "ready", "7", "--repo", REPO, "--undo"]]


def rows(*pairs: tuple[str, str]) -> tuple[int, str, str]:
    return 0, json.dumps([{"name": n, "bucket": b} for n, b in pairs]), ""


@pytest.mark.parametrize(
    ("reply", "state", "failing"),
    [
        (rows(("a", "pass"), ("b", "skipping")), "pass", []),
        (rows(("a", "pass"), ("b", "pending")), "pending", []),
        (rows(("a", "fail"), ("b", "pending"), ("c", "cancel")), "fail", ["a", "c"]),
        ((8, json.dumps([{"name": "a", "bucket": "pending"}]), ""), "pending", []),
        (rows(("a", "neutral"), ("b", "skipping")), "pass", []),
        ((1, "", "no checks reported on the 'b' branch"), "pass", []),
        ((0, "[]", ""), "pass", []),
    ],
)
def test_checks_states(reply, state, failing) -> None:
    fake = Fake(reply)
    result = gh.checks(7, REPO, fake)
    assert (result.state, result.failing) == (state, failing)
    assert fake.argvs == [["gh", "pr", "checks", "7", "--repo", REPO, "--json", "name,bucket"]]


def test_checks_reads_every_check_not_only_required() -> None:
    fake = Fake(rows(("required", "pass"), ("optional", "fail")))
    assert gh.checks(7, REPO, fake) == gh.Checks("fail", ["optional"])
    assert "--required" not in fake.argvs[0]


def test_checks_other_failure_raises() -> None:
    with pytest.raises(gh.GhError):
        gh.checks(7, REPO, Fake((1, "", "HTTP 502")))


def test_merge_pinned_argv() -> None:
    fake = Fake()
    gh.merge_pinned(7, REPO, "abc", fake)
    assert fake.argvs == [["gh", "pr", "merge", "7", "--repo", REPO, "--squash", "--match-head-commit", "abc"]]


def test_merge_pinned_maps_head_moved() -> None:
    fake = Fake((1, "", "X Pull request is not mergeable: Head branch was modified"))
    with pytest.raises(gh.HeadMoved):
        gh.merge_pinned(7, REPO, "abc", fake)


def test_merge_pinned_maps_not_mergeable_to_a_conflict() -> None:
    with pytest.raises(gh.Conflict):
        gh.merge_pinned(7, REPO, "abc", Fake((1, "", "X Pull request is not mergeable")))


def test_merge_pinned_other_failure_is_gh_error() -> None:
    with pytest.raises(gh.GhError) as caught:
        gh.merge_pinned(7, REPO, "abc", Fake((1, "", "HTTP 502: Bad Gateway")))
    assert not isinstance(caught.value, (gh.HeadMoved, gh.Conflict))


def test_repo_name_reads_name_with_owner() -> None:
    fake = Fake((0, json.dumps({"nameWithOwner": REPO}), ""))
    assert gh.repo_name(Path("/clone"), fake) == REPO
    assert fake.calls == [(["gh", "repo", "view", "--json", "nameWithOwner"], Path("/clone"), None)]


@pytest.mark.parametrize("out", ["not json ghp_SECRET", "{}", "null", "[]", '{"nameWithOwner": 5}'])
def test_repo_name_refuses_a_malformed_answer_without_echoing_it(out: str) -> None:
    with pytest.raises(gh.GhError) as caught:
        gh.repo_name(Path("/clone"), Fake((0, out, "")))
    assert str(caught.value) == "gh repo view failed with exit code 0: its answer holds no nameWithOwner"


def test_gh_error_carries_no_secret() -> None:
    fake = Fake((1, "", "bad credentials ghp_SECRET123 and lin_api_SECRET456"))
    with pytest.raises(gh.GhError) as caught:
        gh.mark_ready(7, REPO, fake)
    assert "SECRET" not in str(caught.value)


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["gh", "pr"], 120), FileNotFoundError("gh")])
@pytest.mark.parametrize("call", [lambda: gh.mark_ready(7, REPO), lambda: gh.checks(7, REPO)])
def test_default_runner_failures_become_gh_error(error: Exception, call, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(gh.GhError):
        call()


def test_checks_drop_an_ignored_name_before_deciding() -> None:
    rows = json.dumps([{"name": "deploy", "bucket": "fail"}, {"name": "lint", "bucket": "pending"}])
    assert gh.checks(7, REPO, Fake((0, rows, "")), ["deploy", "lint"]) == gh.Checks("pass")
    assert gh.checks(7, REPO, Fake((0, rows, "")), ["deploy"]) == gh.Checks("pending")
    assert gh.checks(7, REPO, Fake((0, rows, "")), ["Deploy"]) == gh.Checks("fail", ["deploy"])
