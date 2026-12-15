from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from deckhand import commands, config, git, policy
from deckhand.features import Feature
from deckhand.policy import ContractTools, Policy, key_gap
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
    group = set(store.repository_labels(story["team"]))
    joined = {end for pair in store.relations(story["id"]) for end in pair} - {story["id"]}
    found = {label for other in feature.live if other["id"] in joined for label in group & set(other["labels"])}
    return sorted(found - set(story["labels"]))


def required(policy: Policy, label: str) -> ContractTools:
    if policy.contract is None:
        raise Refusal(key_gap(TEST, label))
    return policy.contract


# A repository opts in to contract tests with a [contract] table; a policy not read is not known to lack one.
def lacking(labels: Iterable[str], policy_of: Callable[[str], Policy | None]) -> list[str]:
    return sorted(label for label in set(labels) if (found := policy_of(label)) is not None and found.contract is None)


# A broken config.toml refuses the commands that need it, so a reader of policies only finds none.
def local_policies(runner: git.Runner = git.run) -> Callable[[str], Policy | None]:
    try:
        clones = config.local().clones
    except Refusal:
        clones = {}
    return at_clones(clones, runner)


def at_clones(clones: Mapping[str, Path], runner: git.Runner = git.run) -> Callable[[str], Policy | None]:
    @cache
    def load(label: str) -> Policy | None:
        clone = clones.get(label)
        if clone is None:
            return None
        try:
            return Policy.load(clone, runner)
        except Refusal:
            return None

    return load


def untested(store: Store, feature: Feature, story: dict, policy_of: Callable[[str], Policy | None]) -> list[str]:
    crossed = peers(store, feature, story)
    own = set(store.repository_labels(story["team"])) & set(story["labels"])
    absent = set(lacking([*own, *crossed], policy_of))
    pairs = sorted({tuple(sorted((mine, other))) for mine in own for other in crossed if {mine, other} & absent})
    return [_untested(a, b, sorted({a, b} & absent)) for a, b in pairs]


def _untested(a: str, b: str, lacking: list[str]) -> str:
    verb = "declares" if len(lacking) == 1 else "declare"
    return f"no contract test between {a} and {b}; {' and '.join(lacking)} {verb} no [contract] table"


def own(policy: Policy, label: str, worktree: Path, peers: list[str]) -> list[commands.Command]:
    tools = required(policy, label)
    env = {
        "DECKHAND_REPOSITORY": str(worktree),
        "DECKHAND_CONTRACT_PEER": "",
        "DECKHAND_CONTRACT_PEERS": " ".join(peers),
    }
    return [
        commands.Command(GENERATE, tools.generate, worktree, env),
        commands.Command(TEST, tools.test, worktree, env),
    ]


def _side(stack: ExitStack, label: str, clone: Path, worktree: Path, own_label: str, runner: git.Runner) -> Side | None:
    peer = policy.fetched(clone, label, TEST, runner)
    if lacking([label], {label: peer}.get):
        return None
    tools = required(peer, label)
    try:
        scratch = stack.enter_context(git.detached(clone, policy.ORIGIN, runner))
        commit = git.head(scratch, runner)
    except git.GitError as error:
        raise Refusal(f"cannot open {policy.ORIGIN} of clone {label} for its {TEST}: {error.stderr_tail}") from None
    env = {"DECKHAND_CONTRACT_PEER": str(worktree), "DECKHAND_CONTRACT_PEER_LABEL": own_label}
    return Side(label, commit, commands.Command(TEST, tools.test, scratch, env))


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
            side = _side(stack, label, clone, worktree, own_label, runner)
            sides += [side] if side is not None else []
        yield sides
