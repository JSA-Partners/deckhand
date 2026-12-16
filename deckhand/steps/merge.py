from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path

from deckhand import features, gh, git, merged, ops, proof, signoff, wakes
from deckhand.policy import FILE, Policy
from deckhand.records import Record
from deckhand.step import Refusal, hand_role, register, team_key
from deckhand.steps.build import Located, StoryStep, branch_of, parse
from deckhand.store import Store

USAGE = "merge takes REF and [--team-key KEY] on both verbs, context also [--json]"
WAIT = 100
INTERVAL = 15
STILL_READY = "; the pull request may still be ready, run merge apply again to return it to draft"
CONFLICTING, UNKNOWN = "CONFLICTING", "UNKNOWN"
CONFLICT = "merge conflict with the default branch"
NEEDS_MAIN = "GitHub merges only a branch that has main in it"
TAKE_MAIN = ": run build apply {} sync, then review the branch and save a new change summary"
TAKE_MOVED = (
    ": run build apply {} sync to bring the moved branch in, then review the branch and save a new change summary"
)
BLOCKED = (
    "{} is not merged because GitHub's rules block it; the person can merge {} on GitHub at the signed head {}, "
    "and deckhand will pick that up"
)


def _parse(args: list[str]) -> dict:
    parsed = parse(args, USAGE)
    if len(parsed["words"]) != 1:
        raise Refusal(f"merge takes one story REF; {USAGE}")
    return parsed


def _standing(at: Located, approved: dict[str, str]) -> str:
    held = signoff.signed(at.records, at.story["id"])
    if held is None:
        return f"{at.story['identifier']}: the person has not signed off"
    head = signoff.signed_head(held)
    if at.head is not None and at.head != head:
        return f"{at.story['identifier']}: head moved: the worktree is at {at.head}, signed at {head}"
    standing = signoff.standing(at.records, at.story["id"], head, at.policy.second_signoff, approved)
    return f"{at.story['identifier']}: {standing or f'signed off at {head}, ready to merge pinned to it'}"


# A required check is held to a pass whatever the policy ignores, since the bypass skips GitHub's own hold.
def _unpassed(rules: gh.Rules, reported: list[gh.Reported], ignored: list[str]) -> list[str]:
    said = {"pending": "has not finished", "fail": "did not pass", "skipping": "did not pass"}
    found, held = [], []
    for name, app in sorted(rules.checks, key=str):
        rows = [r for r in reported if r.name == name and app in (None, r.app)]
        held += rows
        if not rows:
            found.append(f"required check {name} has not reported")
        found += [f"required check {name} {said[r.bucket]}" for r in rows if r.bucket != "pass"]
    others = [r for r in reported if r not in held and r.name not in ignored]
    found += [f"check {r.name} {said[r.bucket]}" for r in others if r.bucket in ("pending", "fail")]
    return list(dict.fromkeys(found))


@register("merge")
class Merge(StoryStep):
    def __init__(
        self,
        store: Store | None = None,
        runner: git.Runner = git.run,
        repo: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        *,
        me: Callable[[], str] | None = None,
    ) -> None:
        super().__init__(store, runner, repo, me=me)
        self._sleep, self._clock = sleep, clock

    def context(self, args: list[str]) -> None:
        parsed = _parse(args)
        merged = self.merged(parsed["words"][0], team_key(parsed))
        if merged is not None:
            print(json.dumps({"merged": merged}, indent=2) if parsed["json"] else merged)
            return
        at = self.locate(parsed["words"][0], team_key(parsed))
        standing = _standing(at, proof.approved(self._store_for_run(), at.feature, at.story))
        unfixed = wakes.unfixed_lines(at.records) if hand_role() else []
        if parsed["json"]:
            print(json.dumps({"standing": standing, "unfixed": list(unfixed)}, indent=2))
            return
        print(standing)
        for line in unfixed:
            print(line)

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        at = self.locate(parsed["words"][0], team_key(parsed))
        self.owned(at)
        sid, ref = at.story["id"], at.story["identifier"]
        if features.done(at.story):
            print(f"done: {ref} has merged")
            return
        approved = proof.approved(self._store_for_run(), at.feature, at.story)
        held = signoff.signed(at.records, sid)
        head = signoff.signed_head(held) if held else ""
        if held is None or not signoff.current(at.records, sid, head, approved=approved):
            reason = (
                signoff.standing(at.records, sid, head, approved=approved) if held else "the person has not signed off"
            )
            raise Refusal(f"{ref} has no current sign-off: {reason}{self._redraft(at, held)}")
        moved = at.head is not None and at.head != head
        if not moved and not signoff.current(at.records, sid, head, at.policy.second_signoff, approved):
            raise Refusal(f"{ref} is waiting for a second sign-off")
        branch = branch_of(at.records, at.story)
        try:
            repo = gh.repo_name(at.clone, self._runner)
            pr = gh.pr_for(branch, repo, self._runner) if branch else None
        except gh.GhError:
            if not moved:
                raise
            repo, pr = "", None
        if pr is None and branch and self._settled(at.story, at.records, branch, repo):
            return
        if moved:
            self._void(at.story, held, f"head moved: the worktree is at {at.head}", signoff.HEAD_MOVED, pr, repo)
        if pr is None:
            raise Refusal(f"{ref} has no open pull request")
        if pr["headRefOid"] != head:
            if git.is_ancestor(at.clone, pr["headRefOid"], head, self._runner):
                raise Refusal(f"the pull request is at {pr['headRefOid']}, behind {head}; push the signed head first")
            moved_to = f"head moved: the pull request is at {pr['headRefOid']}"
            self._void(at.story, held, moved_to, signoff.HEAD_MOVED, pr, repo, TAKE_MOVED.format(ref))
        mergeable = pr["mergeable"]
        if mergeable == CONFLICTING:
            self._void(at.story, held, CONFLICT, signoff.CONFLICT, pr, repo)
        start = readied = self._clock()
        if pr["isDraft"]:
            gh.mark_ready(pr["number"], repo, self._runner)
            readied = self._clock()
        while True:
            # A check the ready event starts registers only after a moment, so an early pass may miss it.
            settled = not pr["isDraft"] or self._clock() - readied >= INTERVAL
            found = gh.checks(pr["number"], repo, self._runner, at.policy.ignored_checks)
            if found.state == "fail":
                failed = "checks failed: " + ", ".join(found.failing)
                self._void(at.story, held, failed, signoff.CHECKS_FAILED, pr, repo)
            waited = self._clock() - start
            if found.state == "pass" and settled and mergeable != UNKNOWN:
                break
            if waited >= WAIT:
                pending = "checks" if found.state == "pending" else "mergeability"
                print(f"{pending} pending, run merge apply {ref} again")
                return
            self._sleep(min(INTERVAL, WAIT - waited))
            mergeable = self._mergeable(branch, repo)
            if mergeable == CONFLICTING:
                self._void(at.story, held, CONFLICT, signoff.CONFLICT, pr, repo)
        admin = at.policy.admin_merge and self._may_bypass(at, pr["number"], repo, head)
        if admin:
            self._still_signed(ref, team_key(parsed), head)
        try:
            gh.merge_pinned(pr["number"], repo, head, self._runner, admin=admin)
        except gh.HeadMoved:
            refused = "head moved: GitHub refused the merge pinned to the signed head"
            self._void(at.story, held, refused, signoff.HEAD_MOVED, pr, repo, TAKE_MOVED.format(ref))
        except gh.RuleBlocked as error:
            # The bypass skips the up-to-date rule, so only a plain merge needs main brought in.
            if isinstance(error, gh.Behind) and not admin:
                self._void(at.story, held, NEEDS_MAIN, signoff.CONFLICT, pr, repo, TAKE_MAIN.format(ref))
            print(BLOCKED.format(ref, pr["url"], head))
            return
        except gh.Conflict:
            if self._mergeable(branch, repo) == CONFLICTING:
                self._void(at.story, held, CONFLICT, signoff.CONFLICT, pr, repo)
            raise
        merged.settle(self._store_for_run(), at.story, pr)
        print(f"done: merged {ref} at {head}")

    # The clone's origin refs can be stale or moved, so GitHub itself must hold the key.
    def _may_bypass(self, at: Located, number: int, repo: str, head: str) -> bool:
        try:
            policy = Policy.parse(gh.default_file(repo, FILE, self._runner), f"{FILE} on GitHub")
            if not policy.admin_merge:
                return False
            unmet = self._unmet(number, repo, head, policy.ignored_checks)
        except gh.GhError as error:
            unmet = [f"GitHub could not be read, {error}"]
        if unmet:
            raise Refusal(f"{at.story['identifier']} is not merged: {', '.join(unmet)}; the sign-off at {head} stands")
        return True

    def _unmet(self, number: int, repo: str, head: str, ignored: list[str]) -> list[str]:
        pull = gh.target(number, repo, self._runner)
        if pull.base != pull.default:
            return [f"the pull request merges into {pull.base}, not the default branch {pull.default}"]
        if pull.head != head:
            return [f"the pull request is at {pull.head}"]
        if not pull.ready:
            return ["the pull request is not open and ready"]
        if not pull.mergeable:
            return ["GitHub does not report it free of conflicts"]
        rules = gh.rules(repo, pull.base, self._runner)
        if rules.unheld:
            return [f"the base branch has a rule deckhand does not check: {', '.join(rules.unheld)}"]
        return _unpassed(rules, gh.reported(repo, head, self._runner), ignored)

    # The wait for checks is long enough for a void or a second sign-off turned on, so the team is read anew.
    def _still_signed(self, ref: str, key: str, head: str) -> None:
        self._stores.forget()
        self._store_for_run().feature_projects(key, ())
        now = self.locate(ref, key)
        self.owned(now)
        approved = proof.approved(self._store_for_run(), now.feature, now.story)
        standing = signoff.standing(now.records, now.story["id"], head, now.policy.second_signoff, approved)
        if standing is None and now.head not in (None, head):
            standing = f"the worktree is at {now.head}"
        if standing is not None:
            raise Refusal(f"{ref} is not merged, its sign-off changed while the checks ran: {standing}")

    def _void(
        self, story: dict, sign: Record, reason: str, cause: str, pr: dict | None, repo: str, then: str = ""
    ) -> None:
        ops.ensure_record(self._store_for_run(), story["id"], signoff.void_record(story["id"], sign, reason, cause))
        head = signoff.signed_head(sign)
        note = "" if pr is not None or repo else STILL_READY
        if pr is not None:
            note = self._draft(pr["number"], repo)
        ref = story["identifier"]
        raise Refusal(f"the sign-off at {head} is void, {reason}; {ref} needs a new sign-off{then}{note}")

    # A merge GitHub already took counts, whether or not Linear has caught up with it.
    def _settled(self, story: dict, records: list[Record], branch: str, repo: str) -> bool:
        found = merged.find(self._store_for_run(), story, records, branch, self._runner, repo)
        if found is None:
            return False
        merged.settle(self._store_for_run(), story, found)
        print(f"done: {story['identifier']} merged in pull request #{found['number']}")
        return True

    def _mergeable(self, branch: str | None, repo: str) -> str:
        pr = gh.pr_for(branch, repo, self._runner) if branch else None
        return pr["mergeable"] if pr is not None else UNKNOWN

    def _draft(self, number: int, repo: str) -> str:
        try:
            gh.mark_draft(number, repo, self._runner)
        except gh.GhError:
            return STILL_READY
        return ""

    def _redraft(self, at: Located, held: Record | None) -> str:
        if held is None or signoff.voided(at.records, at.story["id"], held) is None:
            return ""
        branch = branch_of(at.records, at.story)
        try:
            repo = gh.repo_name(at.clone, self._runner)
            pr = gh.pr_for(branch, repo, self._runner) if branch else None
        except gh.GhError:
            return STILL_READY
        return self._draft(pr["number"], repo) if pr is not None and not pr["isDraft"] else ""
