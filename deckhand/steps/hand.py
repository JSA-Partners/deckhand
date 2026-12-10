from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

from deckhand import answers, claims, clock, config, crew, features, fleet, git, inputs, launch, spikes, timebox
from deckhand.policy import Policy
from deckhand.step import Refusal, register, team_key
from deckhand.steps.build import require_base
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.open import Stores
from deckhand.store.state import LocalState

USAGE = (
    "hand takes [--team-key KEY]; context [--json],"
    f" or apply spike --repository LABEL --file QUESTION.md (one line, at most {spikes.MAX_QUESTION} characters)"
    f" --name NAME (at most {spikes.MAX_NAME} characters) [--box MINUTES] [--project ID]"
)


def _parse(args: list[str]) -> dict:
    found: dict = {"words": [], "json": False}
    rest = iter(args)
    for arg in rest:
        if arg == "--json":
            found["json"] = True
        elif arg in ("--team-key", "--project", "--repository", "--file", "--name", "--box"):
            found[arg[2:].replace("-", "_")] = next(rest, "")
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    return found


@register("hand")
class Hand:
    def __init__(
        self,
        store: Store | None = None,
        runner: git.Runner = git.run,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._stores = Stores(app=store, person=store)
        self._runner = runner
        self._now = now

    def _app(self) -> Store:
        return self._stores("app")

    def _fleet(self) -> fleet.Fleet:
        read = fleet.read(self._runner)
        if read.note:
            raise Refusal(read.note)
        return read

    def context(self, args: list[str]) -> None:
        parsed = _parse(args)
        if parsed["words"]:
            raise Refusal(f"context takes no REF; {USAGE}")
        read = fleet.read(self._runner)
        feature = features.current(self._app(), team_key(parsed), partial(claims.here, self._stores.person))
        held = [*sorted(fleet.hands(read.sessions).items()), *sorted(fleet.spikes(read.sessions).items())]
        facts = {
            "notes": [read.note] if read.note else [],
            "feature": feature.project["name"] if feature is not None else None,
            "live": [{"name": s.name, "state": s.state, "status": s.status} for _, s in held if fleet.live(s)],
        }
        if parsed["json"]:
            print(json.dumps(facts, indent=2))
            return
        _print(facts)

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        if parsed["words"] != ["spike"]:
            raise Refusal(f"apply takes spike; {USAGE}")
        self._spike(team_key(parsed), parsed, _minutes(parsed))

    def _spike(self, team: str, parsed: dict, minutes: int) -> None:
        label = parsed.get("repository", "")
        question = spikes.question_of(inputs.read(parsed.get("file", ""), "--file", USAGE))
        if "name" not in parsed:
            raise Refusal(f"spike needs --name NAME; {USAGE}")
        name = spikes.name_of(parsed["name"])
        store = self._app()
        feature = crew.planned(store, team, claims.here(self._stores.person), parsed.get("project", ""))
        if feature.stories:
            raise Refusal(
                f"{features.describe(feature.project)} already has stories; a spike runs before the story map"
            )
        clones = config.local().clones
        clone = clones.get(label)
        if clone is None:
            where, labels = config.config_dir() / config.FILE, ", ".join(sorted(clones)) or "none"
            raise Refusal(f"no clone for {label or 'a repository'} in {where}; pass --repository with one of: {labels}")
        Policy.load(clone, self._runner)
        read = self._fleet()
        key = spikes.key(feature.project["id"], question)
        if any(spikes.key_of(feature.project["id"], document) == key for document in spikes.answered(store, feature)):
            raise Refusal(f"spike {key} has answered; read it with deckhand plan context spike {key}")
        hand = fleet.spike_name(key)
        session = fleet.spikes(read.sessions).get(key)
        if session is not None and fleet.alive(session):
            print(f"{hand} is already live")
            return
        _free_slot(read)
        require_base(clone, self._runner)
        asked = spikes.question_path(answers.state_dir(), key)
        asked.parent.mkdir(parents=True, exist_ok=True)
        asked.write_text(question, encoding="utf-8")
        spikes.save_name(answers.state_dir(), key, name)
        with LocalState(default_path()) as rows:
            rows.want(hand, key, "", launch.SPIKE, str(git.worktree_path(clone, hand)))
            rows.put(timebox.ROW.format(key=key), timebox.row(minutes, clock.stamp(self._now())))
        print(f"asked spike {key}: the engine starts it")


def _minutes(parsed: dict) -> int:
    given = parsed.get("box")
    if given is None:
        return timebox.DEFAULT
    try:
        return timebox.check(int(given))
    except ValueError:
        raise Refusal(f"--box takes {timebox.LIMITS[0]} to {timebox.LIMITS[1]} minutes") from None


def _free_slot(read: fleet.Fleet) -> None:
    cap, used = config.local().slot_cap, fleet.slots_used(read.sessions)
    if used >= cap:
        raise Refusal(f"no slot is free: {used} of {cap} in use")


def _print(facts: dict) -> None:
    for note in facts["notes"]:
        print(note)
    for session in facts["live"]:
        print(f"live: {session['name']} {session['state']}")
    if facts["feature"] is None:
        print("no feature is open")
