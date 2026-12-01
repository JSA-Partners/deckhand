from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from deckhand import claims, commands, git, ops, signoff, versions
from deckhand.checks import KIND, passing
from deckhand.policy import Policy
from deckhand.records import Record
from deckhand.step import Refusal, register, team_key
from deckhand.steps.build import StoryStep, parse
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

    def _worktree(self, args: list[str]) -> tuple[dict, list[Record], str, Policy, Path]:
        parsed = parse(args, USAGE)
        if len(parsed["words"]) != 1:
            raise Refusal(f"checks takes one story REF; {USAGE}")
        at = self.locate(parsed["words"][0], team_key(parsed))
        if at.path is None or at.head is None:
            ref = at.story["identifier"]
            raise Refusal(f"{ref} has no worktree; run build apply {ref} worktree")
        return at.story, at.records, at.head, at.policy, at.path

    def context(self, args: list[str]) -> None:
        story, records, head, policy, path = self._worktree(args)
        held = versions.held(records, KIND, story["id"])
        facts = {
            "story": story["identifier"],
            "worktree": str(path),
            "head": head,
            "commands": policy.checks,
            "passed_at_head": passing(records, story["id"], head),
            "last": held.data if held else None,
        }
        if "--json" in args:
            print(json.dumps(facts, indent=2))
            return
        print(f"checks for {facts['story']} in {facts['worktree']} at {head}")
        if not policy.checks:
            print("no checks are configured; apply records a pass")
        for line in policy.checks:
            print(f"- {line}")
        print("passed at this head" if facts["passed_at_head"] else "no passing record for this head")

    def apply(self, args: list[str]) -> None:
        story, records, head, policy, path = self._worktree(args)
        claims.owned(story, self.viewer())
        if git.dirty(path, self._runner):
            raise Refusal(f"{path} has uncommitted changes; commit them first so the pass is pinned to {head}")
        ran: list[commands.Outcome] = []
        for line in policy.checks:
            ran.append(self._checker(commands.Command("checks", line, path, scrubbed=False)))
            if not ran[-1].passed:
                break
        failed = ran[-1] if ran and not ran[-1].passed else None
        data = {
            "head": head,
            "passed": failed is None,
            "command": failed.command.run if failed else None,
            "tail": failed.tail if failed else None,
            "commands": policy.checks,
            "keys": [outcome.command.key for outcome in ran],
        }
        store = self._store_for_run()
        store.put_record(story["id"], Record(KIND, story["id"], head, "agent:checks", data))
        if failed:
            _void(store, story["id"], records, head, failed.command.run)
            name, tail = failed.command.run, failed.tail
            if failed.missing:
                raise Refusal(f"{commands.missing_rule(failed, policy.repository_label)}: {name}\n{tail}")
            raise Refusal(f"{name} failed at {head}; the failure is recorded. Fix it and run checks again:\n{tail}")
        print(f"done: {len(policy.checks) or 'no'} checks passed for {story['identifier']} at {head}")


def _void(store: Store, story: str, records: list[Record], head: str, failed: str) -> None:
    sign = signoff.signed(records, story)
    if sign is None or sign.data.get("answer") != signoff.SIGN or signoff.signed_head(sign) != head:
        return
    if signoff.voided(records, story, sign) is None:
        void = signoff.void_record(story, sign, f"checks failed: {failed}", signoff.CHECKS_FAILED, "agent:checks")
        ops.ensure_record(store, story, void)


register("checks")(Checks)
