from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from deckhand import claims, commands, contracts, git, ops, proof, running, signoff, versions
from deckhand.checks import KIND, passing
from deckhand.contracts import Side
from deckhand.policy import Policy, fetched
from deckhand.records import Record
from deckhand.step import Refusal, register, team_key
from deckhand.steps.build import Located, StoryStep, parse
from deckhand.store import Store

USAGE = "checks takes REF and [--team-key KEY] on both verbs; context [--json], apply runs the commands"


class Checks(StoryStep):
    def __init__(
        self,
        store: Store | None = None,
        runner: git.Runner = git.run,
        repo: Path | None = None,
        checker: commands.Runner = commands.run,
        *,
        me: Callable[[], str] | None = None,
    ) -> None:
        super().__init__(store, runner, repo, me=me)
        self._checker = checker

    def _worktree(self, args: list[str]) -> tuple[Located, Path, str]:
        parsed = parse(args, USAGE)
        if len(parsed["words"]) != 1:
            raise Refusal(f"checks takes one story REF; {USAGE}")
        at = self.locate(parsed["words"][0], team_key(parsed))
        if at.path is None or at.head is None:
            ref = at.story["identifier"]
            raise Refusal(f"{ref} has no worktree; run build apply {ref} worktree")
        return at, at.path, at.head

    def context(self, args: list[str]) -> None:
        at, path, head = self._worktree(args)
        story, records, policy = at.story, at.records, at.policy
        held = versions.held(records, KIND, story["id"])
        planned = proof.plan(policy, self._store_for_run(), at.feature, story, path)
        facts = {
            "story": story["identifier"],
            "worktree": str(path),
            "head": head,
            "commands": policy.checks,
            "runs": proof.runs(planned, policy, contracts.local_policies(self._runner)),
            "gaps": planned.gaps,
            "passed_at_head": passing(records, story["id"], head),
            "last": held.data if held else None,
        }
        if "--json" in args:
            print(json.dumps(facts, indent=2))
            return
        print(f"checks for {facts['story']} in {facts['worktree']} at {head}")
        if not facts["runs"]:
            print("no checks are configured; apply records a pass")
        for run in facts["runs"]:
            print(f"- {run['key']}: {run['command']}")
        for gap in planned.gaps:
            print(f"gap: {gap}")
        print("passed at this head" if facts["passed_at_head"] else "no passing record for this head")

    def apply(self, args: list[str]) -> None:
        at, path, head = self._worktree(args)
        story, records = at.story, at.records
        claims.owned(story, self.viewer())
        store = self._store_for_run()
        policy = self._fetched(store, at)
        planned = proof.plan(policy, store, at.feature, story, path)
        proof.ready(planned, path)
        # An ended run may have left files mid-write, so the tree is read only once the lock is held.
        with running.sole(KIND, story["id"], story["identifier"]) as live:
            if git.dirty(path, self._runner):
                raise Refusal(f"{path} has uncommitted changes; commit them first so the pass is pinned to {head}")
            with proof.sides(planned, path, policy.repository_label, self._runner) as sides:
                ran = proof.run(planned, policy, path, self._checker, self._runner, sides)
            live.confirm()
            left = self._untested(store, at, policy)
            failed = self._record(store, story, records, head, ran, sides, planned, left)
        if failed:
            raise Refusal(proof.refusal(failed, policy.repository_label, head, sides))
        print(f"done: {len(ran) or 'no'} checks passed for {story['identifier']} at {head}")

    # A clone behind origin may lack a contract table origin has, so a crossing reads this side fetched.
    def _fetched(self, store: Store, at: Located) -> Policy:
        if not contracts.peers(store, at.feature, at.story):
            return at.policy
        found = fetched(at.clone, at.policy.repository_label, contracts.TEST, self._runner)
        return replace(at.policy, contract=found.contract)

    # Read after the run, so this side and each other side it opened are read as fetched.
    def _untested(self, store: Store, at: Located, policy: Policy) -> list[str]:
        others, label = contracts.local_policies(self._runner), policy.repository_label
        return contracts.untested(store, at.feature, at.story, lambda name: policy if name == label else others(name))

    def _record(
        self,
        store: Store,
        story: dict,
        records: list[Record],
        head: str,
        ran: list[commands.Outcome],
        sides: list[Side],
        planned: proof.Plan,
        left: list[str],
    ) -> commands.Outcome | None:
        failed = ran[-1] if ran and not ran[-1].passed else None
        data = {
            "head": head,
            "passed": failed is None,
            "command": failed.command.run if failed else None,
            "tail": failed.tail if failed else None,
            "commands": [outcome.command.run for outcome in ran],
            "keys": [outcome.command.key for outcome in ran],
            "sides": proof.crossed(sides, ran),
            "models": proof.stamps(planned.models),
            "untested": left,
        } | claims.stamp(records)
        store.put_record(story["id"], Record(KIND, story["id"], head, "agent:checks", data))
        if failed:
            _void(store, story["id"], records, head, failed.command.run)
        return failed


def _void(store: Store, story: str, records: list[Record], head: str, failed: str) -> None:
    sign = signoff.signed(records, story)
    if sign is None or sign.data.get("answer") != signoff.SIGN or signoff.signed_head(sign) != head:
        return
    if signoff.voided(records, story, sign) is None:
        void = signoff.void_record(story, sign, f"checks failed: {failed}", signoff.CHECKS_FAILED, "agent:checks")
        ops.ensure_record(store, story, void)


register("checks")(Checks)
