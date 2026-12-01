from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from deckhand import commands, git, order, policy, versions
from deckhand.features import Feature
from deckhand.policy import Policy, key_gap
from deckhand.step import Refusal
from deckhand.store import Store

GENERATE = "contract.generate"
TEST = "contract.test"


@dataclass(frozen=True)
class Side:
    label: str
    commit: str
    command: commands.Command


def peers(store: Store, feature: Feature, story: dict) -> list[str]:
    joined = {end for pair in order.edges(store, feature) if story["id"] in pair for end in pair} - {story["id"]}
    found = {label for other in feature.live if other["id"] in joined for label in versions.repositories(store, other)}
    return sorted(found - set(versions.repositories(store, story)))


def own(policy: Policy, label: str, worktree: Path, peers: list[str]) -> list[commands.Command]:
    if policy.contract is None:
        raise Refusal(key_gap(TEST, label))
    env = {
        "DECKHAND_REPOSITORY": str(worktree),
        "DECKHAND_CONTRACT_PEER": "",
        "DECKHAND_CONTRACT_PEERS": " ".join(peers),
    }
    return [
        commands.Command(GENERATE, policy.contract.generate, worktree, env),
        commands.Command(TEST, policy.contract.test, worktree, env),
    ]


def _side(stack: ExitStack, label: str, clone: Path, worktree: Path, own_label: str, runner: git.Runner) -> Side:
    try:
        git.fetch(clone, runner)
    except git.GitError as error:
        raise Refusal(f"cannot fetch origin in clone {label} for its {TEST}: {error.stderr_tail}") from None
    try:
        scratch = stack.enter_context(git.detached(clone, policy.ORIGIN, runner))
        commit = git.head(scratch, runner)
    except git.GitError as error:
        raise Refusal(f"cannot open {policy.ORIGIN} of clone {label} for its {TEST}: {error.stderr_tail}") from None
    try:
        peer = Policy.load(clone, runner)
    except Refusal as refusal:
        raise Refusal(policy.described(refusal.rule, clone, label)) from None
    if peer.contract is None:
        raise Refusal(key_gap(TEST, label))
    env = {"DECKHAND_CONTRACT_PEER": str(worktree), "DECKHAND_CONTRACT_PEER_LABEL": own_label}
    return Side(label, commit, commands.Command(TEST, peer.contract.test, scratch, env))


@contextmanager
def other_sides(
    labels: list[str], clones: Mapping[str, Path], worktree: Path, own_label: str, runner: git.Runner = git.run
) -> Iterator[list[Side]]:
    with ExitStack() as stack:
        sides = []
        for label in labels:
            clone = clones.get(label)
            if clone is None:
                raise Refusal(
                    f"no clone for {label} in config.toml; checks of a story that crosses to {label} need it, "
                    "so clone that repository and add it"
                )
            sides.append(_side(stack, label, clone, worktree, own_label, runner))
        yield sides
