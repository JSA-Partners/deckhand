from __future__ import annotations

import json
from typing import TYPE_CHECKING

from deckhand import answers, planning, spikes
from deckhand.records import content_hash
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.features import Feature

STRUCTURED = ("Shape", "Pre-mortem", "Facts")
SHAPES: dict[str, dict[str, str]] = {
    "Shape": {
        "flow": "the rough flow, in a few sentences",
        "unknowns": "the risky unknowns, a list of strings",
        "ruled_out": "what is ruled out, a list of at least one string",
        "rejected": 'one rejected alternative, an object {"alternative": text, "why": text}',
        "notes": "optional, anything else, markdown",
    },
    "Pre-mortem": {
        "failures": 'ways the feature fails, a list of at least one object {"failure": text,'
        ' "closed_by": text or null while it is open}',
    },
    "Facts": {
        "facts": 'every fact the plan rests on, a list of at least one object {"fact": text,'
        ' "verified_by": how it was verified, or null, "spike": the KEY of the spike that answers it, or null}',
    },
}
OPTIONAL = {"notes"}
READ = "read"
FENCE = "```"
TAIL = FENCE + "deckhand"
UNCHECKED = "the {} section was saved before deckhand checked its parts; save it again"


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _nullable(value: object) -> bool:
    return value is None or _text(value)


def _strings(name: str, field: str, value: object, least: int) -> None:
    if not isinstance(value, list) or not all(_text(v) for v in value):
        raise Refusal(f"{name} field {field} must be a list of non-empty strings")
    if len(value) < least:
        raise Refusal(f"{name} field {field} is empty")


def _objects(name: str, field: str, value: object, item: str, keys: tuple[str, ...]) -> list[dict]:
    if not isinstance(value, list):
        raise Refusal(f"{name} field {field} must be a list")
    if not value:
        raise Refusal(f"{name} field {field} is empty")
    for n, entry in enumerate(value, 1):
        if not isinstance(entry, dict) or set(entry) != set(keys):
            raise Refusal(f"{name} {item} {n} needs {', '.join(keys[:-1])} and {keys[-1]}, and nothing else")
        if not _text(entry[keys[0]]):
            raise Refusal(f"{name} {item} {n} field {keys[0]} is empty")
        for key in keys[1:]:
            if not _nullable(entry[key]):
                raise Refusal(f"{name} {item} {n} field {key} must be non-empty text or null")
    return value


def _check(name: str, data: object, asked: set[str] | None, running: set[str] | None = None) -> dict:
    if not isinstance(data, dict):
        raise Refusal(f"{name} takes the JSON shape plan context {name} prints; give one JSON object")
    if name == "Facts":
        data = {field: value for field, value in data.items() if field != READ}
    shape = SHAPES[name]
    for field in data:
        if field not in shape:
            raise Refusal(f"{name} has an unknown field {field}; the fields are {', '.join(shape)}")
    for field in shape:
        if field not in data and field not in OPTIONAL:
            raise Refusal(f"{name} field {field} is missing")
    if name == "Shape":
        if not _text(data["flow"]):
            raise Refusal("Shape field flow is empty")
        _strings(name, "unknowns", data["unknowns"], 0)
        _strings(name, "ruled_out", data["ruled_out"], 1)
        rejected = data["rejected"]
        if not isinstance(rejected, dict) or set(rejected) != {"alternative", "why"}:
            raise Refusal("Shape field rejected needs alternative and why, and nothing else")
        if not all(_text(v) for v in rejected.values()):
            raise Refusal("Shape field rejected needs a non-empty alternative and why")
        if not isinstance(data.get("notes", ""), str):
            raise Refusal("Shape field notes must be text")
    elif name == "Pre-mortem":
        _objects(name, "failures", data["failures"], "failure", ("failure", "closed_by"))
    else:
        found = _objects(name, "facts", data["facts"], "fact", ("fact", "verified_by", "spike"))
        for n, fact in enumerate(found, 1):
            if fact["verified_by"] is None and fact["spike"] is None:
                raise Refusal(f"Facts fact {n} needs verified_by or a spike")
            if asked is not None and fact["spike"] is not None and fact["spike"] not in asked:
                raise Refusal(f"Facts fact {n} names spike {fact['spike']}, which was not asked")
            if running and fact["verified_by"] is not None and fact["spike"] in running:
                raise Refusal(
                    f"Facts fact {n} rests on spike {fact['spike']}, which has not answered;"
                    " leave verified_by null until its answer is read"
                )
    return data


def parse(name: str, text: str, asked: set[str], running: set[str] | None = None) -> dict:
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError as error:
        raise Refusal(
            f"{name} takes the JSON shape plan context {name} prints; line {error.lineno}: {error.msg}"
        ) from None
    return _check(name, loaded, asked, running)


def _hung(lead: str, text: str, indent: str) -> str:
    return lead + text.replace("\n", "\n" + indent)


def _list(items: list[str]) -> str:
    return "\n".join(_hung("- ", item, "  ") for item in items) or "none"


def _numbered(n: int, head: str, details: list[str]) -> str:
    return "\n".join([_hung(f"{n}. ", head, "   "), *(_hung("   ", line, "   ") for line in details)])


def _markdown(name: str, data: dict) -> str:
    if name == "Shape":
        rejected = data["rejected"]
        parts = [
            f"## Flow\n\n{data['flow']}",
            f"## Risky unknowns\n\n{_list(data['unknowns'])}",
            f"## Ruled out\n\n{_list(data['ruled_out'])}",
            f"## Rejected alternative\n\n{rejected['alternative']}\n\nWhy not: {rejected['why']}",
        ]
        if data.get("notes", "").strip():
            parts.append(f"## Notes\n\n{data['notes']}")
        return "\n\n".join(parts)
    if name == "Pre-mortem":
        return "\n".join(
            _numbered(n, f["failure"], [f"Closed by: {f['closed_by']}" if f["closed_by"] is not None else "Open"])
            for n, f in enumerate(data["failures"], 1)
        )
    return "\n".join(
        _numbered(
            n,
            fact["fact"],
            [
                f"{label}: {fact[key]}"
                for label, key in (("Verified by", "verified_by"), ("Spike", "spike"))
                if fact[key] is not None
            ],
        )
        for n, fact in enumerate(data["facts"], 1)
    )


def render(name: str, data: dict) -> str:
    return f"{_markdown(name, data)}\n\n{TAIL}\n{json.dumps(data, sort_keys=True, indent=2)}\n{FENCE}\n"


def _tail(body: str) -> tuple[int, int] | None:
    lines = body.split("\n")
    opened = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].rstrip() == TAIL), None)
    if opened is None:
        return None
    closed = next((i for i in range(opened + 1, len(lines)) if lines[i].rstrip() == FENCE), None)
    return None if closed is None else (opened, closed)


def data(body: str) -> dict | None:
    found = _tail(body)
    if found is None:
        return None
    try:
        loaded = json.loads("\n".join(body.split("\n")[found[0] + 1 : found[1]]))
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def markdown(body: str) -> str:
    found = _tail(body)
    return body if found is None else "\n".join(body.split("\n")[: found[0]]).rstrip()


def _checked(name: str, body: str) -> dict | None:
    try:
        return _check(name, data(body), None)
    except Refusal:
        return None


def gaps(store: Store, feature: Feature, stopped: set[str]) -> list[str]:
    return [line for _, line in keyed_gaps(store, feature, stopped)]


# A gap names the spike whose answer would close it, or "" when only the captain's work closes it.
def keyed_gaps(store: Store, feature: Feature, stopped: set[str]) -> list[tuple[str, str]]:
    project = feature.project["id"]
    found: list[tuple[str, str]] = []
    answered: set[str] | None = None
    for name in STRUCTURED:
        body = planning.section(store, feature, name)
        if body is None:
            continue
        held = _checked(name, body)
        if held is None:
            found.append(("", UNCHECKED.format(name)))
        elif name == "Pre-mortem":
            found += [
                ("", f"Pre-mortem item {n} is open: {f['failure']}")
                for n, f in enumerate(held["failures"], 1)
                if f["closed_by"] is None
            ]
        elif name == "Facts":
            if answered is None:
                answered = {k for d in spikes.answered(store, feature) if (k := spikes.key_of(project, d))}
            for n, fact in enumerate(held["facts"], 1):
                key = fact["spike"]
                if fact["verified_by"] is not None or key in answered:
                    continue
                spike = spikes.called(answers.state_dir(), key)
                if key in stopped:
                    line = f"fact {n} rested on {spike}, which stopped unanswered; verify it another way"
                    found.append(("", line))
                else:
                    found.append((key, f"fact {n} is unverified: {spike} has no answer yet"))
    return found


# A spike is read once a Facts save took its answer's body; Linear does not move updatedAt on every edit.
def stamped(store: Store, feature: Feature, held: dict) -> dict:
    project = feature.project["id"]
    named = {f["spike"] for f in held["facts"] if f["verified_by"] is not None}
    read = {k: _digest(d) for d in spikes.answered(store, feature) if (k := spikes.key_of(project, d)) in named}
    return held | ({READ: read} if read else {})


def _digest(answer: dict) -> str:
    return content_hash(answer["body"])[:12]


def unread(store: Store, feature: Feature) -> set[str]:
    project, body = feature.project["id"], planning.section(store, feature, "Facts")
    held = data(body or "") or {}
    facts = held.get("facts") if isinstance(held.get("facts"), list) else []
    named = {f.get("spike") for f in facts if isinstance(f, dict) and f.get("verified_by") is not None}
    read = held.get(READ) if isinstance(held.get(READ), dict) else {}
    found = {(spikes.key_of(project, d), _digest(d)) for d in spikes.answered(store, feature)}
    return {key for key, digest in found if key and (key not in named or read.get(key) != digest)}
