from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deckhand import git, policy, policyfile
from deckhand.policy import Policy
from deckhand.policyfile import Facts
from deckhand.step import Refusal
from tests import origin

REPO = "acme/widgets"
URL = "https://example.test/acme/widgets/pull/3"
PR = {"number": 3, "url": URL, "isDraft": False, "headRefOid": "h"}
FACTS = Facts(["make lint", "make test"], ["infra/**"], ["pypi.org"], design=True)

texts = st.text(st.characters(exclude_categories=("Cs", "Cc")))
facts = st.builds(
    Facts,
    checks=st.lists(texts, max_size=3),
    sensitive_paths=st.lists(texts, max_size=3),
    sandbox_domains=st.lists(
        st.from_regex(r"(\*\.)?[a-z0-9]{1,8}(-[a-z0-9]{1,4})?\.[a-z]{2,5}", fullmatch=True), max_size=3
    ),
    design=st.booleans(),
    admin_merge=st.booleans(),
)


@given(label=texts.filter(bool), chosen=facts)
def test_render_round_trips_through_policy_parse(label: str, chosen: Facts) -> None:
    read = Policy.parse(policyfile.render(label, chosen), "rendered")
    assert read == Policy(
        repository_label=label,
        checks=chosen.checks,
        sensitive_paths=chosen.sensitive_paths,
        sandbox_domains=chosen.sandbox_domains,
        design=chosen.design,
        admin_merge=chosen.admin_merge,
    )
    assert read.tier_tools == {} and read.extra_lenses == {} and read.second_signoff is False


def test_render_comments_every_policy_key() -> None:
    lines = policyfile.render("widgets", FACTS).splitlines()
    for key in policy.KEYS - policy.RETIRED:
        [at] = [n for n, line in enumerate(lines) if re.match(rf"^(# )?{key}( =|\.)", line)]
        above = lines[at - 1]
        assert above.startswith("# ") and not re.match(r"^# \w+( =|\.)", above), key


def test_render_examples_parse_once_uncommented() -> None:
    text = re.sub(r"^# (\w+(\.\w+)? = )", r"\1", policyfile.render("widgets", FACTS), flags=re.MULTILINE)
    read = Policy.parse(text, "uncommented")
    assert read.tier_tools and read.extra_lenses and read.model and read.contract


def test_parse_reads_the_facts() -> None:
    facts = {"checks": ["make test"], "sensitive_paths": [], "sandbox_domains": ["pypi.org"], "design": False}
    text = json.dumps(facts)
    assert policyfile.parse(text) == Facts(checks=["make test"], sandbox_domains=["pypi.org"])
    assert policyfile.parse(json.dumps(facts | {"admin_merge": True})).admin_merge is True


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("not json", "not valid JSON"),
        ("[]", "a JSON object"),
        ('{"checks": [], "sensitive_paths": [], "sandbox_domains": []}', "design is missing"),
        ('{"checks": "make", "sensitive_paths": [], "sandbox_domains": [], "design": true}', "checks must be"),
        ('{"checks": [], "sensitive_paths": [], "sandbox_domains": [], "design": "yes"}', "design must be"),
        ('{"checks": [], "sensitive_paths": [], "sandbox_domains": [], "design": true, "x": 1}', "unknown key x"),
        (
            '{"checks": [], "sensitive_paths": [], "sandbox_domains": [], "design": true, "admin_merge": 1}',
            "admin_merge must be true or false",
        ),
    ],
)
def test_parse_names_the_missing_or_mistyped_key(text: str, rule: str) -> None:
    with pytest.raises(Refusal, match=rule):
        policyfile.parse(text)


class Recorder:
    def __init__(
        self,
        on_origin: bool = False,
        open_pr: bool = False,
        branch: bool = False,
        text: str = "repository_label = 'w'\n",
    ) -> None:
        self.on_origin, self.open_pr, self.branch, self.text = on_origin, open_pr, branch, text
        self.calls: list[tuple[list[str], Path | None]] = []
        self.created = False

    def __call__(self, argv, cwd=None, stdin=None):
        self.calls.append((argv, cwd))
        out, code = "", 0
        if argv[:2] == ["git", "show"]:
            code = 0 if self.on_origin else 128
            out = self.text if self.on_origin else ""
        elif argv[:2] == ["git", "rev-parse"] and f"refs/remotes/origin/{policyfile.BRANCH}" in argv:
            code = 0 if self.branch else 1
        elif argv[:3] == ["gh", "pr", "list"]:
            out = json.dumps([PR] if self.open_pr or self.created else [])
        elif argv[:3] == ["gh", "pr", "create"]:
            self.created = True
        return subprocess.CompletedProcess(argv, code, out, "")

    def writes(self) -> list[list[str]]:
        reads = (["git", "fetch"], ["git", "show"], ["git", "rev-parse"], ["gh", "pr"])
        return [argv for argv, _ in self.calls if argv[:2] not in reads or argv[:3] == ["gh", "pr", "create"]]


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "scratch"
    path.mkdir()
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(path))
    return path


def test_propose_opens_one_pull_request_from_origin_head(tmp_path: Path, scratch: Path) -> None:
    clone = tmp_path / "widgets"
    clone.mkdir()
    runner = Recorder()
    assert policyfile.propose(clone, "text\n", REPO, runner) == URL
    assert runner.writes() == [
        ["git", "worktree", "add", "--detach", str(scratch), "origin/HEAD"],
        ["git", "add", "--force", "--", ".claude/deckhand.toml"],
        ["git", "commit", "-m", "chore: add deckhand policy", "--", ".claude/deckhand.toml"],
        ["git", "push", "origin", "HEAD:refs/heads/deckhand-policy"],
        ["gh", "pr", "create", "--repo", REPO, "--head", "deckhand-policy", "--title", "chore: add deckhand policy",
         "--body", policyfile.BODY],
        ["git", "worktree", "remove", "--force", str(scratch)],
    ]  # fmt: skip
    assert runner.calls[0] == (["git", "fetch", "origin", "--prune"], clone)
    cwds = {tuple(argv[:3]): cwd for argv, cwd in runner.calls}
    assert cwds[("git", "worktree", "add")] == clone and cwds[("git", "commit", "-m")] == scratch
    assert not scratch.exists()


def test_propose_writes_nothing_when_origin_has_the_policy(tmp_path: Path, scratch: Path) -> None:
    runner = Recorder(on_origin=True)
    assert policyfile.propose(tmp_path, "text\n", REPO, runner) == ""
    assert runner.writes() == []


def test_propose_reuses_an_open_pull_request(tmp_path: Path, scratch: Path) -> None:
    runner = Recorder(open_pr=True)
    assert policyfile.propose(tmp_path, "text\n", REPO, runner) == URL
    assert runner.writes() == []


def test_propose_opens_the_pull_request_from_a_branch_already_on_origin(tmp_path: Path, scratch: Path) -> None:
    runner = Recorder(branch=True)
    assert policyfile.propose(tmp_path, "text\n", REPO, runner) == URL
    assert runner.writes() == [
        ["gh", "pr", "create", "--repo", REPO, "--head", "deckhand-policy", "--title", "chore: add deckhand policy",
         "--body", policyfile.BODY],
    ]  # fmt: skip
    rerun = Recorder(branch=True, open_pr=True)
    assert policyfile.propose(tmp_path, "text\n", REPO, rerun) == URL
    assert rerun.writes() == []


def test_state_reads_origin_after_a_fetch(tmp_path: Path) -> None:
    runner = Recorder(on_origin=True)
    policyfile.state(tmp_path, "widgets", REPO, runner)
    assert runner.calls[0] == (["git", "fetch", "origin", "--prune"], tmp_path)


def test_state_names_where_the_policy_stands(tmp_path: Path) -> None:
    assert policyfile.state(tmp_path, "widgets", REPO, Recorder(on_origin=True)) == "on origin"
    assert policyfile.state(tmp_path, "widgets", REPO, Recorder(open_pr=True)) == f"pull request open {URL}"
    assert policyfile.state(tmp_path, "widgets", REPO, Recorder()) == "missing; pass --policy widgets=FILE"


def test_state_refuses_a_policy_on_origin_that_does_not_parse(tmp_path: Path) -> None:
    runner = Recorder(on_origin=True, text="repository_label = 'widgets'\nfront_end = true\n")
    with pytest.raises(Refusal) as refused:
        policyfile.state(tmp_path, "widgets", REPO, runner)
    assert refused.value.rule == f"{tmp_path / policy.FILE}: unknown key front_end"


@pytest.mark.parametrize("ignored", [{}, {".gitignore": ".claude/\n"}])
def test_propose_pushes_the_policy_branch_and_leaves_the_clone_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignored: dict[str, str]
) -> None:
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Acme")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "acme@example.test")
    clone = tmp_path / "widgets"
    origin.publish(clone, {"README.md": "widgets\n", **ignored})
    subprocess.run(["git", "checkout", "--quiet", "-b", "main", "origin/main"], cwd=clone, check=True)
    before = git.head(clone)
    created: list[list[str]] = []

    def runner(argv, cwd=None, stdin=None):
        if argv[0] == "gh":
            if argv[2] == "create":
                created.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps([PR] if created else []), "")
        return git.run(argv, cwd, stdin)

    text = policyfile.render("widgets", FACTS)
    assert policyfile.propose(clone, text, REPO, runner) == URL
    bare = origin.bare_of(clone)
    pushed = subprocess.run(
        ["git", "--git-dir", str(bare), "show", "deckhand-policy:.claude/deckhand.toml"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert pushed == text
    assert git.head(clone) == before and not git.dirty(clone)
    listing = git.call(["git", "worktree", "list", "--porcelain"], clone, git.run).splitlines()
    assert [line for line in listing if line.startswith("worktree ")] == [f"worktree {clone.resolve()}"]
    assert len(created) == 1
