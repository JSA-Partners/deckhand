from __future__ import annotations

import json
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from deckhand import commands, order, versions
from deckhand.policy import ModelTools
from deckhand.records import Record, content_hash
from deckhand.step import Refusal

if TYPE_CHECKING:
    from deckhand.features import Feature
    from deckhand.store import Store

KIND = "model"
AUTHOR = "agent:model"
LEVEL = 3
LIMIT = 65536
KEY = "model.check"
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
KEYS = ("files", "model", "config", "states", "invariants")
INVARIANT_KEYS = ("name", "says", "config", "broken")
SHAPE_RULE = "the model must be a JSON object with files, model, config, states and invariants"
SHAPE: dict[str, str] = {
    "files": "an object from each repository path the checker reads to the text of that file",
    "model": "the path in files the checker reads as the model",
    "config": "the path in files of the main config, which checks every invariant",
    "states": "one line per state variable and the values it takes, for the person",
    "invariants": (
        "a list of {name, says, config, broken}: name a plain name, says one sentence for the person,"
        " config a path in files that checks this invariant alone, broken an object from paths to the"
        " replacement text that makes this invariant fail"
    ),
}
VARIABLES: dict[str, str] = {
    "DECKHAND_MODEL": "the absolute path of the model file in this run's temporary directory",
    "DECKHAND_MODEL_CONFIG": "the absolute path of this run's config in the same directory",
    "DECKHAND_INVARIANT": "the invariant this run checks, unset on the run of the main config",
    "DECKHAND_REPOSITORY": "a checkout of the repository at origin's default branch",
}


@dataclass(frozen=True)
class Invariant:
    name: str
    says: str
    config: str
    broken: dict[str, str]


@dataclass(frozen=True)
class Model:
    files: dict[str, str]
    model: str
    config: str
    states: list[str]
    invariants: list[Invariant]


@dataclass(frozen=True)
class Verdict:
    checked: bool
    failed: str | None
    key: str | None
    tail: str | None
    missing: bool
    code: int | None = None


def _texts(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


def _invariant(n: int, value: Any) -> Invariant:
    if (
        not isinstance(value, dict)
        or sorted(value) != sorted(INVARIANT_KEYS)
        or not isinstance(value["name"], str)
        or not isinstance(value["says"], str)
        or not value["says"].strip()
        or not isinstance(value["config"], str)
        or not _texts(value["broken"])
    ):
        raise Refusal(f"invariant {n} must be an object with name, says, config and broken")
    return Invariant(value["name"], value["says"], value["config"], value["broken"])


def _shaped(text: str) -> Model:
    try:
        found = json.loads(text)
    except json.JSONDecodeError:
        raise Refusal(SHAPE_RULE) from None
    try:
        json.dumps(found, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise Refusal("the model must be valid UTF-8") from None
    if (
        not isinstance(found, dict)
        or sorted(found) != sorted(KEYS)
        or not _texts(found["files"])
        or not isinstance(found["model"], str)
        or not isinstance(found["config"], str)
        or not isinstance(found["invariants"], list)
    ):
        raise Refusal(SHAPE_RULE)
    states = found["states"]
    if not isinstance(states, list) or not states or not all(isinstance(s, str) and s for s in states):
        raise Refusal("states must be a non-empty list of non-empty strings")
    invariants = [_invariant(n, value) for n, value in enumerate(found["invariants"], 1)]
    return Model(found["files"], found["model"], found["config"], states, invariants)


def inside(path: str) -> None:
    parts = path.split("/")
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or "\0" in path
        or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts)
    ):
        raise Refusal(f"path {path} must be relative, inside the repository and outside .git")
    if not path.isascii():
        raise Refusal(f"path {path} must be ASCII")


# Encoded as Record.to_json encodes it, so the cap bounds what the record carries.
def _serialized(model: Model) -> str:
    return json.dumps(asdict(model), sort_keys=True)


def no_folder_is_a_file(paths: set[str]) -> None:
    for path in sorted(paths):
        parts = path.split("/")
        for end in range(1, len(parts)):
            prefix = "/".join(parts[:end])
            if prefix in paths:
                raise Refusal(f"path {prefix} is both a file and a folder")


def no_two_differ_in_case(paths: set[str]) -> None:
    names = {"/".join(path.split("/")[:end]) for path in paths for end in range(1, path.count("/") + 2)}
    seen: dict[str, str] = {}
    for name in sorted(names):
        first = seen.setdefault(name.lower(), name)
        if first != name:
            raise Refusal(f"paths {first} and {name} differ only in case")


def union(found: dict[str, Model]) -> dict[str, str]:
    files: dict[str, str] = {}
    owner: dict[str, str] = {}
    for ref, model in found.items():
        for path, text in model.files.items():
            if files.setdefault(path, text) != text:
                raise Refusal(f"{path} has different text in the models of {owner[path]} and {ref}")
            owner.setdefault(path, ref)
    no_folder_is_a_file(set(files))
    no_two_differ_in_case(set(files))
    return files


def parse(text: str) -> Model:
    model = _shaped(text)
    size = len(_serialized(model).encode("utf-8"))
    if size > LIMIT:
        raise Refusal(f"the model is {size} bytes; the limit is {LIMIT}")
    paths = {*model.files, *(p for i in model.invariants for p in i.broken)}
    for path in [*paths, model.model, model.config, *(i.config for i in model.invariants)]:
        inside(path)
    no_folder_is_a_file(paths)
    no_two_differ_in_case(paths)
    if model.model not in model.files or model.config not in model.files:
        raise Refusal("model and config must be paths in files")
    if not model.invariants:
        raise Refusal("the model needs at least one invariant")
    seen: set[str] = set()
    for n, invariant in enumerate(model.invariants, 1):
        if not NAME.fullmatch(invariant.name):
            raise Refusal(f"invariant name {invariant.name} must match {NAME.pattern}")
        if invariant.name in seen:
            raise Refusal(f"invariant {invariant.name} appears twice")
        seen.add(invariant.name)
        if invariant.config not in model.files:
            raise Refusal(f"invariant {n} config must be a path in files")
        if not invariant.broken:
            raise Refusal(f"invariant {n} broken must change at least one file")
        if model.files | invariant.broken == model.files:
            raise Refusal(f"invariant {n} broken copy equals the model")
    return model


def version(model: Model) -> str:
    return content_hash(_serialized(model))


@dataclass(frozen=True)
class _Run:
    config: str
    invariant: str | None
    overlay: dict[str, str]
    failed: str


def _runs(model: Model) -> list[_Run]:
    found = [_Run(model.config, None, {}, f"the model does not hold under {model.config}")]
    for i in model.invariants:
        found.append(_Run(i.config, i.name, {}, f"invariant {i.name} does not hold on the model"))
        found.append(_Run(i.config, i.name, i.broken, f"invariant {i.name} does not fail on its broken copy"))
    return found


def _one(model: Model, run: _Run, tools: ModelTools, repository: Path, runner: commands.Runner) -> commands.Outcome:
    with tempfile.TemporaryDirectory(prefix="deckhand-model-") as held:
        root = Path(held).resolve()
        for path, text in (model.files | run.overlay).items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        env = {
            "DECKHAND_MODEL": str(root / model.model),
            "DECKHAND_MODEL_CONFIG": str(root / run.config),
            "DECKHAND_REPOSITORY": str(repository),
        }
        if run.invariant is not None:
            env["DECKHAND_INVARIANT"] = run.invariant
        expect = tools.violation if run.overlay else (0,)
        return runner(commands.Command(KEY, tools.check, root, env, expect))


def main(model: Model, tools: ModelTools, repository: Path, runner: commands.Runner) -> commands.Outcome:
    return _one(model, _runs(model)[0], tools, repository, runner)


def check(model: Model, tools: ModelTools, repository: Path, runner: commands.Runner) -> Verdict:
    for run in _runs(model):
        outcome = _one(model, run, tools, repository, runner)
        if outcome.missing:
            failed = f"the command for {KEY} was not found (exit {outcome.code})"
            return Verdict(False, failed, KEY, outcome.tail, True, outcome.code)
        if not outcome.passed:
            return Verdict(False, run.failed, KEY, outcome.tail, False, outcome.code)
    return Verdict(True, None, None, None, False)


def record(story: str, model: Model, verdict: Verdict, tools: ModelTools) -> Record:
    data = {
        "model": asdict(model),
        "checked": verdict.checked,
        "failed": verdict.failed,
        "tail": verdict.tail,
        "command": tools.check,
        "violation": list(tools.violation),
    }
    return Record(KIND, story, version(model), AUTHOR, data)


def held(records: list[Record], story: str) -> Record | None:
    found = [r for r in records if r.kind == KIND and r.subject == story and r.author == AUTHOR]
    return found[-1] if found else None


def _parsed(found: Record) -> Model | None:
    try:
        return parse(json.dumps(found.data.get("model")))
    except Refusal:
        return None


def checked(records: list[Record], story: str) -> Model | None:
    found = held(records, story)
    if found is None or found.data.get("checked") is not True:
        return None
    return _parsed(found)


def gap(records: list[Record], story: dict) -> str | None:
    ref, found = story["identifier"], held(records, story["id"])
    if found is not None and found.data.get("checked") is not True:
        return f"{ref}: its model failed: {found.data.get('failed')}"
    if checked(records, story["id"]) is None:
        return f"{ref}: tier 3 needs a model its repository's checker holds"
    return None


def shown(records: list[Record], story: str) -> list[str]:
    found = held(records, story)
    if found is None:
        return []
    passed = found.data.get("checked") is True
    lines = [
        "model: checked, each invariant fails on its broken copy"
        if passed
        else f"model: failed: {found.data.get('failed')}"
    ]
    model = _parsed(found)
    if model is None:
        return lines
    lines += ["states:", *(f"- {state}" for state in model.states)]
    return lines + ["invariants:", *(f"- {i.name}: {i.says}" for i in model.invariants)]


@dataclass(frozen=True)
class Skeletons:
    first: dict[str, dict]
    edges: list[tuple[str, str]]


def skeletons(store: Store, feature: Feature) -> Skeletons:
    found = order.edges(store, feature)
    first: dict[tuple[str, ...], dict] = {}
    by_id: dict[str, dict] = {}
    for story in order.build_order(feature.live, found)[0]:
        by_id[story["id"]] = first.setdefault(tuple(versions.repositories(store, story)), story)
    return Skeletons(by_id, found)


def tier_three(feature: Feature, story: dict) -> bool:
    found = versions.tier(feature.records.get(story["id"], []), story["id"])
    return found is not None and found.level == LEVEL


def skeleton(found: Skeletons, story: dict) -> dict:
    return found.first.get(story["id"], story)


def carried(found: Skeletons, feature: Feature, story: dict) -> dict[str, Model]:
    held_models: dict[str, Model] = {}
    for other in feature.live:
        if skeleton(found, other)["id"] != story["id"] or not tier_three(feature, other):
            continue
        held_model = checked(feature.records.get(other["id"], []), other["id"])
        if held_model is not None:
            held_models[other["identifier"]] = held_model
    return held_models


def _reaches(start: str, goal: str, found: list[tuple[str, str]]) -> bool:
    seen, stack = {start}, [start]
    while stack:
        here = stack.pop()
        for blocker, blocked in found:
            if blocker == here and blocked not in seen:
                seen.add(blocked)
                stack.append(blocked)
    return goal in seen


def skeleton_gap(found: Skeletons, feature: Feature, story: dict) -> str | None:
    if not tier_three(feature, story):
        return None
    first = skeleton(found, story)
    if first["id"] == story["id"] or _reaches(first["id"], story["id"], found.edges):
        return None
    return f"{story['identifier']} at tier 3 must depend on {first['identifier']}, which commits its model"


def union_gap(found: Skeletons, feature: Feature, story: dict) -> str | None:
    held = carried(found, feature, story)
    try:
        union(held)
    except Refusal as refused:
        return f"{story['identifier']}: the models of {' and '.join(held)} cannot be written together: {refused.rule}"
    return None
