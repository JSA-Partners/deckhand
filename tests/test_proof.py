from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from deckhand import models, proof
from deckhand.commands import Command, Outcome
from deckhand.contracts import Side
from deckhand.policy import ContractTools, ModelTools, Policy
from deckhand.records import Record
from deckhand.step import Refusal
from tests.test_models import layout, member, model, shape, with_model

TOOLS = ModelTools("check the model", (12,))
FILES = shape()["files"]


def policy(**over: object) -> Policy:
    found: dict = {
        "repository_label": "widgets",
        "checks": ["make lint"],
        "tier_tools": {1: ["ruff"], 3: ["tlc"], 4: ["lake build"]},
        "model": TOOLS,
    }
    return Policy(**(found | over))


def data_rule(story: str, answer: str | None) -> list[Record]:
    tier = {"answer": "x", "fact": "data_rule", "level": 1, "algorithm": True}
    found = [Record("tier", story, "v1", "agent:stories", tier)]
    if answer is not None:
        found.append(Record("lean", story, "v1", "person:s", {"answer": answer}))
    return found


def lean_plan(tmp_path: Path, answer: str | None, **over: object) -> proof.Plan:
    stories = [member("a", 1)]
    store, feature = layout(stories, {})
    feature.records["a"] = data_rule("a", answer)
    return proof.plan(policy(**over), store, feature, stories[0], tmp_path)


def test_a_tier_four_story_runs_lean_commands_after_its_checks(tmp_path: Path):
    found = lean_plan(tmp_path, "Prove it in Lean")
    assert [c.key for c in found.commands] == ["checks", "tier_tools.1", "tier_tools.4"]
    assert [c.run for c in found.commands] == ["make lint", "ruff", "lake build"]
    assert [c.scrubbed for c in found.commands] == [False, True, True]
    assert all(c.cwd == tmp_path for c in found.commands)
    assert found.gaps == [] and found.models == {}


def test_a_not_needed_answer_adds_no_tier_four_command(tmp_path: Path):
    for answer in ("Not needed", None):
        assert [c.key for c in lean_plan(tmp_path, answer).commands] == ["checks", "tier_tools.1"]


def test_a_lean_answer_on_a_story_not_marked_algorithm_adds_nothing(tmp_path: Path):
    stories = [member("a", 1)]
    store, feature = layout(stories, {})
    feature.records["a"] = data_rule("a", "Prove it in Lean")
    feature.records["a"][0] = dataclasses.replace(
        feature.records["a"][0], data=feature.records["a"][0].data | {"algorithm": False}
    )
    found = proof.plan(policy(tier_tools={1: ["ruff"]}), store, feature, stories[0], tmp_path)
    assert ([c.key for c in found.commands], found.gaps, found.lean) == (["checks", "tier_tools.1"], [], False)


def test_a_lean_command_already_at_the_tier_runs_once(tmp_path: Path):
    found = lean_plan(tmp_path, "Prove it in Lean", tier_tools={1: ["ruff", "lake build"], 4: ["lake build"]})
    assert [(c.key, c.run) for c in found.commands][1:] == [("tier_tools.1", "ruff"), ("tier_tools.1", "lake build")]


def test_lean_without_tier_tools_four_is_a_gap_naming_the_key(tmp_path: Path):
    found = lean_plan(tmp_path, "Prove it in Lean", tier_tools={1: ["ruff"]})
    assert found.gaps == ["tier_tools.4 is not set in .claude/deckhand.toml of clone widgets"]
    assert lean_plan(tmp_path, "Not needed", tier_tools={1: ["ruff"]}).gaps == []


def two_repositories() -> tuple:
    stories = [member("a", 1, "gadgets"), member("b", 2), member("c", 3), member("d", 4, "gadgets")]
    store, feature = layout(stories, {"c": 3, "d": 3})
    with_model(feature, "c", model())
    with_model(feature, "d", model(states=["d only"]))
    return store, feature, stories


def test_a_skeleton_carries_every_model_of_its_repository(tmp_path: Path):
    store, feature, stories = two_repositories()
    carried = {s["identifier"]: proof.plan(policy(), store, feature, s, tmp_path).models for s in stories}
    assert carried == {
        "ACME-1": {"ACME-4": model(states=["d only"])},
        "ACME-2": {"ACME-3": model()},
        "ACME-3": {"ACME-3": model()},
        "ACME-4": {"ACME-4": model(states=["d only"])},
    }


def test_a_model_to_run_without_a_model_checker_is_a_gap(tmp_path: Path):
    store, feature, stories = two_repositories()
    assert proof.plan(policy(model=None), store, feature, stories[1], tmp_path).gaps == [
        "model.check is not set in .claude/deckhand.toml of clone widgets"
    ]
    assert proof.plan(policy(model=None), store, feature, stories[1], tmp_path).commands[0].key == "checks"


def committed(worktree: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (worktree / path).parent.mkdir(parents=True, exist_ok=True)
        (worktree / path).write_bytes(text.encode("utf-8"))


def carried_by_b(worktree: Path) -> proof.Plan:
    store, feature, stories = two_repositories()
    return proof.plan(policy(), store, feature, stories[1], worktree)


def test_model_runs_happen_outside_the_worktree(tmp_path: Path):
    worktree = tmp_path / "worktree"
    committed(worktree, FILES)
    ran: list[Command] = []

    def runner(command: Command) -> Outcome:
        ran.append(command)
        assert command.cwd.is_dir() and (command.cwd / "spec" / "Lock.cfg").read_text() == "all"
        return Outcome(command, 0, "")

    found = carried_by_b(worktree)
    outcomes = proof.run(found, policy(), worktree, runner, status(lambda: False))
    assert [o.command.key for o in outcomes] == ["checks", "model.check"]
    [checked] = [c for c in ran if c.key == "model.check"]
    assert not checked.cwd.is_relative_to(worktree) and not checked.cwd.exists()
    assert (checked.run, checked.expect) == ("check the model", (0,))
    assert checked.env["DECKHAND_REPOSITORY"] == str(worktree)
    assert "DECKHAND_INVARIANT" not in checked.env


def test_the_first_failure_stops_the_run(tmp_path: Path):
    worktree = tmp_path / "worktree"
    committed(worktree, FILES)
    found = carried_by_b(worktree)
    outcomes = proof.run(found, policy(), worktree, lambda c: Outcome(c, 1, "boom"))
    assert [o.command.key for o in outcomes] == ["checks"]


def test_a_model_file_that_differs_is_drift(tmp_path: Path):
    worktree = tmp_path / "worktree"
    found = carried_by_b(worktree)
    line = "{} in the worktree differs from the approved model of ACME-3; run build apply ACME-2 models and commit it"
    assert proof.drift(worktree, found) == [line.format(path) for path in sorted(FILES)]
    committed(worktree, FILES)
    assert proof.drift(worktree, found) == []
    (worktree / "spec" / "A.cfg").write_text("A changed")
    (worktree / "spec" / "B.cfg").write_bytes(b"B\r\n")
    committed(worktree, {"spec/Lock.cfg": "all\r\n"})
    assert proof.drift(worktree, found) == [line.format(p) for p in ("spec/A.cfg", "spec/B.cfg", "spec/Lock.cfg")]


def test_a_symlink_at_a_model_path_is_drift(tmp_path: Path):
    worktree = tmp_path / "worktree"
    committed(worktree, FILES)
    (tmp_path / "elsewhere").write_text("A")
    (worktree / "spec" / "A.cfg").unlink()
    (worktree / "spec" / "A.cfg").symlink_to(tmp_path / "elsewhere")
    assert proof.drift(worktree, carried_by_b(worktree)) == [
        "spec/A.cfg in the worktree differs from the approved model of ACME-3;"
        " run build apply ACME-2 models and commit it"
    ]


def test_ready_refuses_on_a_gap_or_drift(tmp_path: Path):
    worktree = tmp_path / "worktree"
    with pytest.raises(Refusal, match=r"^spec/A\.cfg in the worktree differs"):
        proof.ready(carried_by_b(worktree), worktree)
    committed(worktree, FILES)
    proof.ready(carried_by_b(worktree), worktree)
    with pytest.raises(Refusal, match=r"^tier_tools\.4 is not set"):
        proof.ready(lean_plan(worktree, "Prove it in Lean", tier_tools={}), worktree)


def test_write_puts_every_carried_file_in_the_worktree_verbatim(tmp_path: Path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    found = carried_by_b(worktree)
    assert proof.write(worktree, found) == sorted(FILES)
    assert {p: (worktree / p).read_bytes() for p in FILES} == {p: t.encode("utf-8") for p, t in FILES.items()}
    assert proof.drift(worktree, found) == []


def test_write_refuses_a_path_that_leaves_the_worktree(tmp_path: Path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (tmp_path / "outside").mkdir()
    (worktree / "spec").symlink_to(tmp_path / "outside")
    with pytest.raises(Refusal, match="^spec/A.cfg is not a file inside the worktree"):
        proof.write(worktree, carried_by_b(worktree))
    assert list((tmp_path / "outside").iterdir()) == []


def test_write_refuses_a_story_that_carries_no_model(tmp_path: Path):
    with pytest.raises(Refusal, match="^ACME-1 carries no model$"):
        proof.write(tmp_path, lean_plan(tmp_path, None))


def test_context_lists_paths_and_the_own_model_never_the_text(tmp_path: Path):
    worktree = tmp_path / "worktree"
    store, feature, stories = two_repositories()
    found = proof.plan(policy(), store, feature, stories[2], worktree)
    drifted = proof.drift(worktree, found)
    facts = proof.context(found, drifted)
    assert facts["tools"] == [{"key": "tier_tools.3", "command": "tlc"}]
    assert facts["models"] == {"ACME-3": sorted(FILES)}
    assert facts["drift"] == drifted
    assert facts["model"] == {
        "states": ["holder: none, p1 or p2"],
        "invariants": [{"name": "A", "says": "One writer at a time."}, {"name": "B", "says": "A lock is released."}],
    }
    text = "\n".join(proof.lines(found, drifted))
    assert "VARIABLE holder" not in text
    assert f"- ACME-3: {', '.join(sorted(FILES))}" in text
    assert "run build apply ACME-3 models to write these files, then commit them" in text
    assert "invariants:\n- A: One writer at a time.\n- B: A lock is released." in text
    assert "Lean" not in text


def test_a_lean_story_is_told_what_tier_four_takes(tmp_path: Path):
    found = lean_plan(tmp_path, "Prove it in Lean")
    assert proof.context(found, [])["model"] is None
    assert proof.lines(found, []) == [
        "At tier 4, write the Lean proof and a property-based test against a reference implementation;"
        " checks run them with the commands listed"
    ]


@pytest.mark.parametrize(
    "path", [".claude/settings.json", ".claude/hooks/run.sh", ".mcp.json", ".Claude/Settings.json"]
)
def test_write_refuses_a_path_a_hand_may_not_edit(tmp_path: Path, path: str):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    found = proof.Plan("ACME-2", [], {"ACME-3": model(files=FILES | {path: "x"})}, [], False)
    with pytest.raises(Refusal, match=f"^{path} is Claude Code's configuration; a model file may not write it$"):
        proof.write(worktree, found)
    assert list(worktree.iterdir()) == []


def test_write_refuses_a_path_outside_ascii_that_folds_to_claude_settings(tmp_path: Path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    path = ".claude/\u017fettings.json"
    found = proof.Plan("ACME-2", [], {"ACME-3": dataclasses.replace(model(), files=FILES | {path: "x"})}, [], False)
    with pytest.raises(Refusal) as caught:
        proof.write(worktree, found)
    assert caught.value.rule == f"path {path} must be ASCII"
    assert list(worktree.iterdir()) == []


def test_write_refuses_a_worktree_that_is_a_symlink(tmp_path: Path):
    real = tmp_path / "real"
    real.mkdir()
    worktree = tmp_path / "worktree"
    worktree.symlink_to(real)
    with pytest.raises(Refusal) as caught:
        proof.write(worktree, carried_by_b(worktree))
    assert caught.value.rule == f"the worktree {worktree} must be a folder, not a symlink"
    assert list(real.iterdir()) == []


def test_write_refuses_a_folder_that_is_a_file(tmp_path: Path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "spec").write_text("a file")
    with pytest.raises(Refusal, match="^spec/A.cfg is not a file inside the worktree"):
        proof.write(worktree, carried_by_b(worktree))


def test_write_replaces_a_hard_link_instead_of_writing_through_it(tmp_path: Path):
    worktree = tmp_path / "worktree"
    (worktree / "spec").mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    os.link(outside, worktree / "spec" / "A.cfg")
    proof.write(worktree, carried_by_b(worktree))
    assert outside.read_text() == "keep me"
    assert (worktree / "spec" / "A.cfg").read_text() == FILES["spec/A.cfg"]
    assert proof.drift(worktree, carried_by_b(worktree)) == []


def test_a_parent_swapped_for_a_symlink_writes_nothing_outside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (tmp_path / "outside").mkdir()
    found = carried_by_b(worktree)
    folder = proof._folder

    def swapped(root: int, parts: list[str]) -> int:
        if not (worktree / "spec").is_symlink():
            (worktree / "spec").symlink_to(tmp_path / "outside")
        return folder(root, parts)

    monkeypatch.setattr(proof, "_folder", swapped)
    with pytest.raises(Refusal, match="^spec/A.cfg is not a file inside the worktree"):
        proof.write(worktree, found)
    assert list((tmp_path / "outside").iterdir()) == []


def two_models(extra: dict[str, str]) -> proof.Plan:
    moved = json.loads(json.dumps(shape()).replace("spec/", "other/"))
    other = models.parse(json.dumps(moved | {"files": moved["files"] | extra}))
    return proof.Plan("ACME-2", [], {"ACME-3": model(), "ACME-4": other}, [], False)


@pytest.mark.parametrize(
    "files,rule",
    [
        ({"spec/A.cfg": "other"}, "spec/A.cfg has different text in the models of ACME-3 and ACME-4"),
        ({"spec/Lock.cfg/x": "x"}, "path spec/Lock.cfg is both a file and a folder"),
        ({"spec/a.cfg": "a"}, "paths spec/A.cfg and spec/a.cfg differ only in case"),
    ],
)
def test_two_carried_models_that_collide_refuse_before_any_write(tmp_path: Path, files: dict, rule: str):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with pytest.raises(Refusal, match=f"^{re.escape(rule)}$"):
        proof.write(worktree, two_models(files))
    assert list(worktree.iterdir()) == []


def test_a_plan_without_a_tier_three_story_reads_no_dependencies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from deckhand import order

    read: list[str] = []
    edges = order.edges
    monkeypatch.setattr(order, "edges", lambda store, found: read.append("edges") or edges(store, found))
    lean_plan(tmp_path, None)
    assert read == []
    carried_by_b(tmp_path)
    assert read == ["edges"]


CONTRACT = ContractTools("make contract", "make contract-test")
CHANGED = "contract.generate changed the worktree; commit what it generates"


def crossing(tmp_path: Path, **over: object) -> proof.Plan:
    stories = [member("a", 1), member("b", 2, "gadgets")]
    store, feature = layout(stories, {}, [("b", "a")])
    return proof.plan(policy(**over), store, feature, stories[0], tmp_path)


def test_a_crossing_story_runs_its_contract_after_its_checks(tmp_path: Path):
    found = crossing(tmp_path, contract=CONTRACT)
    assert [(c.key, c.run) for c in found.commands] == [
        ("checks", "make lint"),
        ("contract.generate", "make contract"),
        ("contract.test", "make contract-test"),
    ]
    assert (found.peers, found.gaps) == (["gadgets"], [])
    assert proof.runs(found, policy(contract=CONTRACT))[-1] == {
        "key": "contract.test",
        "command": "contract.test of gadgets at origin/HEAD against this worktree",
    }


def test_runs_leave_out_a_peer_whose_policy_declares_no_contract(tmp_path: Path):
    found = crossing(tmp_path, contract=CONTRACT)
    shown = proof.runs(found, policy(contract=CONTRACT), {"gadgets": Policy("gadgets")}.get)
    assert [run["key"] for run in shown] == ["checks", "contract.generate", "contract.test"]


def test_a_crossing_story_without_a_contract_table_runs_its_checks_alone(tmp_path: Path):
    found = crossing(tmp_path)
    assert (found.gaps, found.peers) == ([], [])
    assert [c.key for c in found.commands] == ["checks"]


def status(changed: Callable[[], bool], lines: str = " M api.json\n"):
    def runner(argv, cwd=None, stdin=None):
        out = lines if changed() and argv[:2] == ["git", "status"] else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    return runner


def passing(command: Command) -> Outcome:
    return Outcome(command, 0, "")


def test_a_generate_that_changes_the_worktree_fails_before_the_test(tmp_path: Path):
    found = crossing(tmp_path, contract=CONTRACT)
    ran: list[str] = []

    def generating(command: Command) -> Outcome:
        ran.append(command.key)
        return passing(command)

    changed = proof.run(
        found, policy(contract=CONTRACT), tmp_path, generating, status(lambda: "contract.generate" in ran)
    )
    assert [(o.command.key, o.passed, o.tail) for o in changed] == [
        ("checks", True, ""),
        ("contract.generate", False, CHANGED),
    ]
    clean = proof.run(found, policy(contract=CONTRACT), tmp_path, passing, status(lambda: False))
    assert [o.command.key for o in clean] == ["checks", "contract.generate", "contract.test"]


def test_build_context_names_the_crossing(tmp_path: Path):
    found = crossing(tmp_path, contract=CONTRACT)
    facts = proof.context(found, [])
    assert facts["crossing"] == {"peers": ["gadgets"], "generate": "make contract", "test": "make contract-test"}
    assert facts["tools"] == [] and facts["gaps"] == []
    assert proof.lines(found, []) == [
        "This story crosses to gadgets: write the contract source from the Contract above, run contract.generate"
        " and commit what it makes. Checks run contract.test here and, on each other side whose policy has a"
        " [contract] table, its contract.test at its default branch against this worktree.",
        "- contract.generate: make contract",
        "- contract.test: make contract-test",
    ]


def test_a_crossing_without_a_contract_table_shows_no_gap_and_no_crossing(tmp_path: Path):
    found = crossing(tmp_path)
    facts = proof.context(found, [])
    assert (facts["crossing"], facts["gaps"]) == (None, [])
    assert proof.lines(found, []) == []
    assert proof.runs(found, policy()) == [{"key": "checks", "command": "make lint"}]
    assert proof.context(lean_plan(tmp_path, None), [])["crossing"] is None


def test_a_check_that_leaves_untracked_output_names_it_and_offers_to_ignore_it(tmp_path: Path):
    found = lean_plan(tmp_path, None)
    ran = proof.run(found, policy(), tmp_path, passing, status(lambda: True, "?? coverage.xml\n?? build/\n"))
    assert [(o.command.run, o.passed) for o in ran] == [("make lint", False)]
    assert ran[0].tail == (
        "make lint changed the worktree: coverage.xml, build/;"
        " commit what it changed, or ignore what it wrote, and run checks again"
    )


def test_a_model_run_that_changes_the_worktree_fails(tmp_path: Path):
    worktree = tmp_path / "worktree"
    committed(worktree, FILES)
    ran: list[str] = []

    def checking(command: Command) -> Outcome:
        ran.append(command.key)
        return passing(command)

    outcomes = proof.run(carried_by_b(worktree), policy(), worktree, checking, status(lambda: "model.check" in ran))
    assert [(o.command.key, o.passed) for o in outcomes] == [("checks", True), ("model.check", False)]
    assert "api.json" in outcomes[-1].tail


def test_an_other_side_that_changes_the_worktree_fails(tmp_path: Path):
    found = crossing(tmp_path, contract=CONTRACT)
    side = Side("gadgets", "c9", Command("contract.test", "make contract-test", tmp_path))
    ran: list[str] = []

    def testing(command: Command) -> Outcome:
        ran.append(command.run)
        return passing(command)

    outcomes = proof.run(
        found, policy(contract=CONTRACT), tmp_path, testing, status(lambda: len(ran) > 3), other=[side]
    )
    assert [o.passed for o in outcomes] == [True, True, True, False]
    assert outcomes[-1].command == side.command
