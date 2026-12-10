from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from deckhand import ops
from deckhand.records import content_hash
from deckhand.step import Refusal
from deckhand.store import Store

if TYPE_CHECKING:
    from deckhand.features import Feature

TITLE = "Spike: "
FOLDER = "spikes"
MAX_QUESTION, MAX_NAME = 200, 24
UNNAMED = "unnamed"


def _line(text: str, what: str, limit: int) -> str:
    line = text.strip()
    if not line:
        raise Refusal(f"the spike {what} is empty")
    if "\n" in line:
        raise Refusal(f"the spike {what} is more than one line")
    if any(not char.isprintable() for char in line):
        raise Refusal(f"the spike {what} holds a tab or other unprintable character")
    if len(line) > limit:
        raise Refusal(f"the spike {what} is {len(line)} characters; at most {limit}")
    return line


def question_of(text: str) -> str:
    return _line(text, "question", MAX_QUESTION)


def name_of(text: str) -> str:
    return _line(text, "name", MAX_NAME)


def key(project_id: str, question: str) -> str:
    return content_hash(f"{project_id}\0{question}")[:12]


def answer_id(project_id: str, key: str) -> str:
    return ops.create_id(project_id, "spike:" + key)


def key_of(project_id: str, document: dict) -> str | None:
    title = document["title"]
    if not title.startswith(TITLE):
        return None
    found = key(project_id, title.removeprefix(TITLE))
    return found if answer_id(project_id, found) == document["id"] else None


def answered(store: Store, feature: Feature) -> list[dict]:
    project = feature.project["id"]
    return [d for d in store.project_documents(project) if key_of(project, d) is not None]


def question_path(state: Path, key: str) -> Path:
    return state / FOLDER / f"{key}.md"


def name_path(state: Path, key: str) -> Path:
    return state / FOLDER / f"{key}.name"


def save_name(state: Path, key: str, name: str) -> None:
    path = name_path(state, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(name, encoding="utf-8")


# A spike asked before spikes took a name reads as unnamed.
def name(state: Path, key: str) -> str:
    try:
        return name_path(state, key).read_text(encoding="utf-8").strip() or UNNAMED
    except (OSError, UnicodeDecodeError):
        return UNNAMED


# A spike asked before spikes took a name is named by its key wherever a line must say which one.
def called(state: Path, key: str) -> str:
    named = name(state, key)
    return f"spike {key}" if named == UNNAMED else f"the {named} spike"


def asked(state: Path, key: str) -> str:
    try:
        return question_path(state, key).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def keys(state: Path, project_id: str) -> set[str]:
    found = set()
    for path in sorted((state / FOLDER).glob("*.md")):
        try:
            question = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if key(project_id, question) == path.stem:
            found.add(path.stem)
    return found


# A key is a one-way hash, so its feature is the one holding its answer, or the question asked on this machine.
def feature_of(store: Store, team: str, me: str, key: str) -> Feature:
    from deckhand import answers, crew

    state = answers.state_dir()

    def holds(feature: Feature) -> bool:
        project = feature.project["id"]
        return store.document(answer_id(project, key)) is not None or key in keys(state, project)

    outside = f"no spike {key} was asked in an open feature you plan"
    return crew.planned(store, team, me, holds=holds, outside=outside)
