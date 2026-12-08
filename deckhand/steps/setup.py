from __future__ import annotations

import json
import re
import shlex
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from deckhand import (
    answers,
    config,
    fleet,
    gh,
    git,
    inputs,
    launch,
    policy,
    policyfile,
    sandbox,
    settings,
    statusline,
    upgrade,
)
from deckhand.credentials import Credentials
from deckhand.linear.connect import connect
from deckhand.linear.workspace import AUTOMATION, STATES, Workspace
from deckhand.statusline import Places, Report
from deckhand.step import Refusal, register
from deckhand.store import Store
from deckhand.store.open import Stores

REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
USAGE = (
    "setup takes --team-key KEY, --repository LABEL=owner/name (repeatable), --clone LABEL=PATH (repeatable), "
    "--slot-cap N, --policy LABEL=FILE (repeatable), --features-in-progress N, --second-signoff on|off, "
    "--source PATH, deckhand's own clone, "
    "and --json on context only; "
    "or --statusline or --statusline-remove alone"
)
OWNERS = {"ccometixline": "CCometixLine"}
STATUSLINE = {"--statusline": "install", "--statusline-remove": "remove"}
METHODS = {
    "statusLine": "deckhand's own status line",
    "extra-cmd": "claude-hud's --extra-cmd",
    "widget": "a ccstatusline Custom Command widget",
    "cmd item": "a CCometixLine cmd item",
    "wrapper": "a wrapper that prints the current line first and the segment below it",
}

NEEDS = (
    "setup needs --team-key KEY, the key of the Linear team, or team_key in config.toml;"
    " then --repository LABEL=owner/name and --clone LABEL=PATH for each repository, and --slot-cap N"
)


def _clone(value: str) -> tuple[str, Path]:
    label, _, raw = value.partition("=")
    path = Path(raw).expanduser().absolute()
    if not label or not raw or not path.is_dir():
        raise Refusal(f"--clone LABEL=PATH needs a directory, not {value!r}")
    return label, path


def _slot_cap(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise Refusal(f"--slot-cap takes a positive integer, not {value!r}")
    return int(value)


def _parse(args: list[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {
        "team_key": "",
        "repositories": {},
        "clones": {},
        "slot_cap": None,
        "statusline": None,
        "policies": {},
        "features_in_progress": None,
        "second_signoff": None,
        "source": None,
    }
    modes = [arg for arg in args if arg in STATUSLINE]
    if modes:
        if len(args) != 1:
            raise Refusal(f"{modes[0]} takes no other flag; {USAGE}")
        return {**parsed, "statusline": STATUSLINE[modes[0]]}
    rest = iter(args)
    for arg in rest:
        if arg not in ("--team-key", "--repository", "--clone", "--slot-cap", "--policy", "--source", *settings.FLAGS):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        value = next(rest, "")
        if arg == "--team-key":
            parsed["team_key"] = value
        elif arg == "--repository":
            label, _, repository = value.partition("=")
            if not label or not REPOSITORY.match(repository):
                raise Refusal(f"--repository takes LABEL=owner/name, not {value!r}")
            parsed["repositories"][label] = repository
        elif arg == "--clone":
            label, path = _clone(value)
            parsed["clones"][label] = path
        elif arg == "--policy":
            label, _, path = value.partition("=")
            if not label or not path:
                raise Refusal(f"--policy takes LABEL=FILE, not {value!r}")
            parsed["policies"][label] = path
        elif arg == "--source":
            source = Path(value).expanduser().absolute()
            if not value or not source.is_dir():
                raise Refusal(f"--source PATH needs a directory, not {value!r}")
            parsed["source"] = source
        elif arg == "--features-in-progress":
            parsed["features_in_progress"] = settings.limit(value)
        elif arg == "--second-signoff":
            parsed["second_signoff"] = settings.switch(value)
        else:
            parsed["slot_cap"] = _slot_cap(value)
    if not parsed["team_key"]:
        raise Refusal(f"--team-key is required; {USAGE}")
    return parsed


def _elsewhere(label: str, clone: Path, actual: str, given: str) -> str:
    return f"clone {label} at {clone} pushes to {actual}, not {given}"


def _table(name: str, rows: dict[str, str]) -> list[str]:
    return ["", f"[{name}]", *(f"{json.dumps(key)} = {json.dumps(value)}" for key, value in sorted(rows.items()))]


def _config_text(
    team_key: str,
    slot_cap: int,
    current: config.LocalConfig,
    clones: dict[str, Path],
    teams: dict[str, str],
    source: Path | None = None,
) -> str:
    lines = [f"team_key = {json.dumps(team_key)}", f"slot_cap = {slot_cap}"]
    if current.operator:
        lines.append(f"operator = {json.dumps(current.operator)}")
    if current.sandbox_write:
        lines.append(f"sandbox_write = {json.dumps(current.sandbox_write)}")
    if current.sandbox_read:
        lines.append(f"sandbox_read = {json.dumps(current.sandbox_read)}")
    if source is not None:
        lines.append(f"source = {json.dumps(str(source))}")
    if clones:
        lines += _table("clones", {label: str(path) for label, path in clones.items()})
    return "\n".join([*lines, *_table("teams", teams)]) + "\n"


def _local_files(parsed: dict[str, Any], team_id: str) -> dict[Path, str]:
    directory = config.config_dir()
    current = config.local()
    clones = {**current.clones, **parsed["clones"]}
    teams = {**current.teams, parsed["team_key"]: team_id}
    slot_cap = parsed["slot_cap"] or current.slot_cap
    source = parsed["source"] or current.source
    text = _config_text(parsed["team_key"], slot_cap, current, clones, teams, source)
    captain = launch.captain_settings(launch.protected(directory, answers.state_dir()), clones=clones.values())
    return {directory / config.FILE: text, directory / launch.CAPTAIN_SETTINGS: json.dumps(captain, indent=2) + "\n"}


def _differs(path: Path, text: str) -> bool:
    try:
        return path.read_text(encoding="utf-8") != text
    except FileNotFoundError:
        return True


def _configured_key() -> str:
    try:
        return config.local().team_key
    except Refusal as error:
        print(error)
        return ""


def _launch_line() -> str:
    settings = shlex.quote(str(config.config_dir() / launch.CAPTAIN_SETTINGS))
    name = fleet.qualified(fleet.CAPTAIN, config.local().operator)
    return f'claude --settings {settings} --name {name} "/deckhand:captain"'


def _report() -> Report:
    try:
        return statusline.report(Places.here())
    except (OSError, ValueError) as problem:
        return Report(owner="unknown", blocked=f"could not be read: {type(problem).__name__}")


def _statusline_facts(report: Report) -> dict[str, Any]:
    return {
        "owner": report.owner,
        "method": report.method,
        "installed": report.installed,
        "changes": [str(path) for path in report.changes],
        "notes": list(report.notes),
        "blocked": report.blocked,
    }


def _statusline_lines(report: Report) -> list[str]:
    lines = [f"status line: {OWNERS.get(report.owner, report.owner)}"]
    if report.blocked:
        lines.append(f"status line: {report.blocked}")
    elif report.installed:
        lines.append("status line: the deckhand segment is installed")
    else:
        lines.append(f"status line: --statusline adds the segment by {METHODS[report.method]}")
        lines += [f"status line: would write {path}" for path in report.changes]
    return lines + [f"status line note: {note}" for note in report.notes]


def _suggestions(parsed: dict[str, Any]) -> list[str]:
    try:
        current = config.local()
        local = replace(current, clones={**current.clones, **parsed["clones"]})
        env = {"PATH": git.trusted_path(list(local.clones.values()))}
        protected = launch.protected(config.config_dir(), answers.state_dir())
        return [str(path) for path in sandbox.suggested_reads(env, local, protected)]
    except (Refusal, OSError):
        return []


@register("setup")
class Setup:
    def __init__(
        self, workspace: Workspace | None = None, runner: git.Runner = git.run, store: Store | None = None
    ) -> None:
        self._workspace = workspace
        self._runner = runner
        self._stores = Stores(person=store)

    def _workspace_for_run(self) -> Workspace:
        if self._workspace is not None:
            return self._workspace
        return Workspace(connect(Credentials.load(config.config_dir()), "person"))

    def _facts(self, key: str, repositories: dict[str, str]) -> tuple[dict[str, Any], str]:
        workspace = self._workspace_for_run()
        team = workspace.team(key)
        if team is None:
            return {"team": {"key": key, "found": False}}, ""
        return {
            "team": {"key": key, "found": True},
            "states": [
                {"name": s["name"], "type": s["type"], "designed": s["name"] in STATES} for s in team["states"]["nodes"]
            ],
            "automation": [
                {"event": row["event"], "state": (row["state"] or {}).get("name")}
                for row in team["gitAutomationStates"]["nodes"]
            ],
            "labels": [label["name"] for label in team["labels"]["nodes"]],
            "repositories": [{"label": label, "repository": repository} for label, repository in repositories.items()],
            "planned_changes": [change.text for change in workspace.plan(team, list(repositories))],
        }, team["id"]

    def _policy_lines(self, parsed: dict[str, Any]) -> list[str]:
        try:
            clones = {**config.local().clones, **parsed["clones"]}
            lines = [f"policy facts go in: {launch.input_folder()}"]
        except (Refusal, OSError) as error:
            return [f"policy: {error}"]
        for label, clone in sorted(clones.items()):
            try:
                actual = gh.repo_name(clone, self._runner)
                given = parsed["repositories"].get(label)
                if given and given.lower() != actual.lower():
                    lines.append(_elsewhere(label, clone, actual, given))
                lines.append(f"policy {label}: {policyfile.state(clone, label, actual, self._runner)}")
            except Refusal as error:
                lines.append(f"policy {label}: {policy.described(str(error), clone, label)}")
            except git.GitError as error:
                lines.append(f"policy {label}: {error}")
        return lines + upgrade.legacy(clones, Path.home(), self._runner)

    def _proposals(self, parsed: dict[str, Any]) -> list[tuple[str, Path, str, str]]:
        clones = {**config.local().clones, **parsed["clones"]}
        repositories = parsed["repositories"]
        found = []
        for label, path in parsed["policies"].items():
            if label not in clones:
                raise Refusal(f"--policy {label} names no clone; pass --clone {label}=PATH")
            if label not in repositories:
                raise Refusal(f"--policy {label} needs --repository {label}=owner/name")
            try:
                text = policyfile.render(label, policyfile.parse(inputs.read(path, "--policy", USAGE)))
            except Refusal as error:
                raise Refusal(f"--policy {label}: {error}") from None
            policy.Policy.parse(text, path)
            found.append((label, clones[label], repositories[label], text))
        for label in sorted(clones.keys() & repositories.keys()):
            actual = gh.repo_name(clones[label], self._runner)
            if actual.lower() != repositories[label].lower():
                raise Refusal(_elsewhere(label, clones[label], actual, repositories[label]))
        for label, clone, repository, _ in found:
            try:
                policyfile.state(clone, label, repository, self._runner)
            except Refusal as error:
                raise Refusal(policy.described(str(error), clone, label)) from None
        return found

    def context(self, args: list[str]) -> None:
        as_json = "--json" in args
        args = [arg for arg in args if arg != "--json"]
        if any(arg in STATUSLINE for arg in args) and args != ["--statusline"]:
            print(f"--statusline takes no other flag on context; {USAGE}")
            print("\n".join(_statusline_lines(_report())))
            return
        if args == ["--statusline"]:
            report = _report()
            print(json.dumps(_statusline_facts(report), indent=2) if as_json else "\n".join(_statusline_lines(report)))
            return
        if "--team-key" not in args:
            key = _configured_key()
            if not key:
                print(NEEDS)
                print("\n".join(_statusline_lines(_report())))
                return
            args = ["--team-key", key, *args]
        parsed = _parse(args)
        key = parsed["team_key"]
        facts, team_id = self._facts(key, parsed["repositories"])
        if facts["team"]["found"]:
            local = _local_files(parsed, team_id)
            facts["local_changes"] = [str(path) for path, text in local.items() if _differs(path, text)]
            facts["policies"] = self._policy_lines(parsed)
            facts["sandbox_read_suggestions"] = _suggestions(parsed)
        report = _report()
        if as_json:
            print(json.dumps({**facts, "statusline": _statusline_facts(report)}, indent=2))
            return
        if not facts["team"]["found"]:
            print(f"team {key}: no team has this key; apply refuses")
            print("\n".join(_statusline_lines(report)))
            return
        print(f"team {key}: found")
        for state in facts["states"]:
            note = "" if state["designed"] else " (outside the design, kept as is)"
            print(f"state {state['name']} ({state['type']}){note}")
        for row in facts["automation"]:
            print(f"automation {row['event']} to {row['state']}")
        for label in facts["labels"]:
            print(f"label {label}")
        for row in facts["repositories"]:
            print(f"repository {row['repository']} (label {row['label']})")
        print(f"design automation: {', '.join(f'{e} to {s}' for e, s in AUTOMATION.items())}")
        changes = facts["planned_changes"]
        print("planned changes:" if changes else "planned changes: none")
        for change in changes:
            print(f"  {change}")
        for path in facts["local_changes"]:
            print(f"would write {path}")
        for line in facts["policies"]:
            print(line)
        for path in facts["sandbox_read_suggestions"]:
            print(f"sandbox_read suggestion: {path}")
        print("\n".join(_statusline_lines(report)))
        print(f"then launch: {_launch_line()}")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        if parsed["statusline"]:
            places = Places.here()
            run = statusline.install if parsed["statusline"] == "install" else statusline.remove
            print("\n".join(run(places)))
            return
        key = parsed["team_key"]
        current = config.local()
        reach = replace(current, clones={**current.clones, **parsed["clones"]})
        sandbox.check_sandbox_read(reach, launch.protected(config.config_dir(), answers.state_dir()))
        workspace = self._workspace_for_run()
        team = workspace.team(key)
        if team is None:
            raise Refusal(f"no Linear team has the key {key}")
        files = _local_files(parsed, team["id"])
        proposals = self._proposals(parsed)
        changes = workspace.plan(team, list(parsed["repositories"]))
        workspace.apply(team, changes)
        for change in changes:
            print(f"done: {change.text}")
        if not changes:
            print("no changes")
        settings.configure(self._stores("person"), key, parsed["features_in_progress"], parsed["second_signoff"])
        for path, text in files.items():
            if _differs(path, text):
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
                print(f"wrote {path}")
        for label, clone, repo, text in proposals:
            url = policyfile.propose(clone, text, repo, self._runner)
            print(f"policy {label}: pull request open {url}" if url else f"policy {label}: on origin")
        for line in statusline.launch(Places.here()):
            print(line)
        print(_launch_line())
        sys.stdout.flush()
