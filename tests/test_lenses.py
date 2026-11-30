from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deckhand import answers, lenses
from deckhand import policy as policies
from deckhand.lenses import BRANCH, PLAN, lenses_for
from deckhand.policy import Policy
from deckhand.step import Refusal
from deckhand.tiers import TIERS
from tests.origin import publish

LENSES = Path(__file__).resolve().parent.parent / "skills" / "story" / "lenses"
NONE, DATA_RULE, MULTI_STEP, CONCURRENCY = (TIERS[3], TIERS[2], TIERS[1], TIERS[0])


def policy(**fields) -> Policy:
    return Policy(repository_label="acme-widgets", **fields)


def test_plan_core_five() -> None:
    assert lenses_for("plan", MULTI_STEP, policy()) == [
        "contract",
        "correctness",
        "red-team",
        "tests",
        "input-shape",
    ]


def test_level_1_adds_no_chaos() -> None:
    assert "chaos" not in lenses_for("plan", DATA_RULE, policy())


def test_unknown_stage_refuses() -> None:
    with pytest.raises(Refusal) as refused:
        lenses_for("feature", NONE, policy())
    assert "feature" in refused.value.rule


def test_tier_3_adds_chaos() -> None:
    assert lenses_for("plan", CONCURRENCY, policy())[-1] == "chaos"
    assert "chaos" not in lenses_for("plan", MULTI_STEP, policy())
    assert "chaos" not in lenses_for("branch", CONCURRENCY, policy())


def test_design_adds_the_design_lens_to_branch_review_only() -> None:
    assert "design" in lenses_for("branch", NONE, policy(design=True))
    assert "design" not in lenses_for("branch", NONE, policy())
    assert "design" not in lenses_for("plan", NONE, policy(design=True))


def test_extra_lenses_from_policy() -> None:
    extra = policy(extra_lenses={"branch": ["go-style"], "plan": ["tests"]})
    assert lenses_for("branch", NONE, extra) == [*BRANCH, "go-style"]
    assert lenses_for("plan", NONE, extra) == list(PLAN)


def frontmatter(path: Path) -> dict[str, str]:
    _, head, _ = path.read_text().split("---\n", 2)
    return {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in head.splitlines())}


@pytest.mark.parametrize("name", sorted({*PLAN, *BRANCH, "chaos", "design"}))
def test_lens_file_names_the_contract(name: str) -> None:
    path = LENSES / f"{name}.md"
    text = path.read_text()
    fields = frontmatter(path)
    assert fields["name"] == name
    stages = {s.strip() for s in fields["stage"].split(",")}
    assert stages <= {"plan", "branch"}
    assert (name in PLAN or name == "chaos") == ("plan" in stages)
    assert (name in BRANCH or name == "design") == ("branch" in stages)
    assert "[]" in text
    assert text.isascii()
    assert len(text.split()) < 300


def test_a_project_lens_comes_from_origin(tmp_path: Path) -> None:
    clone = tmp_path / "widgets"
    publish(clone, {".claude/deckhand/lenses/money.md": "origin"})
    (clone / ".claude" / "deckhand" / "lenses" / "money.md").write_text("local")
    found = lenses.path_of("money", clone)
    assert found.read_text() == "origin"
    assert found.is_relative_to(answers.state_dir() / "lenses")


def test_a_project_lens_gone_from_origin_refuses(tmp_path: Path) -> None:
    clone = tmp_path / "widgets"
    publish(clone, {"README.md": "x\n"})
    (clone / ".claude" / "deckhand" / "lenses").mkdir(parents=True)
    (clone / ".claude" / "deckhand" / "lenses" / "money.md").write_text("local")
    with pytest.raises(Refusal, match="the lens money has no file"):
        lenses.path_of("money", clone)


def test_a_project_lens_with_origin_head_unset_refuses_with_that_rule(tmp_path: Path) -> None:
    clone = tmp_path / "widgets"
    publish(clone, {".claude/deckhand/lenses/money.md": "origin"})
    subprocess.run(["git", "remote", "set-head", "origin", "--delete"], cwd=clone, check=True)
    with pytest.raises(Refusal) as refused:
        lenses.path_of("money", clone)
    assert refused.value.rule == f"{clone / lenses.PROJECT / 'money.md'}: {policies.UNSET}"


def test_a_plugin_lens_is_its_own_file(tmp_path: Path) -> None:
    assert lenses.path_of("tests", tmp_path) == LENSES / "tests.md"
