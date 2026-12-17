from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from deckhand import (
    approval,
    brief,
    clock,
    close,
    config,
    conversation,
    cuts,
    features,
    git,
    launch,
    ops,
    planning,
    projects,
    sections,
    settings,
    spikes,
)
from deckhand.features import Phase
from deckhand.step import Refusal, register, team_key
from deckhand.steps.build import DEFAULT_BASE, fetch_origin
from deckhand.store import Store
from deckhand.store.open import Stores

USAGE = (
    "feature takes [--team-key KEY] on both verbs, --json on context only, and on apply one of:"
    " new --name N [--park] [--reference REF ...], pick --project ID, park --project ID, fetch,"
    " budget --project ID --weeks 1|2, priority --project ID --level Urgent|High|Medium|Low"
)
PLANNING = "planning"
MISSING = "no planning worktree for {label} yet; fetch one"
STALE = "note: {label} could not be refreshed, so this code may be old; tell the person: {why}"


def _parse(args: list[str]) -> dict:
    found: dict = {"references": [], "json": False}
    rest = iter(args)
    for arg in rest:
        if arg == "--json":
            found["json"] = True
        elif arg == "--park":
            found["park"] = True
        elif arg in ("--team-key", "--name", "--project", "--reference", "--weeks", "--level"):
            value = next(rest, "")
            if arg == "--reference":
                found["references"].append(value)
            else:
                found[arg[2:].replace("-", "_")] = value
        elif "action" not in found and arg in ("new", "pick", "park", "fetch", "budget", "priority"):
            found["action"] = arg
        else:
            raise Refusal(f"unknown argument {arg}; {USAGE}")
    return found


def _description(references: list[str]) -> str:
    if not references:
        return ""
    return "\n".join(["Reference (not a decision):", *[f"- {r}" for r in references]])


@register("feature")
class Feature:
    def __init__(
        self,
        store: Store | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        runner: git.Runner = git.run,
    ) -> None:
        self._stores = Stores(person=store)
        self._now = now
        self._runner = runner

    def _store_for_run(self) -> Store:
        return self._stores("person")

    def _facts(self, store: Store, team: str) -> dict:
        now = self._now()
        found, _ = features.open_features(store, team, ids=features.unclosed(store, team, fresh=True))
        parked = [{"id": p["id"], "name": p["name"]} for p in features.parked(store, team)]
        facts: dict = {"open": [], "parked": parked}
        for feature in found:
            budget = clock.of(store, team, feature.project, now)
            current = features.phase(feature)
            replanning = features.replanning(feature)
            facts["open"].append(
                {
                    "id": feature.project["id"],
                    "name": feature.project["name"],
                    "phase": current.value,
                    "priority": projects.priority_label(feature.project),
                    "stories": len(feature.stories),
                    "next_planning_step": planning.next_section(store, feature),
                    "gaps": approval.approval_gaps(store, team, feature, captain=True)
                    if replanning
                    else [line for s in feature.live for _, line in approval.added_gaps(feature, s)],
                    "contracts": approval.contract_choices(store, feature, self._runner) if replanning else [],
                    "approval_void": feature.reapproval_due,
                    "approval_stands": features.approval_stands(feature),
                    "unread_spikes": _unread(store, feature) if current is Phase.PLANNING else [],
                    "story_hint": None
                    if budget is None
                    else {
                        "stories": len(feature.stories),
                        "hint": planning.HINT_PER_WEEK * budget.weeks,
                        "over": len(feature.stories) > planning.HINT_PER_WEEK * budget.weeks,
                    },
                    "budget": None
                    if budget is None
                    else {
                        "days_used": budget.days_used,
                        "budget_days": budget.budget_days,
                        "half": budget.half,
                        "over": budget.over,
                        "set": budget.set,
                        "recorded": budget.recorded,
                    },
                }
            )
        if len(planned := [f for f in found if features.replanning(f)]) == 1:
            conversation.begin(planned[0])
        for feature in (f for f in found if not features.replanning(f)):
            conversation.added([s for s in feature.live if approval.added_gaps(feature, s)])
        if len(found) > 1:
            names = ", ".join(features.describe(f.project) for f in found)
            facts["anomaly"] = f"more than one feature is open: {names}"
        return facts

    def context(self, args: list[str]) -> None:
        parsed = _parse(args)
        folder = _input_folder()
        if folder and not parsed["json"]:
            print(f"input folder: {folder}", flush=True)
        read = planning_code(self._runner)
        if not parsed["json"]:
            for line in read_lines(read):
                print(line, flush=True)
        facts = self._facts(self._store_for_run(), team_key(parsed)) | {"input_folder": folder, "planning": read}
        if parsed["json"]:
            print(json.dumps(facts, indent=2))
            return
        if not facts["open"]:
            print("no feature is open")
        if "anomaly" in facts:
            print(f"anomaly: {brief.clean(facts['anomaly'])}")
        for held in facts["open"]:
            name = brief.clean(held["name"])
            print(f"open feature: {name} ({held['id']}), {held['phase']}, {held['stories']} stories")
            print(f"priority: {held['priority']}")
            if held["next_planning_step"]:
                print(f"next planning step: {held['next_planning_step']}")
            if held["approval_void"]:
                print("approval: the feature changed after it was approved; approve it again")
            elif held["approval_stands"]:
                print("approval: it stands, so ask no approval; settle only the gaps listed")
            for gap in held["gaps"]:
                print(f"gap: {gap}")
            for choice in held["contracts"]:
                print(f"note: {choice}")
            for spike in held["unread_spikes"]:
                key = spike["key"]
                print(
                    f"unread spike: {key} {brief.clean(spike['title'])}; read it with deckhand plan context spike {key}"
                )
            hint = held["story_hint"]
            if hint and hint["over"]:
                print(f"note: {hint['stories']} stories against a hint of {hint['hint']} for the budget")
            budget = held["budget"]
            if budget is not None:
                _budget_lines(name, budget)
        for row in facts["parked"]:
            print(f"parked: {brief.clean(row['name'])} ({row['id']})")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        action = parsed.get("action")
        if action == "new":
            self._new(parsed)
        elif action in ("pick", "park"):
            self._move(action, parsed)
        elif action == "fetch":
            self._refresh()
        elif action == "budget":
            self._budget(parsed)
        elif action == "priority":
            self._priority(parsed)
        else:
            raise Refusal(f"apply takes new, pick, park, fetch, budget or priority; {USAGE}")

    def _budget(self, parsed: dict) -> None:
        weeks = {str(n): n for n in clock.WEEKS}.get(parsed.get("weeks", ""))
        if weeks is None:
            raise Refusal(f"--weeks takes 1 or 2; {USAGE}")
        clock.set_budget(self._store_for_run(), team_key(parsed), parsed.get("project", ""), weeks, self._now())
        print(f"done: budget {weeks} week{'s' if weeks > 1 else ''}")

    def _priority(self, parsed: dict) -> None:
        level = projects.LEVELS.get(parsed.get("level", "").capitalize())
        if level is None:
            raise Refusal(f"--level takes {', '.join(projects.LEVELS)}; {USAGE}")
        projects.set_priority(self._store_for_run(), team_key(parsed), parsed.get("project", ""), level)
        print(f"done: priority {parsed['level'].capitalize()}")

    # Planning reads every clone at a fresh origin, never the person's own checkout.
    def _refresh(self) -> None:
        clones = config.local().clones
        if not clones:
            raise Refusal(f"no clone is configured in {config.config_dir() / config.FILE}; run setup")
        for clone in clones.values():
            fetch_origin(clone, self._runner)
            path = git.worktree_path(clone, PLANNING)
            print(f"read the code in: {path} at {git.refresh_detached(clone, path, DEFAULT_BASE, self._runner)}")

    def _new(self, parsed: dict) -> None:
        name = parsed.get("name", "").strip()
        if not name:
            raise Refusal(f"--name is required; {USAGE}")
        store, team = self._store_for_run(), team_key(parsed)
        key = features.key(team, name)
        _unused(store, team, name, ops.create_id(key, features.PURPOSE))
        if parsed.get("park"):
            _unpicked(store, ops.create_id(key, features.PURPOSE))
            id = ops.ensure_project(
                store, key, features.PURPOSE, team, name, _description(parsed["references"]), [features.FEATURE_LABEL]
            )
            print(f"done: parked {name} ({id})")
            return
        _within_limit(store, team, ops.create_id(key, features.PURPOSE))
        self._refresh()
        id = ops.ensure_project(
            store, key, features.PURPOSE, team, name, _description(parsed["references"]), [features.FEATURE_LABEL]
        )
        _lead(store, id)
        target = clock.start(store, team, _project(store, id), self._now())
        conversation.begin(features.load(store, _project(store, id)))
        print(f"done: opened {name} ({id}), target {target}")

    def _move(self, action: str, parsed: dict) -> None:
        store = self._store_for_run()
        team = team_key(parsed)
        wanted = parsed.get("project", "")
        held = [*features.parked(store, team), *features.started_features(store, team, [wanted])]
        project = next((p for p in held if p["id"] == wanted), None)
        if project is None:
            raise Refusal(f"{wanted!r} is not a feature of team {team}")
        feature = features.load(store, project)
        current = features.phase(feature)
        if action == "pick":
            if _ran(store, team, feature):
                raise Refusal(_RAN.format(name=project["name"]))
            if current is not Phase.PARKED:
                raise Refusal(f"{features.describe(project)} is {current.value}, not parked")
            _within_limit(store, team, project["id"])
            self._refresh()
            _lead(store, project["id"])
            target = clock.start(store, team, _project(store, project["id"]), self._now())
            conversation.begin(features.load(store, _project(store, project["id"])))
            print(f"done: picked {project['name']}, target {target}")
            return
        if feature.approval is not None:
            raise Refusal(f"{features.describe(project)} has a feature-approval record")
        if current is not Phase.PLANNING:
            raise Refusal(f"{features.describe(project)} is {current.value}, only a feature in planning can be parked")
        clock.stop(store, team, project)
        print(f"done: parked {project['name']}")


_RAN = "a feature named {name} already ran; choose another name"


# A name keeps its project id, so a feature that ended, by release, cut or retirement, never starts again.
def _ran(store: Store, team: str, feature: features.Feature) -> bool:
    current = features.phase(feature)
    if current is not Phase.PARKED:
        return current is Phase.RELEASED
    id = feature.project["id"]
    held = store.records(settings.issue_id(team))
    retired = not features.is_feature(feature.project) and any((r.kind, r.subject) == (clock.CLOCK, id) for r in held)
    emptied = bool(feature.issues) and not any(not features.finished(s) for s in feature.live)
    return feature.approval is not None or emptied or retired or close.closed(held, id) or bool(cuts.of(held, id))


def _unused(store: Store, team: str, name: str, id: str) -> None:
    found = store.project(id)
    if found is not None and _ran(store, team, features.load(store, found)):
        raise Refusal(_RAN.format(name=name))


def _unpicked(store: Store, id: str) -> None:
    found = store.project(id)
    if found is None:
        return
    current = features.phase(features.load(store, found))
    if current is not Phase.PARKED:
        raise Refusal(
            f"{features.describe(found)} is {current.value}, not parked; a picked feature is not parked by its name"
        )


def _project(store: Store, id: str) -> dict:
    found = store.project(id)
    if found is None:
        raise Refusal(f"no project {id} to start")
    return found


def _budget_lines(name: str, budget: dict) -> None:
    print(f"budget: {budget['days_used']} of {budget['budget_days']} days used")
    if budget["over"]:
        print("past its deadline")
    if not budget["recorded"]:
        print(f"the budget of {name} is not recorded; read from Linear's dates")
    elif not budget["set"]:
        print("budget not set: one week unless the person wants two")


def _lead(store: Store, project: str) -> None:
    me = store.viewer()["id"]
    held = store.project(project)
    if held is None or held["lead"] != me:
        store.set_project_lead(project, me)


def _within_limit(store: Store, team: str, id: str) -> None:
    fresh = features.unclosed(store, team, fresh=True)
    held = [f for f in features.open_features(store, team, ids=fresh)[0] if f.project["id"] != id]
    limit = settings.of(store, team)[0].features_in_progress
    if len(held) >= limit:
        names = ", ".join(features.describe(f.project) for f in held)
        raise Refusal(
            f"{len(held)} features are open against the team's limit of {limit}; finish or park one first: {names}"
        )


def _sha(clone: Path, path: Path, runner: git.Runner) -> str | None:
    if not path.is_dir():
        return None
    try:
        return git.head(path, runner) if git.is_worktree(clone, path, runner) else None
    except git.GitError:
        return None


# A context never fails, so code that cannot be refreshed is named at the commit it stands at.
def planning_code(runner: git.Runner) -> list[dict]:
    found = []
    for label, clone in config.local().clones.items():
        path, stale = git.worktree_path(clone, PLANNING), ""
        try:
            fetch_origin(clone, runner)
            sha: str | None = git.refresh_detached(clone, path, DEFAULT_BASE, runner)
        except (Refusal, git.GitError, OSError) as error:
            sha, stale = _sha(clone, path, runner), str(error)
        found.append({"label": label, "path": str(path), "sha": sha, "stale": stale})
    return found


def read_lines(read: list[dict]) -> list[str]:
    found = []
    for row in read:
        at = f"{row['path']} at {row['sha']}" if row["sha"] else MISSING.format(label=row["label"])
        found.append(f"read the code in: {at}")
        if row["stale"]:
            found.append(STALE.format(label=row["label"], why=" ".join(row["stale"].split())))
    return found


def _input_folder() -> str | None:
    try:
        return str(launch.input_folder())
    except OSError:
        return None


def _unread(store: Store, feature: features.Feature) -> list[dict]:
    project, unread = feature.project["id"], sections.unread(store, feature)
    found = [(spikes.key_of(project, d), d["title"]) for d in spikes.answered(store, feature)]
    return [{"key": key, "title": title} for key, title in found if key in unread]
