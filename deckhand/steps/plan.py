from __future__ import annotations

import json

from deckhand import (
    answers,
    approval,
    claims,
    conversation,
    crew,
    features,
    inputs,
    planning,
    sections,
    spec,
    spikes,
    timebox,
)
from deckhand.step import Refusal, register, team_key
from deckhand.store import Store
from deckhand.store.open import Stores

USAGE = (
    "plan takes [--team-key KEY] [--project ID] on both verbs, --json on context only; context [SECTION],"
    " spike KEY, approval, apply SECTION --file PATH [--drafted]"
)


def _parse(args: list[str]) -> dict:
    found: dict = {"json": False, "drafted": False, "words": []}
    rest = iter(args)
    for arg in rest:
        if arg in ("--json", "--drafted"):
            found[arg[2:]] = True
        elif arg in ("--team-key", "--project", "--file"):
            found[arg[2:].replace("-", "_")] = next(rest, "")
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {USAGE}")
        else:
            found["words"].append(arg)
    return found


@register("plan")
class Plan:
    def __init__(self, store: Store | None = None) -> None:
        self._stores = Stores(app=store, person=store)

    def _store_for_run(self) -> Store:
        return self._stores("app")

    def _feature(self, store: Store, parsed: dict) -> features.Feature:
        me = claims.here(self._stores.person)
        if parsed["words"][:1] == ["spike"] and len(parsed["words"]) == 2 and not parsed.get("project"):
            return spikes.feature_of(store, team_key(parsed), me, parsed["words"][1])
        return crew.planned(store, team_key(parsed), me, parsed.get("project", ""))

    def context(self, args: list[str]) -> None:
        parsed = _parse(args)
        store = self._store_for_run()
        feature = self._feature(store, parsed)
        words = parsed["words"]
        project = feature.project["id"]
        answered_spikes = {k: d for d in spikes.answered(store, feature) if (k := spikes.key_of(project, d))}
        if words[:1] == ["spike"]:
            if len(words) != 2:
                raise Refusal(f"context spike takes one KEY; {USAGE}")
            found = answered_spikes.get(words[1])
            print(spec.plain(found["body"]) if found else f"no answered spike {words[1]}")
            return
        if len(words) > 1:
            raise Refusal(f"context takes at most one SECTION; {USAGE}")
        if words == ["approval"]:
            print(spec.fitted("approval", approval.screen(store, feature), ""), end="")
            return
        if words:
            name = words[0]
            text = planning.section(store, feature, name)
            shape = sections.SHAPES.get(name)
            if parsed["json"]:
                print(json.dumps({"section": name, "text": text} | ({"shape": shape} if shape else {}), indent=2))
                return
            print(text if text is not None else f"the {name} section is empty")
            if shape:
                print(f"{name}: a JSON object with these fields")
                for field, meaning in shape.items():
                    print(f"  {field}: {meaning}")
            return
        saved = {name: planning.section(store, feature, name) is not None for name in planning.SECTIONS}
        following = planning.next_section(store, feature)
        unread = sections.unread(store, feature)
        titles = {key: d["title"] + (", unread" if key in unread else "") for key, d in answered_spikes.items()}
        if parsed["json"]:
            print(json.dumps({"sections": saved, "next": following, "spikes": titles}, indent=2))
            return
        for name, filled in saved.items():
            print(f"{name}: {'saved' if filled else 'empty'}")
        print(f"next: {following}" if following else "next: nothing")
        if titles:
            print("answered spikes:")
            for key, title in sorted(titles.items()):
                print(f"{key} {title}")

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args)
        if len(parsed["words"]) != 1 or not parsed.get("file"):
            raise Refusal(f"apply takes SECTION and --file; {USAGE}")
        name = parsed["words"][0]
        body = inputs.read(parsed["file"], "--file", USAGE)
        store = self._store_for_run()
        feature = self._feature(store, parsed)
        if name in sections.STRUCTURED:
            project = feature.project["id"]
            answered = {k for d in spikes.answered(store, feature) if (k := spikes.key_of(project, d))}
            waiting = spikes.keys(answers.state_dir(), project) - answered
            running = waiting - timebox.stopped(timebox.held())
            held = sections.parse(name, body, waiting | answered, running)
            body = sections.render(name, sections.stamped(store, feature, held) if name == "Facts" else held)
        planning.save_section(store, feature, name, body, parsed["drafted"])
        # A save that voids the approval starts the planning again.
        conversation.begin(features.load(store, feature.project))
        print(f"done: saved {name}")
