from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from deckhand import answers, asks, chores, crew, drafts, features, ops, queue, review, signoff, stalls
from deckhand.answers import Answer
from deckhand.questions import Question, as_tool_input, build
from deckhand.records import Record, content_hash
from deckhand.step import Refusal
from deckhand.store import Store, shared

ITEM = "decision-item"

KINDS = (
    ITEM,
    "lean",
    "feature-approval",
    "finding",
    review.CAP_DECISION,
    signoff.KIND,
    signoff.SECOND,
    signoff.IN_TUICR,
    chores.AFTER,
    asks.ANSWER,
    asks.EDIT,
    stalls.STALLED,
    queue.PROMPT,
    crew.JOIN,
)

_PIN_OPTIONS = (asks.ANSWER, signoff.KIND)

_OPTIONS = {
    "feature-approval": ["Approve", "Change"],
    ITEM: ["Yes", "Change"],
    "lean": ["Prove it in Lean", "Not needed"],
    "finding": [review.DECLINE, review.ACCEPT],
    review.CAP_DECISION: [review.PROCEED, review.REWORK],
    signoff.KIND: [signoff.SIGN, signoff.NOT_YET],
    signoff.SECOND: [signoff.SIGN, signoff.NOT_YET],
    signoff.IN_TUICR: [signoff.DONE, signoff.LATER],
    chores.AFTER: [signoff.DONE, chores.DROP, chores.MAKE_STORY],
    asks.EDIT: asks.EDIT_OPTIONS,
    stalls.STALLED: [stalls.RESTART, stalls.LEAVE],
    queue.PROMPT: [signoff.DONE, signoff.LATER],
    crew.JOIN: crew.OPTIONS,
}

_SIGN_OFF = {
    signoff.SIGN: "the hand merges it, pinned to this head",
    signoff.NOT_YET: "type what the hand should change; Not yet alone holds the story until you do",
    signoff.BACK: "nothing is recorded",
}

_DESCRIPTIONS = {
    ITEM: ["the draft is the answer", "type the answer in your own words"],
    "feature-approval": ["the feature moves to the build", "type what to change in your own words"],
    "finding": ["the finding stays unfixed", "the hand fixes the finding"],
    review.CAP_DECISION: [
        "carry on with those P1s open; every later change is still reviewed",
        "the hand reworks it and the rounds count again",
    ],
    signoff.SECOND: [
        "the hand merges it, pinned to the signed head",
        "type what to change; the story waits for a new sign-off",
    ],
    signoff.IN_TUICR: ["your tuicr comments are read now", "nothing is recorded; you are asked again"],
    chores.AFTER: [
        "the item is done",
        "type why instead of picking this; the item is dropped with your words",
        "the item becomes its own parked feature, planned later",
    ],
    asks.EDIT: ["you made the change", "the hand carries on without it"],
    stalls.STALLED: ["the hand is woken, or started again if it stopped", "the hand is stopped"],
    queue.PROMPT: ["you answered its prompt; the hand is woken once it clears", "you are asked again later"],
    crew.JOIN: crew.DESCRIPTIONS,
}
_FEATURE_DESCRIPTIONS = {
    "finding": ["the finding stays unfixed", "the captain fixes the finding"],
    review.CAP_DECISION: [
        "carry on with those P1s open; every later change is still reviewed",
        "the captain reworks the feature and the rounds count again",
    ],
}

_ASKS = {
    "feature-approval": "Approve the feature",
    "lean": "Is a Lean proof needed for",
    "finding": "Decline or accept the review finding on",
    review.CAP_DECISION: "Three review rounds left a P1 open. Proceed to the build or rework the plan for",
    signoff.KIND: "Sign off",
    signoff.SECOND: "Second sign-off on",
    signoff.IN_TUICR: "Done in tuicr with",
    chores.AFTER: "What happens to this after-merge item of",
    asks.ANSWER: "A hand asks on",
    asks.EDIT: "Make this change to Claude Code's own config for",
    stalls.STALLED: "",
    queue.PROMPT: "Done at the prompt of",
    crew.JOIN: "Join",
}
_STAGE_CAP = {
    "branch": "Three review rounds left a P1 open. Proceed to sign-off or rework the branch for",
    "feature": "Three review rounds left a P1 open. Proceed to approval or rework the feature",
}
_RECORDED = (
    "finding",
    review.CAP_DECISION,
    signoff.KIND,
    signoff.SECOND,
    chores.AFTER,
    asks.ANSWER,
    asks.EDIT,
    stalls.STALLED,
    crew.JOIN,
)
_CHOSEN = (
    "finding",
    review.CAP_DECISION,
    signoff.KIND,
    signoff.SECOND,
    chores.AFTER,
    asks.EDIT,
    stalls.STALLED,
    queue.PROMPT,
    crew.JOIN,
)

_OWN_WORDS = {signoff.KIND: signoff.NOT_YET, signoff.SECOND: signoff.NOT_YET, chores.AFTER: chores.DROP}
_MIRRORED = ("feature-approval", signoff.KIND)
_SIGN_OFF_LABELS = [signoff.SIGN, signoff.NOT_YET, signoff.BACK]

_POSITIVE = {
    "feature-approval": "Approve",
    "lean": "Prove it in Lean",
    signoff.IN_TUICR: signoff.DONE,
}

PENDING = "pending"


@dataclass(frozen=True)
class Pending:
    nonce: str
    kind: str
    subject: str
    version: str
    stories: list[str]
    question: str
    options: list[str]
    descriptions: list[str]
    detail: str = ""
    label: str = ""
    story_labels: list[str] = field(default_factory=list)
    draft: str = ""
    stage: str = ""
    repo: str = ""
    screens: str = ""


@dataclass(frozen=True)
class Pin:
    subject: str
    version: str
    stories: list[str]
    detail: str = ""
    label: str = ""
    story_labels: list[str] = field(default_factory=list)
    options: list[str] = field(default_factory=list)
    draft: str = ""
    stage: str = ""
    screens: str = ""


def make_question(kind: str, pin: Pin) -> Question:
    if kind not in KINDS:
        raise Refusal(f"unknown decision kind {kind!r}, one of: {', '.join(KINDS)}")
    if not pin.subject.strip():
        raise Refusal("a decision needs a subject")
    options = (pin.options or _OPTIONS.get(kind, [])) if kind in _PIN_OPTIONS else _OPTIONS[kind]
    held = (_FEATURE_DESCRIPTIONS.get(kind) if pin.stage == "feature" else None) or _DESCRIPTIONS.get(kind)
    descriptions = [_SIGN_OFF.get(o, "") for o in options] if kind == signoff.KIND else held
    return build(kind, pin.label or pin.subject, question_text(kind, pin), options, descriptions)


def question_text(kind: str, pin: Pin) -> str:
    fields = {"kind": kind, **asdict(pin)}
    check = content_hash(json.dumps(fields, sort_keys=True))[:12]
    if kind == ITEM:
        return f"{pin.detail}: {pin.draft}? [{check}]"
    stage = review.cap_prefix(pin.subject).rpartition(":")[2] if kind == review.CAP_DECISION else ""
    ask = _STAGE_CAP.get(stage, _ASKS[kind])
    shown = " ".join(part for part in (ask, pin.label) if part)
    if pin.detail:
        shown += f": {pin.detail}"
    stories = pin.story_labels or pin.stories
    if stories != [pin.label]:
        shown += f" (stories {', '.join(stories)})"
    asked = f"{shown.rstrip('?')}? [{check}]"
    return f"{pin.screens}\n\n{asked}" if pin.screens else asked


def save_pending(question: Question, pin: Pin, state: Path, repo: str = "") -> None:
    descriptions = [o["description"] for o in as_tool_input(question)["questions"][0]["options"]]
    pending = Pending(
        question.nonce,
        question.kind,
        pin.subject,
        pin.version,
        pin.stories,
        question.text,
        question.options,
        descriptions,
        pin.detail,
        pin.label,
        pin.story_labels,
        pin.draft,
        pin.stage,
        repo,
        pin.screens,
    )
    folder = state / PENDING
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    fd = os.open(folder / f"{question.nonce}.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(asdict(pending)))


def pending_path(nonce: str, state: Path) -> Path:
    return state / PENDING / f"{nonce}.json"


def load_pending(nonce: str, state: Path) -> Pending:
    answers.check_nonce(nonce)
    try:
        return Pending(**json.loads(pending_path(nonce, state).read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise Refusal(f"no pending question for {nonce}") from None
    except (ValueError, TypeError):
        raise Refusal(f"the pending question for {nonce} is unreadable") from None


def _creates_record(pending: Pending, answer: str, note: str | None) -> bool:
    if pending.kind == chores.AFTER and answer == chores.DROP:
        return note is not None
    if pending.kind == ITEM:
        return bool(answer.strip()) and answer != "Change"
    if pending.kind == signoff.KIND and answer == signoff.BACK:
        return False
    if pending.kind in _RECORDED:
        return True
    return answer == _POSITIVE[pending.kind]


def _saw_the_options(pending: Pending, found: Answer) -> bool:
    shown = found.options
    if not isinstance(shown, list) or not all(isinstance(o, dict) for o in shown):
        return False
    labels, texts = [o.get("label") for o in shown], [o.get("description") for o in shown]
    return (labels, texts, found.multi) == (pending.options, pending.descriptions, False)


def in_own_words(pending: Pending, answer: str) -> bool:
    if pending.kind not in _OWN_WORDS or not answer.strip() or answer in pending.options:
        return False
    return not answers.only_labels(answer, [*_SIGN_OFF_LABELS, *pending.options])


def check(pending: Pending, state: Path) -> Answer:
    found = answers.find(pending.nonce, pending.question, state)
    if found is None:
        raise Refusal(f"no recorded answer for {pending.nonce} in {state / answers.FILE}")
    options = pending.options if pending.kind in _PIN_OPTIONS and pending.options != _OPTIONS.get(pending.kind) else []
    pin = Pin(
        pending.subject,
        pending.version,
        pending.stories,
        pending.detail,
        pending.label,
        pending.story_labels,
        options,
        pending.draft,
        pending.stage,
        pending.screens,
    )
    asked = question_text(pending.kind, pin)
    if pending.question != asked:
        raise Refusal(f"the pending question for {pending.nonce} differs from the question the person saw")
    if not _saw_the_options(pending, found):
        raise Refusal(f"the options the person saw for {pending.nonce} differ from the pending question")
    if found.role == "hand":
        raise Refusal(f"the answer to {pending.nonce} was recorded in a hand session; ask the person again")
    if found.copied:
        raise Refusal(f"the answer for {pending.nonce} is copied from recent agent output")
    said = found.answer.strip().casefold()
    found = replace(found, answer=next((o for o in pending.options if o.casefold() == said), found.answer))
    if pending.kind in _CHOSEN and found.answer not in pending.options and not in_own_words(pending, found.answer):
        raise Refusal(f"the answer for {pending.nonce} is not one of {', '.join(pending.options)}")
    if found.answer in pending.descriptions:
        raise Refusal(f"the answer for {pending.nonce} is an option description, not a choice")
    return found


def _owner_signs(store: Store, pending: Pending, by: str) -> None:
    story = store.issue(pending.stories[0])
    ref = story["identifier"]
    if story["assignee"] is None:
        raise Refusal(f"{ref} has no owner in Linear, and only its owner signs it off")
    if story["assignee"] != by:
        raise Refusal(f"only {story['assignee_name']}, who owns {ref}, signs it off")


def _another_signs(store: Store, pending: Pending, by: str) -> None:
    story = store.issue(pending.stories[0])
    if story["assignee"] == by:
        raise Refusal(
            f"{story['identifier']} belongs to {story['assignee_name']}; a second sign-off comes from someone else"
        )


def _joiner_joins(pending: Pending, by: str) -> None:
    joiner = pending.subject.rpartition(":")[2]
    if joiner != by:
        raise Refusal(f"this answer joins {pending.label} for {joiner}; only {joiner} records it")


def crew_approves(feature: features.Feature, by: str) -> None:
    if not crew.crews(feature, by):
        raise Refusal(f"only the crew of {feature.project['name']} approves it")


# A feature with no lead keeps the owner it had, so a crew member's approval leaves its planning where it was.
def _owner_kept(feature: features.Feature, by: str, name: str) -> dict:
    if feature.project.get("lead"):
        return {}
    lead, named = features.owner(feature)
    return {"owner": lead or by, "owner_name": (named if lead else name) or ""}


# made runs once the answer is valid and before the record, and returns data the record carries.
def decide(
    store: Store, pending: Pending, state: Path, by: str, name: str = "", made: Callable[[str], dict] | None = None
) -> bool:
    found = check(pending, state)
    note = found.answer if in_own_words(pending, found.answer) else None
    answer = _OWN_WORDS[pending.kind] if note is not None else found.answer
    if not _creates_record(pending, answer, note):
        return False
    if pending.kind == ITEM and answer == "Yes":
        answer = pending.draft
    if pending.kind == signoff.KIND:
        _owner_signs(store, pending, by)
    if pending.kind == signoff.SECOND:
        _another_signs(store, pending, by)
    if pending.kind == crew.JOIN:
        _joiner_joins(pending, by)
    kept: dict = {}
    if pending.kind == features.APPROVAL:
        project = store.project(pending.subject)
        if project is None:
            raise Refusal(f"no feature {pending.subject} is left to approve")
        feature = features.load(store, project)
        crew_approves(feature, by)
        kept = _owner_kept(feature, by, name)
    record = Record(
        pending.kind,
        pending.subject,
        pending.version,
        f"person:{found.session_id}",
        {"answer": answer, "question": pending.question, "nonce": pending.nonce, "by": by, "via": answers.role()}
        | ({"note": note} if note is not None else {})
        | ({"item": pending.detail} if pending.kind == ITEM else {})
        | ({"name": name} if name and pending.kind in _MIRRORED else {})
        | ({"repo": pending.repo} if pending.repo and pending.kind == signoff.KIND else {})
        | (made(answer) if made is not None else {})
        | kept,
    )
    homes = pending.stories[:1] if pending.kind in shared.FEATURE_KINDS else pending.stories
    for story in homes:
        ops.ensure_record(store, story, record)
    if pending.kind == stalls.STALLED and answer == stalls.LEAVE:
        drafts.left(store, pending.stories[0], pending.version)
    if pending.stage == "feature" and pending.kind in (review.DECISION, review.CAP_DECISION):
        _share_review(store, pending)
    return True


def _share_review(store: Store, pending: Pending) -> None:
    issue = store.issue(pending.stories[0])
    project = store.project(issue["project"]) if issue is not None and issue["project"] else None
    if project is not None:
        feature = features.load(store, project)
        features.share_review(store, feature, [r for s in feature.live for r in feature.records.get(s["id"], [])])
