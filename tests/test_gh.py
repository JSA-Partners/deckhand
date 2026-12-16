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


def test_merge_pinned_by_admin_keeps_the_pin() -> None:
    fake = Fake()
    gh.merge_pinned(7, REPO, "abc", fake, admin=True)
    assert fake.argvs == [
        ["gh", "pr", "merge", "7", "--repo", REPO, "--squash", "--match-head-commit", "abc", "--admin"]
    ]


@pytest.mark.parametrize(
    "said",
    [
        "X Pull request acme/widgets#7 is not mergeable: the base branch policy prohibits the merge.\n"
        "To have the pull request merged after all the requirements have been met, add the `--auto` flag.\n"
        "To use administrator privileges to immediately merge the pull request, add the `--admin` flag.\n",
        "X Pull request acme/widgets#7 is not mergeable: the head branch is not up to date with the base branch.\n",
        'GraphQL: Repository rule violations found\n\nRequired status check "lint" is expected.\n (mergePullRequest)',
        "GraphQL: At least 1 approving review is required by reviewers with write access. (mergePullRequest)",
        'GraphQL: Required status check "lint" is expected. (mergePullRequest)',
    ],
)
def test_merge_pinned_maps_a_rule_to_its_own_error(said: str) -> None:
    with pytest.raises(gh.RuleBlocked):
        gh.merge_pinned(7, REPO, "abc", Fake((1, "", said)))


PULL = {
    "state": "open",
    "draft": False,
    "mergeable": True,
    "head": {"sha": "abc"},
    "base": {"ref": "main", "repo": {"default_branch": "main"}},
}


def test_target_reads_where_a_pull_request_merges() -> None:
    fake = Fake((0, json.dumps(PULL), ""))
    assert gh.target(7, REPO, fake) == gh.Target("main", "main", "abc", ready=True, mergeable=True)
    assert fake.argvs == [["gh", "api", "repos/acme/widgets/pulls/7"]]
    for changed in ({"draft": True}, {"state": "closed"}):
        assert not gh.target(7, REPO, Fake((0, json.dumps(PULL | changed), ""))).ready
    for unsure in (None, False):
        assert not gh.target(7, REPO, Fake((0, json.dumps(PULL | {"mergeable": unsure}), ""))).mergeable


def required(*checks: dict) -> dict:
    return {"type": "required_status_checks", "parameters": {"required_status_checks": list(checks)}}


def protected(**checks: object) -> str:
    return json.dumps({"protection": {"enabled": bool(checks), "required_status_checks": checks}})


def test_rules_join_every_ruleset_page_and_classic_protection() -> None:
    first = [{"type": "deletion"}, required({"context": "lint", "integration_id": 5}), {"type": "workflows"}]
    second = [required({"context": "unit"}), {"type": "pull_request", "parameters": {}}]
    classic = protected(contexts=["unit", "old"], checks=[{"context": "unit", "app_id": -1}])
    fake = Fake((0, json.dumps([first, second]), ""), (0, classic, ""))
    rules = gh.rules(REPO, "release/1", fake)
    assert rules.checks == frozenset({("lint", 5), ("unit", None), ("old", None)})
    assert rules.unheld == ["workflows"]
    assert fake.argvs == [
        ["gh", "api", "--paginate", "--slurp", "repos/acme/widgets/rules/branches/release%2F1?per_page=100"],
        ["gh", "api", "repos/acme/widgets/branches/release%2F1"],
    ]


@pytest.mark.parametrize(
    "replies",
    [
        [(1, "", "HTTP 403")],
        [(0, "[[]]", ""), (1, "", "HTTP 502")],
        [(0, "not json", "")],
        [(0, '{"message": "x"}', "")],
        [(0, json.dumps([[{"type": "required_status_checks"}]]), ""), (0, protected(), "")],
        [(0, "[[]]", ""), (0, "{}", "")],
    ],
)
def test_rules_that_cannot_be_read_raise(replies: list[tuple[int, str, str]]) -> None:
    with pytest.raises(gh.GhError):
        gh.rules(REPO, "main", Fake(*replies))


def run_of(n: int, name: str, conclusion: str | None, app: int = 5) -> dict:
    status = "completed" if conclusion else "in_progress"
    return {"id": n, "name": name, "status": status, "conclusion": conclusion, "app": {"id": app}}


def test_reported_reads_every_check_and_status_on_one_commit() -> None:
    first = {"check_runs": [run_of(1, "lint", "success"), run_of(2, "unit", None), run_of(3, "docs", "skipped")]}
    second = {"check_runs": [run_of(4, "lint", "timed_out", app=6)]}
    statuses = {"statuses": [{"context": "deploy", "state": "success"}, {"context": "scan", "state": "error"}]}
    fake = Fake((0, json.dumps([first, second]), ""), (0, json.dumps([statuses]), ""))
    assert gh.reported(REPO, "abc", fake) == [
        gh.Reported("lint", 5, "pass"),
        gh.Reported("unit", 5, "pending"),
        gh.Reported("docs", 5, "skipping"),
        gh.Reported("lint", 6, "fail"),
        gh.Reported("deploy", None, "pass"),
        gh.Reported("scan", None, "fail"),
    ]
    assert fake.argvs == [
        ["gh", "api", "--paginate", "--slurp", "repos/acme/widgets/commits/abc/check-runs?per_page=100"],
        ["gh", "api", "--paginate", "--slurp", "repos/acme/widgets/commits/abc/status?per_page=100"],
    ]


def test_reported_drops_only_a_canceled_run_a_later_one_replaced() -> None:
    runs = [run_of(1, "lint", "cancelled"), run_of(2, "lint", "success"), run_of(3, "unit", "cancelled")]
    runs += [run_of(4, "docs", "failure"), run_of(5, "docs", "success")]
    fake = Fake((0, json.dumps([{"check_runs": runs}]), ""), (0, '[{"statuses": []}]', ""))
    found = [(r.name, r.bucket) for r in gh.reported(REPO, "abc", fake)]
    assert found == [("lint", "pass"), ("unit", "fail"), ("docs", "fail"), ("docs", "pass")]


def test_default_file_reads_the_raw_file_github_serves_on_the_default_branch() -> None:
    fake = Fake((0, "design = true\n", ""))
    assert gh.default_file(REPO, ".claude/deckhand.toml", fake) == "design = true\n"
    raw = "Accept: application/vnd.github.raw+json"
    assert fake.argvs == [["gh", "api", "-H", raw, "repos/acme/widgets/contents/.claude/deckhand.toml"]]
