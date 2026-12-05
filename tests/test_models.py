from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deckhand import commands, models
from deckhand.commands import Command, Outcome
from deckhand.features import Feature
from deckhand.models import Invariant, Model
from deckhand.policy import ModelTools
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store.fake import FakeStore

TOOLS = ModelTools("check the model", (12,))
GOOD = "VARIABLE holder\n"
REPOSITORY = Path("/repository")


def shape(**over: object) -> dict:
    found: dict = {
        "files": {"spec/Lock.model": GOOD, "spec/Lock.cfg": "all", "spec/A.cfg": "A", "spec/B.cfg": "B"},
        "model": "spec/Lock.model",
        "config": "spec/Lock.cfg",
        "states": ["holder: none, p1 or p2"],
        "invariants": [
            {"name": "A", "says": "One writer at a time.", "config": "spec/A.cfg",
             "broken": {"spec/Lock.model": "VARIABLE holder broken A\n"}},
            {"name": "B", "says": "A lock is released.", "config": "spec/B.cfg",
             "broken": {"spec/Lock.model": "VARIABLE holder broken B\n"}},
        ],
    }  # fmt: skip
    return found | over


def model(**over: object) -> Model:
    return models.parse(json.dumps(shape(**over)))


class Checker:
    def __init__(self, codes: dict[tuple[str, bool], int] | None = None, default_broken: int = 12) -> None:
        self.codes = codes or {}
        self.default_broken = default_broken
        self.ran: list[Command] = []
        self.seen: list[tuple[str, bool, str | None]] = []

    def __call__(self, command: Command) -> Outcome:
        self.ran.append(command)
        assert command.cwd.is_dir()
        config = Path(command.env["DECKHAND_MODEL_CONFIG"])
        source = Path(command.env["DECKHAND_MODEL"])
        assert config.is_absolute() and config.is_relative_to(command.cwd)
        assert source.is_absolute() and source.is_relative_to(command.cwd)
        broken = source.read_text(encoding="utf-8") != GOOD
        self.seen.append((config.name, broken, command.env.get("DECKHAND_INVARIANT")))
        default = self.default_broken if broken else 0
        code = self.codes.get((config.name, broken), default)
        return Outcome(command, code, f"exit {code}")


def test_a_model_that_holds_and_whose_invariants_each_fail_is_checked():
    checker = Checker()
    verdict = models.check(model(), TOOLS, REPOSITORY, checker)
    assert verdict == models.Verdict(True, None, None, None, False)
    assert checker.seen == [
        ("Lock.cfg", False, None),
        ("A.cfg", False, "A"),
        ("A.cfg", True, "A"),
        ("B.cfg", False, "B"),
        ("B.cfg", True, "B"),
    ]
    assert [c.expect for c in checker.ran] == [(0,), (0,), (12,), (0,), (12,)]
    assert all(c.run == "check the model" and c.key == "model.check" and c.scrubbed for c in checker.ran)
    assert all(c.env["DECKHAND_REPOSITORY"] == str(REPOSITORY) for c in checker.ran)
    assert len({c.cwd for c in checker.ran}) == 5
    assert not any(c.cwd.exists() for c in checker.ran)


def test_every_file_is_written_and_the_overlay_only_on_its_run(tmp_path: Path):
    texts: list[dict[str, str]] = []

    def runner(command: Command) -> Outcome:
        root = command.cwd
        texts.append({str(p.relative_to(root)): p.read_text() for p in root.rglob("*") if p.is_file()})
        broken = command.expect != (0,)
        return Outcome(command, 12 if broken else 0, "")

    models.check(model(), TOOLS, REPOSITORY, runner)
    files = shape()["files"]
    assert texts[0] == texts[1] == texts[3] == files
    assert texts[2] == files | {"spec/Lock.model": "VARIABLE holder broken A\n"}
    assert texts[4] == files | {"spec/Lock.model": "VARIABLE holder broken B\n"}


def test_a_broken_copy_that_does_not_parse_is_not_a_kill():
    checker = Checker({("A.cfg", True): 150})
    verdict = models.check(model(), TOOLS, REPOSITORY, checker)
    assert (verdict.checked, verdict.failed, verdict.missing) == (
        False,
        "invariant A does not fail on its broken copy",
        False,
    )
    assert verdict.tail == "exit 150"
    assert len(checker.ran) == 3


@pytest.mark.parametrize("code", [126, 127])
def test_a_missing_checker_names_the_policy_key(code: int):
    checker = Checker({("Lock.cfg", False): code})
    verdict = models.check(model(), TOOLS, REPOSITORY, checker)
    assert (verdict.checked, verdict.missing, verdict.key, verdict.code) == (False, True, "model.check", code)
    assert len(checker.ran) == 1


def test_a_missing_checker_on_a_broken_run_is_not_a_kill():
    checker = Checker({("A.cfg", True): 127})
    verdict = models.check(model(), TOOLS, REPOSITORY, checker)
    assert (verdict.checked, verdict.missing, verdict.code) == (False, True, 127)


def test_an_invariant_that_does_not_hold_on_the_good_model_fails_first():
    checker = Checker({("A.cfg", False): 12})
    verdict = models.check(model(), TOOLS, REPOSITORY, checker)
    assert verdict.failed == "invariant A does not hold on the model"
    assert len(checker.ran) == 2


def test_a_model_that_fails_under_its_main_config_stops_there():
    checker = Checker({("Lock.cfg", False): 12})
    verdict = models.check(model(), TOOLS, REPOSITORY, checker)
    assert (verdict.checked, verdict.failed) == (False, "the model does not hold under spec/Lock.cfg")
    assert len(checker.ran) == 1


def test_every_temporary_directory_is_gone_when_the_checker_raises():
    cwds: list[Path] = []

    def runner(command: Command) -> Outcome:
        cwds.append(command.cwd)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        models.check(model(), TOOLS, REPOSITORY, runner)
    assert cwds and not cwds[0].exists()


def test_a_name_reaches_the_command_only_as_a_variable():
    checker = Checker()
    models.check(model(), TOOLS, REPOSITORY, checker)
    assert {c.run for c in checker.ran} == {"check the model"}


ESCAPES = ["../x", "/etc/passwd", "a/../../b", ".git/config", "a/.GIT/x", "a\\b", "", "a//b", "./a", "a/", "a\0b"]


@pytest.mark.parametrize("bad", ESCAPES)
def test_a_model_path_that_escapes_is_refused(bad: str):
    rule = f"path {bad} must be relative, inside the repository and outside .git"
    files = shape()["files"] | {bad: "x"}
    with pytest.raises(Refusal) as caught:
        model(files=files)
    assert caught.value.rule == rule
    broken = shape()
    broken["invariants"][0]["broken"] = {bad: "x"}
    with pytest.raises(Refusal) as caught:
        models.parse(json.dumps(broken))
    assert caught.value.rule == rule


@pytest.mark.parametrize("bad", [".claude/\u017fettings.json", "spec/caf\u00e9.cfg"])
def test_a_model_path_outside_ascii_is_refused(bad: str):
    with pytest.raises(Refusal) as caught:
        model(files=shape()["files"] | {bad: "x"})
    assert caught.value.rule == f"path {bad} must be ASCII"


@pytest.mark.parametrize("bad", ["../../.ssh/x", "/etc/passwd"])
def test_a_model_or_config_that_escapes_is_refused(bad: str):
    with pytest.raises(Refusal, match="must be relative, inside the repository and outside .git"):
        model(model=bad)
    with pytest.raises(Refusal, match="must be relative, inside the repository and outside .git"):
        model(config=bad)


@pytest.mark.parametrize("name", ["$(rm -rf ~)", "1A", "a-b", "", "A" * 65, "a b"])
def test_an_invariant_name_that_is_not_a_plain_name_is_refused(name: str):
    found = shape()
    found["invariants"][0]["name"] = name
    with pytest.raises(Refusal) as caught:
        models.parse(json.dumps(found))
    assert caught.value.rule == f"invariant name {name} must match [A-Za-z][A-Za-z0-9_]{{0,63}}"


def test_a_file_that_is_also_a_folder_is_refused():
    with pytest.raises(Refusal, match="^path spec/Lock.cfg is both a file and a folder$"):
        model(files=shape()["files"] | {"spec/Lock.cfg/x": "y"})


@pytest.mark.parametrize(
    ("files", "broken", "first", "second"),
    [
        ({"spec/lock.model": "x"}, {}, "spec/Lock.model", "spec/lock.model"),
        ({}, {"spec/a.cfg": "x"}, "spec/A.cfg", "spec/a.cfg"),
        ({"Lock": "x", "lock/y": "z"}, {}, "Lock", "lock"),
        ({"Spec/x": "y"}, {}, "Spec", "spec"),
    ],
)
def test_paths_that_differ_only_in_case_are_refused(files: dict, broken: dict, first: str, second: str):
    found = shape(files=shape()["files"] | files)
    found["invariants"][0]["broken"] |= broken
    with pytest.raises(Refusal) as caught:
        models.parse(json.dumps(found))
    assert caught.value.rule == f"paths {first} and {second} differ only in case"


@pytest.mark.parametrize(
    ("change", "rule"),
    [
        (lambda m: "[1]", "the model must be a JSON object with files, model, config, states and invariants"),
        (lambda m: "{", "the model must be a JSON object with files, model, config, states and invariants"),
        (lambda m: json.dumps({**m, "extra": 1}), "the model must be a JSON object with files, model, config,"
         " states and invariants"),
        (lambda m: json.dumps({**m, "files": {"a": 1}}), "the model must be a JSON object with files, model,"
         " config, states and invariants"),
        (lambda m: json.dumps({**m, "model": "spec/None"}), "model and config must be paths in files"),
        (lambda m: json.dumps({**m, "config": "spec/None"}), "model and config must be paths in files"),
        (lambda m: json.dumps({**m, "states": []}), "states must be a non-empty list of non-empty strings"),
        (lambda m: json.dumps({**m, "states": [""]}), "states must be a non-empty list of non-empty strings"),
        (lambda m: json.dumps({**m, "invariants": []}), "the model needs at least one invariant"),
        (lambda m: json.dumps({**m, "invariants": [m["invariants"][0]] * 2}), "invariant A appears twice"),
        (lambda m: json.dumps({**m, "invariants": [m["invariants"][0] | {"config": "spec/None"}]}),
         "invariant 1 config must be a path in files"),
        (lambda m: json.dumps({**m, "invariants": [m["invariants"][0] | {"broken": {}}]}),
         "invariant 1 broken must change at least one file"),
        (lambda m: json.dumps({**m, "invariants": [m["invariants"][0] | {"broken": {"spec/A.cfg": "A"}}]}),
         "invariant 1 broken copy equals the model"),
        (lambda m: json.dumps({**m, "invariants": [m["invariants"][0] | {"says": ""}]}),
         "invariant 1 must be an object with name, says, config and broken"),
        (lambda m: json.dumps({**m, "invariants": [{"name": "A"}]}),
         "invariant 1 must be an object with name, says, config and broken"),
    ],
)  # fmt: skip
def test_a_malformed_model_names_the_rule(change, rule: str):
    with pytest.raises(Refusal) as caught:
        models.parse(change(shape()))
    assert caught.value.rule == rule


def test_an_invariant_may_bring_a_new_file_in_its_broken_copy():
    found = shape()
    found["invariants"][0]["broken"] = {"spec/Extra.cfg": "Broken = guard"}
    assert models.parse(json.dumps(found)).invariants[0].broken == {"spec/Extra.cfg": "Broken = guard"}


def serialized_size(found: dict) -> int:
    return len(json.dumps(found, sort_keys=True).encode())


def padded(pad: str) -> dict:
    return shape(files=shape()["files"] | {"spec/Pad": pad})


def test_a_model_over_the_limit_is_refused():
    room = models.LIMIT - serialized_size(padded(""))
    assert model(files=padded("x" * room)["files"]).files["spec/Pad"]
    with pytest.raises(Refusal) as caught:
        model(files=padded("x" * (room + 1))["files"])
    assert caught.value.rule == f"the model is {models.LIMIT + 1} bytes; the limit is 65536"


@pytest.mark.parametrize(
    "found",
    [
        shape(states=["holder: " + "p" * 1000] * 70),
        padded("\x01" * 11000),
        shape(invariants=[shape()["invariants"][0] | {"says": "One writer. " * 6000}]),
    ],
    ids=["states", "escaped", "says"],
)
def test_a_model_with_small_files_over_the_limit_when_serialized_is_refused(found: dict):
    size = serialized_size(found)
    assert size > models.LIMIT
    with pytest.raises(Refusal) as caught:
        models.parse(json.dumps(found))
    assert caught.value.rule == f"the model is {size} bytes; the limit is 65536"


VERDICT_ALLOWANCE = 4096


def test_a_model_at_the_limit_keeps_its_record_bounded():
    room = models.LIMIT - serialized_size(padded(""))
    controls = room // 6
    found = model(files=padded("\x01" * controls + "x" * (room - 6 * controls))["files"])
    assert len(json.dumps(asdict(found), sort_keys=True).encode()) == models.LIMIT
    tail = "\n".join(["E" + "r" * 79] * 20)
    verdict = models.Verdict(False, "invariant A does not fail on its broken copy", models.KEY, tail, False, 12)
    body = models.record("s1", found, verdict, TOOLS).to_json()
    assert len(body.encode()) <= models.LIMIT + VERDICT_ALLOWANCE


def test_a_parsed_model_round_trips_through_its_record():
    found = model()
    assert models.parse(json.dumps(asdict(found))) == found


@st.composite
def small_models(draw) -> Model:
    names = st.text("ab", min_size=1, max_size=3)
    texts = st.text("xy", max_size=3)
    files = draw(st.dictionaries(names.map(lambda n: f"f/{n}"), texts, min_size=1, max_size=3))
    paths = sorted(files)
    invariants = [
        Invariant(
            draw(st.sampled_from(["A", "B"])) + str(n),
            draw(texts),
            draw(st.sampled_from(paths)),
            {draw(st.sampled_from(paths)): draw(texts)},
        )
        for n in range(draw(st.integers(1, 2)))
    ]
    return Model(files, paths[0], paths[-1], draw(st.lists(texts, min_size=1, max_size=2)), invariants)


@given(small_models(), st.sampled_from(["file", "state", "invariant"]))
def test_the_version_changes_with_any_file_state_or_invariant(found: Model, part: str):
    if part == "file":
        path = next(iter(found.files))
        changed = replace(found, files=found.files | {path: found.files[path] + "z"})
    elif part == "state":
        changed = replace(found, states=[*found.states, "z"])
    else:
        first = found.invariants[0]
        changed = replace(found, invariants=[replace(first, says=first.says + "z"), *found.invariants[1:]])
    assert models.version(found) == models.version(replace(found))
    assert models.version(changed) != models.version(found)


def recorded(found: Model, verdict: models.Verdict, story: str = "s1") -> Record:
    return models.record(story, found, verdict, TOOLS)


PASS = models.Verdict(True, None, None, None, False)
FAIL = models.Verdict(False, "invariant A does not fail on its broken copy", None, "exit 150", False)


def test_the_record_carries_the_model_and_the_verdict():
    found = model()
    held = recorded(found, FAIL)
    assert (held.kind, held.subject, held.version, held.author) == ("model", "s1", models.version(found), "agent:model")
    assert held.data == {
        "model": asdict(found),
        "checked": False,
        "failed": "invariant A does not fail on its broken copy",
        "tail": "exit 150",
        "command": "check the model",
        "violation": [12],
    }


def test_the_latest_record_of_its_author_is_held():
    found = model()
    other = Record("model", "s1", "v", "person:x", {"checked": True})
    records = [recorded(found, PASS), recorded(found, FAIL), other, recorded(found, PASS, "s2")]
    assert models.held(records, "s1") == recorded(found, FAIL)
    assert models.checked(records, "s1") is None
    assert models.checked([*records, recorded(found, PASS)], "s1") == found


def test_a_held_record_that_does_not_parse_is_not_checked():
    broken = replace(recorded(model(), PASS), data={"checked": True, "model": {"files": 1}})
    assert models.checked([broken], "s1") is None


STORY = {"id": "s1", "identifier": "ACME-1"}


def test_a_tier_three_story_without_a_checked_model_is_a_gap():
    assert models.gap([], STORY) == "ACME-1: tier 3 needs a model its repository's checker holds"
    assert models.gap([recorded(model(), FAIL)], STORY) == (
        "ACME-1: its model failed: invariant A does not fail on its broken copy"
    )
    assert models.gap([recorded(model(), PASS)], STORY) is None


def test_the_approval_lines_show_the_states_and_invariants():
    assert models.shown([recorded(model(), PASS)], "s1") == [
        "model: checked, each invariant fails on its broken copy",
        "states:",
        "- holder: none, p1 or p2",
        "invariants:",
        "- A: One writer at a time.",
        "- B: A lock is released.",
    ]
    assert models.shown([recorded(model(), FAIL)], "s1")[0] == (
        "model: failed: invariant A does not fail on its broken copy"
    )
    assert models.shown([], "s1") == []


def test_the_shape_names_every_key_the_model_takes():
    assert list(models.SHAPE) == ["files", "model", "config", "states", "invariants"]
    assert set(models.VARIABLES) == {
        "DECKHAND_MODEL",
        "DECKHAND_MODEL_CONFIG",
        "DECKHAND_INVARIANT",
        "DECKHAND_REPOSITORY",
    }


def test_a_real_shell_reads_every_name_from_its_variables(tmp_path: Path):
    odd = "spec/$(touch pwned) x.model"
    files = {odd if k == "spec/Lock.model" else k: v for k, v in shape()["files"].items()}
    found = shape(files=files, model=odd)
    for invariant in found["invariants"]:
        invariant["broken"] = {odd: invariant["broken"]["spec/Lock.model"]}
    script = (
        'test "$PWD" = "$(dirname "$(dirname "$DECKHAND_MODEL")")" || exit 3;'
        ' test -f "$DECKHAND_MODEL_CONFIG" && test "$DECKHAND_REPOSITORY" = "$REPO" || exit 4;'
        ' if grep -q broken "$DECKHAND_MODEL"; then grep -q "broken $DECKHAND_INVARIANT" "$DECKHAND_MODEL" && exit 12;'
        " exit 5; fi; exit 0"
    )
    tools = ModelTools(script.replace("$REPO", str(tmp_path)), (12,))
    assert models.check(models.parse(json.dumps(found)), tools, tmp_path, commands.run).checked is True
    assert not list(tmp_path.rglob("pwned")) and not Path("pwned").exists()
    verdict = models.check(model(), ModelTools("exit 12", (12,)), tmp_path, commands.run)
    assert verdict.failed == "the model does not hold under spec/Lock.cfg"


def test_text_that_is_not_utf8_is_refused():
    with pytest.raises(Refusal, match="^the model must be valid UTF-8$"):
        models.parse(json.dumps(shape(files=shape()["files"] | {"spec/Pad": "\ud800"})))


def member(id: str, number: int, label: str = "widgets", state: str = "Backlog") -> dict:
    return {
        "id": id, "identifier": f"ACME-{number}", "number": number, "state": state,
        "team": "ACME", "labels": [label],
    }  # fmt: skip


def tiered(level: int, story: str) -> Record:
    fact = {3: "concurrency", 2: "multi_step"}[level]
    return Record("tier", story, "v1", "agent:stories", {"answer": "x", "fact": fact, "level": level})


def layout(
    stories: list[dict], levels: dict[str, int], blocks: list[tuple[str, str]] = ()
) -> tuple[FakeStore, Feature]:
    store = FakeStore()
    store.add_repository_label("ACME", "widgets")
    store.add_repository_label("ACME", "gadgets")
    for blocker, blocked in blocks:
        store.relate(blocker, blocked)
    records: dict[str, list[Record]] = {}
    for id, level in levels.items():
        records[id] = [tiered(level, id)]
    project = {"id": "p", "name": "Feature", "description": "", "start_date": None, "target_date": None}
    return store, Feature(project, stories, records)


def with_model(feature: Feature, story: str, found: Model) -> None:
    feature.records.setdefault(story, []).append(recorded(found, PASS, story))


def test_the_skeleton_is_the_first_live_story_of_the_repository_in_build_order():
    stories = [member("a", 1, "gadgets"), member("b", 2), member("c", 3), member("d", 4)]
    store, feature = layout(stories, {}, [("d", "b"), ("d", "c")])
    assert models.skeleton(models.skeletons(store, feature), stories[2])["id"] == "d"
    assert models.skeleton(models.skeletons(store, feature), stories[3])["id"] == "d"
    assert models.skeleton(models.skeletons(store, feature), stories[0])["id"] == "a"


def test_a_dropped_story_is_never_the_skeleton():
    stories = [member("a", 1, state="Canceled"), member("b", 2)]
    store, feature = layout(stories, {})
    assert models.skeleton(models.skeletons(store, feature), stories[1])["id"] == "b"


def test_a_skeleton_carries_every_model_of_its_repository():
    stories = [member("a", 1, "gadgets"), member("b", 2), member("c", 3), member("d", 4, "gadgets")]
    store, feature = layout(stories, {"a": 3, "b": 2, "c": 3, "d": 3})
    for id in ("a", "c", "d"):
        with_model(feature, id, model())
    with_model(feature, "b", model())
    assert set(models.carried(models.skeletons(store, feature), feature, stories[0])) == {"ACME-1", "ACME-4"}
    assert set(models.carried(models.skeletons(store, feature), feature, stories[1])) == {"ACME-3"}
    assert models.carried(models.skeletons(store, feature), feature, stories[2]) == {}
    assert models.carried(models.skeletons(store, feature), feature, stories[3]) == {}


def test_a_skeleton_carries_only_checked_models():
    stories = [member("a", 1), member("b", 2)]
    store, feature = layout(stories, {"a": 3, "b": 3})
    with_model(feature, "a", model())
    feature.records["b"].append(recorded(model(), FAIL, "b"))
    assert set(models.carried(models.skeletons(store, feature), feature, stories[0])) == {"ACME-1"}
    assert models.carried(models.skeletons(store, feature), feature, stories[0])["ACME-1"] == model()


def test_a_tier_three_story_must_depend_on_its_skeleton():
    stories = [member("a", 1), member("b", 2), member("c", 3), member("g", 4, "gadgets")]
    levels = {"a": 3, "b": 3, "c": 3, "g": 3}
    store, feature = layout(stories, levels, [("a", "b"), ("b", "c")])
    assert models.skeleton_gap(models.skeletons(store, feature), feature, stories[0]) is None
    assert models.skeleton_gap(models.skeletons(store, feature), feature, stories[1]) is None
    assert models.skeleton_gap(models.skeletons(store, feature), feature, stories[2]) is None
    assert models.skeleton_gap(models.skeletons(store, feature), feature, stories[3]) is None
    store, feature = layout(stories, levels, [("a", "b")])
    assert models.skeleton_gap(models.skeletons(store, feature), feature, stories[2]) == (
        "ACME-3 at tier 3 must depend on ACME-1, which commits its model"
    )
    assert models.skeleton_gap(models.skeletons(store, feature), feature, stories[1]) is None


def test_only_tier_three_stories_need_to_depend_on_the_skeleton():
    stories = [member("a", 1), member("b", 2)]
    store, feature = layout(stories, {"a": 3, "b": 2})
    assert models.skeleton_gap(models.skeletons(store, feature), feature, stories[1]) is None
