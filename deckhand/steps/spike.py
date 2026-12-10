from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime

from deckhand import answers, claims, git, inputs, ops, spikes, timebox
from deckhand.step import Refusal, register, team_key
from deckhand.store import Store
from deckhand.store.local import default_path
from deckhand.store.open import Stores
from deckhand.store.state import LocalState

USAGE = "spike takes KEY and [--team-key KEY] on both verbs, context also [--json], and on apply --file ANSWER.md"
SHAPE = (
    "what was found",
    "how it was verified",
    "what could not be settled",
)


def _with_gaps(text: str, key: str) -> str:
    with LocalState(default_path()) as rows:
        held = rows.get(f"spike-gap:{key}") or []
    if not held:
        return text
    lines = [f"- {g['tool']}: {g['command']} ({g['reason']})" for g in held]
    return text.rstrip("\n") + "\n\n## Permission gaps\n" + "\n".join(lines)


def _parse(args: list[str]) -> dict:
    found: dict = {"words": [], "json": False}
    rest = iter(args)
    for arg in rest:
        if arg == "--json":
            found["json"] = True
        elif arg in ("--team-key", "--file"):
            found[arg[2:].replace("-", "_")] = next(rest, "")
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    if len(found["words"]) != 1:
        raise Refusal(f"spike takes one KEY; {USAGE}")
    return found


@register("spike")
class Spike:
    def __init__(
        self,
        store: Store | None = None,
        runner: git.Runner = git.run,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._stores = Stores(app=store, person=store)
        self._runner = runner
        self._now = now

    def _store_for_run(self) -> Store:
        return self._stores("app")

    def context(self, args: list[str]) -> None:
        parsed = _parse(args)
        key = parsed["words"][0]
        if not parsed["json"]:
            inputs.name_folder()
        path = spikes.question_path(answers.state_dir(), key)
        try:
            question = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            question = "no question is saved for this key"
        body = timebox.held().get(key)
        ends = timebox.end(body) if body is not None else None
        minutes = body["minutes"] * body["boxes"] if body is not None and ends is not None else 0
        if parsed["json"]:
            box = {"box": {"minutes": minutes, "ends": ends.isoformat()}} if ends is not None else {}
            print(json.dumps({"spike": key, "question": question, "answer_holds": list(SHAPE)} | box, indent=2))
            return
        print(f"spike: {key}")
        print(f"question: {question}")
        if ends is not None:
            at, now = ends.astimezone(UTC), self._now().astimezone(UTC)
            print(f"box: {minutes} minutes, ends {at:%H:%M} UTC (now {now:%H:%M})")
        print("the answer holds, in this order:")
        for part in SHAPE:
            print(f"- {part}")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        key = parsed["words"][0]
        text = inputs.read(parsed.get("file", ""), "--file", USAGE)
        if not text.strip():
            raise Refusal("the answer is empty")
        store = self._store_for_run()
        feature = spikes.feature_of(store, team_key(parsed), claims.here(self._stores.person), key)
        project = feature.project["id"]
        if key not in spikes.keys(answers.state_dir(), project):
            raise Refusal(f"no spike {key} was asked in {feature.project['name']}")
        question = spikes.question_path(answers.state_dir(), key).read_text(encoding="utf-8")
        body = _with_gaps(text, key)
        ops.ensure_document(store, project, "spike:" + key, project, spikes.TITLE + question, body, project=True)
        print(f"done: saved the answer to spike {key}")
