from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from deckhand import commands, contracts, git
from deckhand.features import Feature
from deckhand.policy import ContractTools, Policy
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore
from tests import origin

TEST = 'git rev-parse HEAD; printf "peer=%s label=%s" "$DECKHAND_CONTRACT_PEER" "$DECKHAND_CONTRACT_PEER_LABEL"'
WITH_CONTRACT = f'repository_label = "gadgets"\n[contract]\ngenerate = "make contract"\ntest = \'{TEST}\'\n'
WITHOUT_CONTRACT = 'repository_label = "gadgets"\n'
POLICY = ".claude/deckhand.toml"


def story(id: str, number: int, label: str, state: str = "In Progress") -> dict:
    return {
        "id": id,
        "identifier": f"ACME-{number}",
        "number": number,
        "state": state,
        "labels": [label],
        "team": "acme",
    }


def project() -> dict:
    return {"id": "p", "name": "Feature", "description": "", "start_date": "2026-11-16", "target_date": None}


def store() -> FakeStore:
    found = FakeStore()
    for label in ("widgets", "gadgets", "sprockets", "gizmos"):
        found.add_repository_label("acme", label)
    return found


def worktrees(clone: Path) -> int:
    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=clone, capture_output=True, text=True, check=True
    ).stdout
    return listing.count("worktree ")


def bare_main(clone: Path) -> str:
    bare = origin.bare_of(clone)
    return subprocess.run(
        ["git", "rev-parse", "main"], cwd=bare, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_peers_are_the_other_repositories_across_blocker_edges():
    held = store()
    mine = story("a", 1, "widgets")
    blocker = story("b", 2, "gadgets")
    blocked = story("c", 3, "sprockets")
    same = story("d", 4, "widgets")
    unjoined = story("e", 5, "gizmos")
    canceled = story("f", 6, "gizmos", "Canceled")
    held.relate("b", "a")
    held.relate("a", "c")
    held.relate("a", "d")
    held.relate("a", "f")
    feature = Feature(project(), [mine, blocker, blocked, same, unjoined, canceled])
    assert contracts.peers(held, feature, mine) == ["gadgets", "sprockets"]
    assert contracts.peers(held, feature, same) == []


def test_a_story_labeled_only_outside_the_repositories_is_not_a_peer():
    held = store()
    mine = story("a", 1, "widgets")
    tagged = story("b", 2, "bug")
    held.relate("b", "a")
    assert contracts.peers(held, Feature(project(), [mine, tagged]), mine) == []


def test_this_side_runs_with_an_empty_peer_and_the_labels(tmp_path: Path):
    policy = Policy("widgets", contract=ContractTools("make contract", "make contract-test"))
    found = contracts.own(policy, "widgets", tmp_path, ["gadgets", "sprockets"])
    assert [(c.key, c.run, c.cwd) for c in found] == [
        ("contract.generate", "make contract", tmp_path),
        ("contract.test", "make contract-test", tmp_path),
    ]
    for command in found:
        assert command.env == {
            "DECKHAND_REPOSITORY": str(tmp_path),
            "DECKHAND_CONTRACT_PEER": "",
            "DECKHAND_CONTRACT_PEERS": "gadgets sprockets",
        }


def test_this_side_without_a_contract_table_refuses_naming_the_key(tmp_path: Path):
    with pytest.raises(Refusal) as refused:
        contracts.own(Policy("widgets"), "widgets", tmp_path, ["gadgets"])
    assert refused.value.rule == "contract.test is not set in .claude/deckhand.toml of clone widgets"


def test_the_other_side_runs_at_its_default_branch_against_this_worktree(tmp_path: Path):
    gadgets = tmp_path / "gadgets"
    origin.publish(gadgets, {POLICY: WITHOUT_CONTRACT})
    origin.commit(gadgets, {POLICY: WITH_CONTRACT})
    worktree = tmp_path / "widgets story"
    worktree.mkdir()
    with contracts.other_sides(["gadgets"], {"gadgets": gadgets}, worktree, "widgets") as sides:
        [side] = sides
        assert side.label == "gadgets"
        assert side.commit == bare_main(gadgets)
        assert side.command.key == "contract.test"
        assert side.command.run == TEST
        assert side.command.env == {"DECKHAND_CONTRACT_PEER": str(worktree), "DECKHAND_CONTRACT_PEER_LABEL": "widgets"}
        outcome = commands.run(side.command)
    assert outcome.passed
    assert outcome.tail.splitlines() == [side.commit, f"peer={worktree} label=widgets"]
    assert worktrees(gadgets) == 1


def refused(tmp_path: Path, labels: list[str], clones: dict[str, Path]) -> str:
    with pytest.raises(Refusal) as refusal, contracts.other_sides(labels, clones, tmp_path, "widgets"):
        pass
    return refusal.value.rule


def test_a_peer_without_a_clone_or_key_refuses_and_leaves_no_worktree(tmp_path: Path):
    gadgets = tmp_path / "gadgets"
    origin.publish(gadgets, {POLICY: WITH_CONTRACT})
    rule = refused(tmp_path, ["gadgets", "sprockets"], {"gadgets": gadgets})
    assert rule == (
        "no clone for sprockets in config.toml; checks of a story that crosses to sprockets need it, "
        "so clone that repository and add it"
    )
    assert worktrees(gadgets) == 1


def test_a_peer_that_declares_no_contract_is_not_a_side_and_adds_no_worktree(tmp_path: Path):
    gadgets = tmp_path / "gadgets"
    origin.publish(gadgets, {POLICY: WITHOUT_CONTRACT})
    ran: list[list[str]] = []

    def recording(argv, cwd=None, stdin=None):
        ran.append(argv)
        return git.run(argv, cwd, stdin)

    clones = {"gadgets": gadgets}
    with contracts.other_sides(["gadgets"], clones, tmp_path, "widgets", recording) as sides:
        assert sides == []
    assert [argv for argv in ran if argv[:2] == ["git", "worktree"]] == []


def test_a_peer_whose_policy_is_not_on_origin_is_described(tmp_path: Path):
    gadgets = tmp_path / "gadgets"
    origin.publish(gadgets, {"README.md": "gadgets\n"})
    assert refused(tmp_path, ["gadgets"], {"gadgets": gadgets}) == (
        ".claude/deckhand.toml is not on origin's default branch of clone gadgets; merge the setup pull request"
    )


def test_a_peer_whose_fetch_fails_refuses_naming_the_clone(tmp_path: Path):
    gadgets = tmp_path / "gadgets"
    origin.publish(gadgets, {POLICY: WITH_CONTRACT})
    origin.bare_of(gadgets).rename(tmp_path / "moved.git")
    rule = refused(tmp_path, ["gadgets"], {"gadgets": gadgets})
    assert rule.startswith("cannot fetch origin in clone gadgets for its contract.test: ")
    assert worktrees(gadgets) == 1


def test_an_error_in_the_body_removes_every_worktree(tmp_path: Path):
    gadgets, sprockets = tmp_path / "gadgets", tmp_path / "sprockets"
    origin.publish(gadgets, {POLICY: WITH_CONTRACT})
    origin.publish(sprockets, {POLICY: WITH_CONTRACT.replace("gadgets", "sprockets")})
    clones = {"gadgets": gadgets, "sprockets": sprockets}
    with pytest.raises(ValueError), contracts.other_sides(["gadgets", "sprockets"], clones, tmp_path, "widgets"):
        assert worktrees(gadgets) == worktrees(sprockets) == 2
        raise ValueError
    assert worktrees(gadgets) == worktrees(sprockets) == 1


def crossed_feature() -> tuple[FakeStore, Feature]:
    held = store()
    held.relate("b", "a")
    stories = [story("a", 1, "widgets"), story("b", 2, "gadgets"), story("c", 3, "sprockets")]
    return held, Feature(project(), stories)


def test_a_crossing_to_a_repository_without_the_table_has_no_contract_test():
    held, feature = crossed_feature()
    policies = {"widgets": Policy("widgets", contract=ContractTools("g", "t")), "gadgets": Policy("gadgets")}
    line = "no contract test between gadgets and widgets; gadgets declares no [contract] table"
    assert contracts.untested(held, feature, feature.live[0], policies.get) == [line]
    assert contracts.untested(held, feature, feature.live[1], policies.get) == [line]
    assert contracts.untested(held, feature, feature.live[2], policies.get) == []


def test_a_crossing_where_neither_side_declares_names_both():
    held, feature = crossed_feature()
    policies = {"widgets": Policy("widgets"), "gadgets": Policy("gadgets")}
    assert contracts.untested(held, feature, feature.live[0], policies.get) == [
        "no contract test between gadgets and widgets; gadgets and widgets declare no [contract] table"
    ]


def test_a_crossing_where_both_declare_or_a_policy_is_unknown_names_nothing():
    held, feature = crossed_feature()
    declared = ContractTools("g", "t")
    both = {"widgets": Policy("widgets", contract=declared), "gadgets": Policy("gadgets", contract=declared)}
    assert contracts.untested(held, feature, feature.live[0], both.get) == []
    assert contracts.untested(held, feature, feature.live[0], lambda label: None) == []


def test_lacking_names_the_repositories_whose_policy_has_no_table():
    policies = {"widgets": Policy("widgets", contract=ContractTools("g", "t")), "gadgets": Policy("gadgets")}
    assert contracts.lacking(["widgets", "gadgets", "gizmos"], policies.get) == ["gadgets"]


def test_clone_policies_are_read_from_the_default_branch(tmp_path: Path):
    gadgets = tmp_path / "gadgets"
    origin.publish(gadgets, {POLICY: WITHOUT_CONTRACT})
    (gadgets / POLICY).write_text(WITH_CONTRACT)
    policy_of = contracts.at_clones({"gadgets": gadgets, "gizmos": tmp_path / "gizmos"})
    found = policy_of("gadgets")
    assert found is not None and found.contract is None
    assert policy_of("gizmos") is None and policy_of("sprockets") is None
