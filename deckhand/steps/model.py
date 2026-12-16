from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from deckhand import (
    claims,
    commands,
    config,
    crew,
    features,
    git,
    inputs,
    launch,
    models,
    policy,
    running,
    startable,
    versions,
)
from deckhand.policy import Policy
from deckhand.records import Record
from deckhand.step import Refusal, register, team_key
from deckhand.steps.build import StoryStep, parse
from deckhand.store import Store

SAVE = "deckhand model apply REF --file MODEL.json"
USAGE = "model takes REF and [--team-key KEY] on both verbs, --json on context, and --file MODEL.json on apply"


def _parse(args: list[str]) -> dict:
    rest = list(args)
    found: dict = {}
    if "--file" in rest:
        at = rest.index("--file")
        found["file"] = rest[at + 1] if at + 1 < len(rest) else ""
        del rest[at : at + 2]
    found |= parse(rest, USAGE)
    if len(found["words"]) != 1:
        raise Refusal(f"model takes one story REF; {USAGE}")
    return found


def _input_folder() -> str | None:
    try:
        return str(launch.input_folder())
    except OSError:
        return None


@register("model")
class ModelStep(StoryStep):
    role = "person"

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

    def _find(self, parsed: dict) -> tuple[features.Feature, dict, list[Record]]:
        store = self._store_for_run()
        ref = parsed["words"][0]
        feature = features.owning(store, team_key(parsed), ref)
        story = features.story(store, feature, ref)
        return feature, story, feature.records.get(story["id"], [])

    def _clone_for(self, story: dict) -> tuple[str, Path | None]:
        clones = config.local().clones
        label = next((name for name in story["labels"] if name in clones), ", ".join(story["labels"]))
        return label, startable.clone_of(story, clones) or self._repo

    def _policy_line(self, label: str, clone: Path | None) -> str:
        if clone is None:
            return _no_clone(label)
        try:
            found = Policy.load(clone, self._runner)
        except Refusal as refusal:
            return policy.described(refusal.rule, clone, label)
        return "set" if found.model is not None else policy.key_gap(models.KEY, found.repository_label)

    def context(self, args: list[str]) -> None:
        parsed = _parse(args)
        _, story, records = self._find(parsed)
        level = versions.tier(records, story["id"])
        found = models.held(records, story["id"])
        label, clone = self._clone_for(story)
        facts = {
            "story": story["identifier"],
            "tier": level.level if level else None,
            "checked": models.checked(records, story["id"]) is not None,
            "failed": found.data.get("failed") if found is not None and found.data.get("checked") is not True else None,
            "clone": label if clone is not None else None,
            "policy": self._policy_line(label, clone),
            "input_folder": _input_folder(),
            "shape": models.SHAPE,
            "variables": models.VARIABLES,
        }
        if parsed["json"]:
            print(json.dumps(facts, indent=2))
            return
        print(f"model for {facts['story']}, tier {facts['tier'] if facts['tier'] is not None else 'not mapped'}")
        if facts["input_folder"]:
            print(f"input folder: {facts['input_folder']}")
        print(f"checked: {'yes' if facts['checked'] else 'no'}")
        if facts["failed"]:
            print(f"failed: {facts['failed']}")
        print(f"clone: {facts['clone'] or 'none'}")
        print(f"policy: {facts['policy']}")
        print(f"write MODEL.json in this shape, with one broken copy per invariant, and save it with: {SAVE}")
        print("fix what a refusal names and save again")
        print("shape of MODEL.json:")
        for key, says in models.SHAPE.items():
            print(f"- {key}: {says}")
        print("the checker command receives:")
        for name, says in models.VARIABLES.items():
            print(f"- {name}: {says}")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        feature, story, records = self._find(parsed)
        ref = story["identifier"]
        level = versions.tier(records, story["id"])
        if level is None:
            raise Refusal(f"{ref} has no tier in the story map; only tier {models.LEVEL} takes a model")
        if level.level != models.LEVEL:
            raise Refusal(f"{ref} is tier {level.level}; only tier {models.LEVEL} takes a model")
        if not features.replanning(feature) and not versions.added(records):
            raise Refusal(f"{features.describe(feature.project)} is {features.phase(feature).value}, not planning")
        crew.only_planner(feature, self._me() if self._me is not None else claims.here(self._stores.person))
        label, clone = self._clone_for(story)
        if clone is None:
            raise Refusal(_no_clone(label))
        model = models.parse(inputs.read(parsed.get("file", ""), "--file", USAGE))
        found = policy.fetched(clone, label, models.KEY, self._runner)
        if found.repository_label not in story["labels"]:
            raise Refusal(f"{ref} belongs to another repository; this clone is {found.repository_label}")
        if found.model is None:
            raise Refusal(policy.key_gap(models.KEY, found.repository_label))
        tools = found.model
        with running.sole(models.KIND, story["id"], ref) as live:
            with git.detached(clone, policy.ORIGIN, self._runner) as scratch:
                verdict = models.check(model, tools, scratch, self._checker)
            written = models.record(story["id"], model, verdict, tools)
            live.confirm()
            if models.held(records, story["id"]) != written:
                self._store_for_run().put_record(story["id"], written)
        if verdict.missing:
            outcome = commands.Outcome(commands.Command(models.KEY, tools.check, clone), verdict.code or 0, "")
            raise Refusal(commands.missing_rule(outcome, found.repository_label))
        if not verdict.checked:
            raise Refusal(f"{ref}: {verdict.failed}\n{verdict.tail}")
        print(f"done: the model of {ref} holds and each of {len(model.invariants)} invariants fails on its broken copy")


def _no_clone(label: str) -> str:
    return f"no clone for {label} in {config.config_dir() / config.FILE}"
