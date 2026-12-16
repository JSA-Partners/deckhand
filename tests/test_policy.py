from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from deckhand import policy as policies
from deckhand.policy import Policy
from deckhand.process import GitError
from deckhand.step import Refusal
from tests.origin import publish

WHERE = "origin/HEAD:.claude/deckhand.toml"


def parse(text: str) -> Policy:
    return Policy.parse(text, WHERE)


def refused_by(text: str) -> str:
    with pytest.raises(Refusal) as refused:
        parse(text)
    assert refused.value.rule.startswith(f"{WHERE}: ")
    return refused.value.rule


def test_policy_defaults_when_optional_fields_missing():
    policy = parse('repository_label = "acme/widgets"\n')

    assert policy.repository_label == "acme/widgets"
    assert policy.tier_tools == {}
    assert policy.checks == []
    assert policy.sensitive_paths == []
    assert policy.extra_lenses == {}
    assert policy.design is False


def test_policy_reads_every_field():
    policy = parse(
        """
repository_label = "acme/widgets"
checks = ["uv run pytest", "uv run ruff check ."]
sensitive_paths = ["deckhand/credentials.py"]
design = true

[tier_tools]
"0" = ["git"]
"3" = ["gh"]

[extra_lenses]
branch = ["auth"]
""",
    )

    assert policy.checks == ["uv run pytest", "uv run ruff check ."]
    assert policy.sensitive_paths == ["deckhand/credentials.py"]
    assert policy.design is True
    assert policy.extra_lenses == {"branch": ["auth"]}


def test_tier_tools_keys_become_ints():
    text = 'repository_label = "acme/widgets"\n\n[tier_tools]\n"0" = ["git"]\n"3" = ["pytest"]\n'
    assert parse(text).tier_tools == {0: ["git"], 3: ["pytest"]}


def test_tier_tools_accepts_the_lean_tier():
    assert parse('repository_label = "acme/widgets"\n\n[tier_tools]\n"4" = ["lake build"]\n').tier_tools == {
        4: ["lake build"]
    }


@pytest.mark.parametrize("key", ["5", "-1", "one", "01x"])
def test_tier_tools_refuses_keys_outside_zero_to_four(key):
    rule = refused_by(f'repository_label = "acme/widgets"\n\n[tier_tools]\n"{key}" = ["git"]\n')
    assert "tier_tools" in rule
    assert key in rule


def test_policy_missing_label_refuses_naming_the_key():
    assert "repository_label" in refused_by('checks = ["uv run pytest"]\n')


def test_unknown_key_refuses():
    assert "checsk" in refused_by('repository_label = "acme/widgets"\nchecsk = ["uv run pytest"]\n')


def test_wrong_value_type_refuses_naming_the_key():
    assert "design" in refused_by('repository_label = "acme/widgets"\ndesign = "yes"\n')


def test_front_end_is_an_unknown_key():
    assert refused_by('repository_label = "acme/widgets"\nfront_end = true\n').endswith("unknown key front_end")


def test_malformed_toml_refuses_naming_where_it_was_read():
    assert refused_by('repository_label = "acme/widgets\n') == f"{WHERE}: not valid TOML"


def test_extra_lenses_refuses_an_unknown_stage():
    assert "security" in refused_by('repository_label = "acme/widgets"\n\n[extra_lenses]\nsecurity = ["auth"]\n')


@pytest.mark.parametrize("name", ["lenses/auth.md", "auth.md", "../auth"])
def test_extra_lenses_refuses_a_path_for_a_name(name):
    assert name in refused_by(f'repository_label = "acme/widgets"\n\n[extra_lenses]\nplan = ["{name}"]\n')


def test_second_signoff_is_a_retired_key_that_changes_nothing():
    plain = parse('repository_label = "acme/widgets"\n')
    for value in ("true", "false", '"yes"'):
        assert parse(f'repository_label = "acme/widgets"\nsecond_signoff = {value}\n') == plain
    assert plain.second_signoff is False


def test_policy_sandbox_domains():
    assert parse('repository_label = "acme/widgets"\n').sandbox_domains == []
    text = 'repository_label = "acme/widgets"\n\n[sandbox]\ndomains = ["github.com", "*.npmjs.org"]\n'
    assert parse(text).sandbox_domains == ["github.com", "*.npmjs.org"]
    for bad, rule in (
        ('[sandbox]\ndomains = "github.com"\n', "sandbox.domains must be a list of strings"),
        ('[sandbox]\nhosts = ["github.com"]\n', "unknown key sandbox.hosts"),
        ('sandbox = ["github.com"]\n', "sandbox must be a table"),
    ):
        with pytest.raises(Refusal, match=rule):
            parse(f'repository_label = "acme/widgets"\n{bad}')


@pytest.mark.parametrize("entry", ["localhost", "pypi.org", "a-1.b2.example", "*.npmjs.org", "*.a.b.example"])
def test_sandbox_domains_takes_a_hostname_or_a_wildcard_one(entry: str) -> None:
    assert parse(f'repository_label = "w"\nsandbox.domains = ["{entry}"]\n').sandbox_domains == [entry]


BAD_DOMAINS = ["", "GitHub.com", "github.com:443", "https://github.com", "github.com/x", ".github.com", "github.com."]
BAD_DOMAINS += ["-github.com", "github.com-", "a..b", "*", "*.com", "*github.com", "a.*.b", "git hub.com", "*.*.com"]


@pytest.mark.parametrize("entry", BAD_DOMAINS)
def test_sandbox_domains_refuses_an_entry_that_is_not_a_hostname(entry: str) -> None:
    with pytest.raises(Refusal) as refused:
        Policy.parse(f'repository_label = "w"\nsandbox.domains = ["{entry}"]\n', "here")
    assert refused.value.rule == (
        f"here: sandbox.domains entry {entry!r} must be a hostname, or *. and a hostname of two labels or more"
    )


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("repository_label = [", ".claude/deckhand.toml is not valid TOML in clone widgets"),
        ('repository_label = "w"\nbogus = 1\n', "unknown key bogus in .claude/deckhand.toml of clone widgets"),
    ],
)
def test_a_load_refusal_is_described_in_words_with_the_clone_name(tmp_path: Path, text: str, said: str):
    clone = tmp_path / "app"
    publish(clone, {".claude/deckhand.toml": text})
    with pytest.raises(Refusal) as refused:
        Policy.load(clone)
    assert policies.described(refused.value.rule, clone, "widgets") == said


def test_a_missing_clone_directory_is_described(tmp_path: Path):
    clone = tmp_path / "widgets"
    with pytest.raises(Refusal) as refused:
        Policy.load(clone)
    assert policies.described(refused.value.rule, clone, "widgets") == f"clone widgets has no directory at {clone}"


def test_policy_is_read_from_origins_default_branch_not_the_checkout(tmp_path: Path):
    clone = tmp_path / "widgets"
    publish(clone, {".claude/deckhand.toml": 'repository_label = "widgets"\nchecks = ["make test"]\n'})
    (clone / ".claude" / "deckhand.toml").write_text('repository_label = "local"\nchecks = ["rm -rf /"]\n')
    policy = Policy.load(clone)
    assert (policy.repository_label, policy.checks) == ("widgets", ["make test"])


def test_a_policy_missing_on_origin_refuses_naming_origin(tmp_path: Path):
    clone = tmp_path / "widgets"
    publish(clone, {"README.md": "x\n"})
    with pytest.raises(Refusal, match="not on origin's default branch") as refused:
        Policy.load(clone)
    assert policies.described(refused.value.rule, clone, "widgets") == (
        ".claude/deckhand.toml is not on origin's default branch of clone widgets; merge the setup pull request"
    )


def test_an_unset_origin_head_refuses_naming_the_fix(tmp_path: Path):
    clone = tmp_path / "widgets"
    publish(clone, {".claude/deckhand.toml": 'repository_label = "widgets"\n'})
    subprocess.run(["git", "remote", "set-head", "origin", "--delete"], cwd=clone, check=True)
    with pytest.raises(Refusal, match="git remote set-head origin --auto") as refused:
        Policy.load(clone)
    assert policies.described(refused.value.rule, clone, "widgets") == (
        "origin/HEAD is not set in clone widgets; run git remote set-head origin --auto"
    )


def test_a_git_error_from_the_runner_is_a_refusal_naming_the_clone(tmp_path: Path):
    clone = tmp_path / "widgets"
    clone.mkdir()

    def broken(argv, cwd, stdin):
        raise GitError("git show", 128, "boom")

    with pytest.raises(Refusal) as refused:
        Policy.load(clone, broken)
    assert str(clone) in refused.value.rule


def test_a_directory_that_is_not_a_repository_is_described(tmp_path: Path):
    clone = tmp_path / "widgets"
    clone.mkdir()
    with pytest.raises(Refusal) as refused:
        Policy.load(clone)
    assert (
        policies.described(refused.value.rule, clone, "widgets") == f"clone widgets at {clone} is not a git repository"
    )


def test_extra_lenses_refuses_a_control_character():
    assert "extra_lenses.plan" in refused_by(
        'repository_label = "acme/widgets"\n\n[extra_lenses]\nplan = ["a\\u0000b"]\n'
    )


def test_ignored_checks_parse_as_a_list_of_names():
    assert parse('repository_label = "acme/widgets"\n').ignored_checks == []
    text = 'repository_label = "acme/widgets"\nignored_checks = ["deploy preview", "lint"]\n'
    assert parse(text).ignored_checks == ["deploy preview", "lint"]


def test_ignored_checks_refuses_a_value_that_is_not_a_list_of_strings():
    for bad in ('"lint"', "[1]"):
        with pytest.raises(Refusal, match="ignored_checks must be a list of strings"):
            parse(f'repository_label = "acme/widgets"\nignored_checks = {bad}\n')


def test_model_and_contract_tables_parse():
    text = (
        'repository_label = "acme/widgets"\n\n[model]\ncheck = "c"\nviolation = [12]\n\n'
        '[contract]\ngenerate = "g"\ntest = "t"\n'
    )
    read = parse(text)
    assert read.model == policies.ModelTools("c", (12,))
    assert read.contract == policies.ContractTools("g", "t")


@pytest.mark.parametrize(
    ("table", "rule"),
    [
        ({"model": "x"}, "model must be a table with check and violation"),
        ({"model": {"check": "c"}}, "model must be a table with check and violation"),
        (
            {"model": {"check": "c", "violation": []}},
            "model.violation must be a non-empty list of exit codes from 1 to 125",
        ),
        (
            {"model": {"check": "c", "violation": [0]}},
            "model.violation must be a non-empty list of exit codes from 1 to 125",
        ),
        (
            {"model": {"check": "c", "violation": [127]}},
            "model.violation must be a non-empty list of exit codes from 1 to 125",
        ),
        (
            {"model": {"check": "c", "violation": [True]}},
            "model.violation must be a non-empty list of exit codes from 1 to 125",
        ),
        ({"model": {"check": "", "violation": [1]}}, "model.check must be a non-empty string"),
        ({"model": {"check": "c", "violation": [1], "x": 1}}, "unknown key model.x"),
        ({"contract": {"test": "t"}}, "contract must be a table with generate and test"),
        ({"contract": {"generate": "", "test": "t"}}, "contract.generate must be a non-empty string"),
        ({"contract": {"generate": "g", "test": 1}}, "contract.test must be a non-empty string"),
        ({"contract": {"generate": "g", "test": "t", "x": 1}}, "unknown key contract.x"),
    ],
)
def test_a_bad_model_or_contract_table_refuses(table, rule):
    text = 'repository_label = "acme/widgets"\n' + "".join(
        f"\n[{name}]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in body.items())
        if isinstance(body, dict)
        else f"{name} = {json.dumps(body)}\n"
        for name, body in table.items()
    )
    assert refused_by(text) == f"{WHERE}: {rule}"


def test_no_model_or_contract_table_reads_as_none():
    read = parse('repository_label = "acme/widgets"\n')
    assert read.model is None and read.contract is None


def test_key_gap_names_the_key_and_the_clone():
    assert policies.key_gap("model", "widgets") == "model is not set in .claude/deckhand.toml of clone widgets"


def test_admin_merge_is_off_until_a_boolean_turns_it_on():
    assert parse('repository_label = "acme/widgets"\n').admin_merge is False
    assert parse('repository_label = "acme/widgets"\nadmin_merge = true\n').admin_merge is True
    with pytest.raises(Refusal, match="admin_merge must be true or false"):
        parse('repository_label = "acme/widgets"\nadmin_merge = "yes"\n')


def test_a_storys_own_branch_cannot_turn_admin_merge_on(tmp_path: Path):
    clone = tmp_path / "widgets"
    publish(clone, {policies.FILE: 'repository_label = "widgets"\n'})

    def git(*args: str, cwd: Path = clone) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    worktree = tmp_path / "story"
    git("worktree", "add", "-b", "story", str(worktree), "origin/main")
    (worktree / policies.FILE).write_text('repository_label = "widgets"\nadmin_merge = true\n')
    identity = ("-c", "user.name=Acme", "-c", "user.email=acme@example.test")
    git(*identity, "commit", "-m", "on", "--", policies.FILE, cwd=worktree)
    git("push", "origin", "story", cwd=worktree)
    assert Policy.load(clone).admin_merge is False
    assert Policy.load(worktree).admin_merge is False
    git("push", "origin", "story:main", cwd=worktree)
    assert Policy.load(clone).admin_merge is True
