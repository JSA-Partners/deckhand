from __future__ import annotations

import json

from deckhand import answers, claims, fleet, git, implplan, inputs, ops, review, versions, wakes
from deckhand.records import Record
from deckhand.step import Refusal, register, team_key
from deckhand.steps.build import StoryStep
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

USAGE = (
    "implplan takes REF and [--team-key KEY] on both verbs, context also [--json],"
    " and on apply --plan PLAN.md --manifest MANIFEST.json"
)
TITLE = "Implementation plan"


def _parse(args: list[str]) -> dict:
    found: dict = {"words": []}
    rest = iter(args)
    for arg in rest:
        if arg in ("--team-key", "--plan", "--manifest"):
            found[arg[2:].replace("-", "_")] = next(rest, "")
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    if len(found["words"]) != 1:
        raise Refusal(f"implplan takes one story REF; {USAGE}")
    return found


def _unread(key: str, ref: str) -> str | None:
    hand = fleet.session_of(ref)
    with LocalState(default_path()) as rows:
        posted, waiting = key in rows.posted([hand]), any(m.key == key for m in rows.pending(hand))
    if not posted:
        return "no message waits; end your turn, and the message wakes you"
    if waiting:
        return (
            f"run deckhand mail context {ref}, ack it, then run deckhand build context {ref} and write the plan to it"
        )
    return None


def _read(path: str, flag: str) -> tuple[bytes, str]:
    text = inputs.read(path, flag, USAGE)
    return text.encode(), text


@register("implplan")
class ImplPlan(StoryStep):
    def context(self, args: list[str]) -> None:
        if "--json" in args:
            print(json.dumps({"usage": USAGE, "fields": implplan.SHAPE}, indent=2))
            return
        print(USAGE)
        print("manifest JSON fields:")
        for name, meaning in implplan.SHAPE.items():
            print(f"- {name}: {meaning}")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        plan, plan_text = _read(parsed.get("plan", ""), "--plan")
        manifest = implplan.parse_manifest(_read(parsed.get("manifest", ""), "--manifest")[1])
        at = self.locate(parsed["words"][0], team_key(parsed))
        self.owned(at)
        due, ref = wakes.approval_due(at.feature, at.story), at.story["identifier"]
        unread = _unread(due, ref) if due is not None else None
        if unread is not None:
            raise Refusal(
                f"the person approved a change to what {ref} builds to, and this hand has not read it yet: {unread}"
            )
        for item in versions.after_merge(at.records):
            if item not in manifest.get("after_merge", []):
                raise Refusal(f"the plan drops the after-merge item {item} the person approved")
        story, store, repo = at.story, self._store_for_run(), at.path or at.clone
        if self._runner(["git", "rev-parse", "--verify", "--quiet", "origin/HEAD"], repo, None).returncode != 0:
            raise Refusal("origin/HEAD is not set in this clone; run git remote set-head origin --auto")
        base = git.merge_base(repo, "HEAD", "origin/HEAD", self._runner)
        failures = implplan.plan_checks(manifest, set(git.ls_files(repo, base, self._runner)))
        if failures:
            raise Refusal("the plan fails its checks: " + "; ".join(failures))
        ops.ensure_document(store, story["id"], implplan.PURPOSE, story["id"], TITLE, plan_text)
        data = (
            manifest
            | {implplan.OWNER: story["assignee"]}
            | claims.stamp(at.records)
            | implplan.stamp(at.feature, story)
        )
        record = Record(implplan.PURPOSE, story["id"], implplan.version(plan, manifest), "agent:implplan", data)
        ops.ensure_record(store, story["id"], record)
        review.save_text(answers.state_dir(), story["id"], record.version, plan_text)
        print(f"done: saved the implementation plan for {story['identifier']}")
