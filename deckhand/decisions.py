from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path

from deckhand import (
    answers,
    approval,
    chores,
    claims,
    crew,
    deadline,
    dialogs,
    drafts,
    features,
    ops,
    review,
    signoff,
    stalls,
    versions,
    wording,
)
from deckhand.answers import Answer
from deckhand.questions import MARK, Question, as_tool_input, build, valid_nonce
from deckhand.records import Record
from deckhand.step import Refusal
from deckhand.store import Store, shared

PENDING = answers.PENDING
# These kinds take free text as the answer itself rather than as a note beside an option.
WORDS_ANSWER = (dialogs.ITEM, "feature-approval")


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
    shown_at: str = ""
    key: str = ""
    name: str = ""
    chat: list[str] = field(default_factory=list)
    recommended: str = ""
    reason: str = ""
    words: str = ""
    item: str = ""
    replied: list[str] = field(default_factory=list)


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
    key: str = ""
    name: str = ""
    chat: list[str] = field(default_factory=list)
    recommended: str = ""
    reason: str = ""
    words: str = ""
    item: str = ""
    replied: list[str] = field(default_factory=list)


# Once the hand's answers are shown, the last chat words say to go on, not what to change.
def conversed(kind: str, pin: Pin | Pending) -> bool:
    return kind == signoff.KIND and bool(pin.replied)


def make_question(kind: str, pin: Pin) -> Question:
    if kind not in dialogs.KINDS:
        raise Refusal(f"unknown decision kind {kind!r}, one of: {', '.join(dialogs.KINDS)}")
    if not pin.subject.strip():
        raise Refusal("a decision needs a subject")
    options = (pin.options or dialogs.OPTIONS.get(kind, [])) if kind in dialogs.PIN_OPTIONS else dialogs.OPTIONS[kind]
    featured = dialogs.FEATURE_DESCRIPTIONS.get(kind) if pin.stage == "feature" else None
    held = featured or dialogs.DESCRIPTIONS.get(kind)
    if kind in dialogs.EACH:
        held = [dialogs.EACH[kind]] * len(options)
    if kind == dialogs.ITEM and options == dialogs.CUSTOMER_OPTIONS:
        held = dialogs.CUSTOMER_DESCRIPTIONS
    by_option = dialogs.BY_OPTION.get(kind)
    descriptions = [by_option.get(o, "") for o in options] if by_option is not None else held
    if pin.words and kind == signoff.IN_TUICR:
        options, descriptions = dialogs.TUICR_WORDS, dialogs.tuicr_words(pin.words)
    elif pin.words and kind in dialogs.WORDS:
        descriptions = _carrying(kind, options, list(descriptions or [""] * len(options)))
    text = wording.question(kind, pin)
    header = dialogs.HEADERS[kind]
    return build(kind, pin.label or pin.subject, text, options, descriptions, header, pin.recommended, pin.reason)


def _carrying(kind: str, options: list[str], descriptions: list[str]) -> list[str]:
    pairs = zip(options, descriptions, strict=False)
    return [dialogs.WORDS_SENT if o.removesuffix(MARK) == dialogs.WORDS[kind] else d for o, d in pairs]


_PIN_FIELDS = tuple(f.name for f in fields(Pin))
_NAMED = ("subject", "version", "stories", "options")


def save_pending(question: Question, pin: Pin, state: Path, repo: str = "", shown_at: str = "") -> None:
    descriptions = [o["description"] for o in as_tool_input(question)["questions"][0]["options"]]
    held = {name: getattr(pin, name) for name in _PIN_FIELDS if name not in _NAMED}
    pending = Pending(
        nonce=question.nonce,
        kind=question.kind,
        subject=pin.subject,
        version=pin.version,
        stories=pin.stories,
        question=question.text,
        options=question.options,
        descriptions=descriptions,
        repo=repo,
        shown_at=shown_at,
        **held,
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


# A dismissed dialog leaves its pending file, so the newest pending question with this line is the one asked.
def asked(question: str, state: Path) -> list[Pending]:
    found = []
    for path in (state / PENDING).glob("*.json"):
        if not valid_nonce(path.stem):
            continue
        try:
            pending = load_pending(path.stem, state)
            at = path.stat().st_mtime_ns
        except (Refusal, OSError):
            continue
        if pending.question == question:
            found.append((at, pending))
    return [pending for _, pending in sorted(found, key=lambda f: f[0], reverse=True)]


def changed(item: dict, pending: Pending) -> str | None:
    if item.get("question") != pending.question:
        return "the question line"
    options = item.get("options") or []
    for n in range(max(len(options), len(pending.options))):
        shown = options[n] if n < len(options) and isinstance(options[n], dict) else {}
        if n >= len(pending.options) or shown.get("label") != pending.options[n]:
            return f"option {n + 1} label"
        said = pending.descriptions[n] if n < len(pending.descriptions) else ""
        if (shown.get("description") or "") != said:
            return f"option {n + 1} description"
    if item.get("multiSelect") is not False:
        return "multiSelect"
    return None


def _creates_record(pending: Pending, answer: str, note: str | None) -> bool:
    if pending.kind == chores.AFTER and answer == chores.DROP:
        return note is not None
    if pending.kind == dialogs.ITEM:
        return bool(answer.strip()) and answer not in ("Change", *dialogs.CUSTOMER_OPTIONS)
    if pending.kind == signoff.KIND and answer == signoff.BACK:
        return False
    if pending.kind == deadline.KIND:
        return answer != deadline.KEEP
    if pending.kind in dialogs.RECORDED:
        return True
    return answer == dialogs.POSITIVE[pending.kind]


def _saw_the_options(pending: Pending, found: Answer) -> bool:
    shown = found.options
    if not isinstance(shown, list) or not all(isinstance(o, dict) for o in shown):
        return False
    labels, texts = [o.get("label") for o in shown], [o.get("description") for o in shown]
    return (labels, texts, found.multi) == (pending.options, pending.descriptions, False)


def in_own_words(pending: Pending, answer: str) -> bool:
    picked = [*pending.options, *(dialogs.recorded(pending.kind, o) for o in pending.options)]
    if pending.kind not in dialogs.OWN_WORDS or not answer.strip() or answer in picked:
        return False
    return not answers.only_labels(answer, [*dialogs.SIGN_OFF_LABELS, *picked])


# Typed text that names an option, as shown, without its mark or as its recorded value, is that option.
def _as_shown(pending: Pending, answer: str) -> str:
    said = answer.strip().casefold()
    for option in pending.options:
        named = (option, option.removesuffix(MARK), dialogs.recorded(pending.kind, option))
        if said in (n.casefold() for n in named):
            return option
    return answer


def check(pending: Pending, state: Path) -> Answer:
    found = answers.find(pending.nonce, pending.question, state)
    if found is None:
        raise Refusal(f"no recorded answer for {pending.nonce} in {state / answers.FILE}")
    own = pending.options != dialogs.OPTIONS.get(pending.kind)
    options = pending.options if pending.kind in dialogs.PIN_OPTIONS and own else []
    held = {name: getattr(pending, name) for name in _PIN_FIELDS if name != "options"}
    asked = wording.question(pending.kind, Pin(**held, options=options))
    if pending.question != asked:
        raise Refusal(f"the pending question for {pending.nonce} differs from the question the person saw")
    if not _saw_the_options(pending, found):
        raise Refusal(f"the options the person saw for {pending.nonce} differ from the pending question")
    if found.role == "hand":
        raise Refusal(f"the answer to {pending.nonce} was recorded in a hand session; ask the person again")
    if found.copied:
        raise Refusal(f"the answer for {pending.nonce} is copied from recent agent output")
    found = replace(found, answer=_as_shown(pending, found.answer))
    chosen = pending.kind in dialogs.CHOSEN and found.answer not in pending.options
    if chosen and not in_own_words(pending, found.answer):
        raise Refusal(f"the answer for {pending.nonce} is not one of {', '.join(pending.options)}")
    if found.answer in pending.descriptions:
        raise Refusal(f"the answer for {pending.nonce} is an option description, not a choice")
    if found.answer in pending.options:
        found = replace(found, answer=dialogs.recorded(pending.kind, found.answer))
    return found


def _owner_signs(store: Store, pending: Pending, by: str) -> None:
    story = store.issue(pending.stories[0])
    ref = story["identifier"]
    if story["assignee"] is None:
        raise Refusal(f"{ref} has no owner in Linear, and only its owner signs it off")
    if story["assignee"] != by:
        raise Refusal(f"only {story['assignee_name']}, who owns {ref}, signs it off")


# An answer that replaces a live sign-off voids it, or its attachment would stay live in Linear.
# A sign-off at the same head rewrites that attachment instead.
def _void_replaced(store: Store, story: str, record: Record) -> None:
    records = store.records(story)
    held = signoff.signed(records, story)
    if held is None or held.data.get("answer") != signoff.SIGN or signoff.voided(records, story, held) is not None:
        return
    head = signoff.signed_head(record)
    if signoff.signed_head(held) != head:
        reason, cause = f"head moved to {head}", signoff.HEAD_MOVED
    elif record.data.get("answer") != signoff.SIGN:
        reason, cause = f"answered {record.data.get('answer')} at the same head", signoff.REPLACED
    else:
        return
    ops.ensure_record(store, story, signoff.void_record(story, held, reason, cause, "agent:signoff"))


# A change asked in tuicr or in chat is a Not yet at the reviewed head, so sign-off waits for the hand's next one.
def change_request(store: Store, pending: Pending, by: str, session: str, note: str) -> Record:
    _owner_signs(store, pending, by)
    story = pending.stories[0]
    records = store.records(story)
    built = versions.held(records, signoff.TUICR, story)
    head = built.data.get("head") if built is not None and built.data.get("sha") == pending.version else None
    version = signoff.version_at(records, story, head) if isinstance(head, str) else None
    if version is None:
        raise Refusal(f"the tuicr review of {pending.key or story} is no longer current; run decide context again")
    data = {"answer": signoff.NOT_YET, "note": note, "question": pending.question, "nonce": pending.nonce, "by": by}
    stamp = {"via": answers.role()} | claims.stamp(records)
    return Record(signoff.KIND, story, version, f"person:{session}", data | stamp)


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
    answer = dialogs.OWN_WORDS[pending.kind] if note is not None else found.answer
    # A bare option that carries chat words takes them as typed words, so typed words win.
    if pending.words and found.answer == dialogs.WORDS.get(pending.kind):
        if pending.kind in WORDS_ANSWER:
            answer = pending.words
        else:
            note = pending.words
    # Words sent from tuicr still finish the tuicr review, so sign-off is offered once the change ends.
    if pending.kind == signoff.IN_TUICR and answer == signoff.SEND_WORDS:
        answer = signoff.DONE
    if not _creates_record(pending, answer, note):
        return False
    if pending.kind == dialogs.ITEM and answer == "Yes" and pending.draft:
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
        kept = _owner_kept(feature, by, name) | versions.approved(store, feature)
    record = Record(
        pending.kind,
        pending.subject,
        pending.version,
        f"person:{found.session_id}",
        {"answer": answer, "question": pending.question, "nonce": pending.nonce, "by": by, "via": answers.role()}
        | ({"note": note} if note is not None else {})
        | ({"item": pending.detail} if pending.kind == dialogs.ITEM else {})
        | ({"name": name} if name and pending.kind in dialogs.MIRRORED else {})
        | ({"repo": pending.repo} if pending.repo and pending.kind == signoff.KIND else {})
        | (made(answer) if made is not None else {})
        | kept,
    )
    if pending.kind == signoff.KIND:
        if note is not None:
            from deckhand import talk

            record = talk.carrying(record, store.records(pending.stories[0]), talk.typed([], note))
        _void_replaced(store, pending.stories[0], record)
    homes = pending.stories[:1] if pending.kind in shared.FEATURE_KINDS else pending.stories
    group = [pending.subject]
    if pending.kind == review.DECISION:
        group = review.group(store.records(pending.stories[0]), pending.subject)
    for story in homes:
        for subject in group:
            ops.ensure_record(store, story, replace(record, subject=subject))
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
        approval.share_review(store, feature, [r for s in feature.live for r in feature.records.get(s["id"], [])])
