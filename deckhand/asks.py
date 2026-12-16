from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Sequence
from dataclasses import replace
from pathlib import PurePosixPath

from deckhand import fleet, review, review_gaps, settle, signoff
from deckhand.questions import MAX_OPTIONS, MIN_OPTIONS
from deckhand.records import HAND, Record, content_hash
from deckhand.step import Refusal

QUESTION = "hand-question"
ANSWER = "question"
EDIT = "config-edit"
EDIT_REQUEST = "config-edit-request"
PROPOSAL = review.PROPOSAL
HAND_START = "hand-start"
WAKE = "wake"
SAID, REPLIED = "hand-said", "captain-said"
UNBLOCKED = "hand-unblocked"
SAY_LIMIT = 2000
CAPTAIN = "captain"
READ = "hand-reply-read"
TALK = frozenset({SAID, REPLIED, UNBLOCKED, READ})
QUIET = frozenset({"stalled", "queue-time", READ})
EDIT_OPTIONS = ["Done", "Not doing it"]
QUESTION_LIMIT = 64
QUESTION_RULE = f"one sentence ending in ?, at most {QUESTION_LIMIT} characters"
WAIVER = re.compile(r"\bwaiv\w*\b.*\bchecks?\b", re.IGNORECASE)
OPTIONS_RULE = (
    f"{MIN_OPTIONS} to {MAX_OPTIONS}, each one deckhand can carry out: checks take no waiver, and no option"
    " holds or waits on another story; ask only what the person must decide."
    " An answer in the person's own words, such as a command or a name, is no option:"
    " leave it to the typed reply and say so in why"
)
QUESTION_SHAPE = {"question": "TEXT", "options": ["TWO TO FOUR OPTIONS"], "why": "TEXT"}
EDIT_SHAPE = {"path": "PATH", "change": "TEXT", "why": "TEXT"}
WAITING = (ANSWER, review.DECISION, review.CAP_DECISION, signoff.KIND, signoff.SECOND, EDIT)
_OWN_FILES = ("deckhand.toml", "deckhand")


def hand_start(story: dict, records: list[Record], kind: str) -> Record:
    newest = max((r.at for r in records), default="")
    data = {"kind": kind, "session": fleet.hand_name(story["identifier"])}
    return Record(HAND_START, story["id"], newest, HAND, data)


def _object(text: str, shape: dict) -> dict:
    try:
        found = json.loads(text)
    except ValueError:
        raise Refusal("the file is not valid JSON") from None
    if not isinstance(found, dict) or set(found) != set(shape):
        raise Refusal(f"the file must be a JSON object with exactly {', '.join(shape)}")
    for name in shape:
        if name != "options" and (not isinstance(found[name], str) or not found[name].strip()):
            raise Refusal(f"{name} must be a non-empty string")
    return found


def question_id(question: str) -> str:
    return content_hash(question)[:12]


def _one_line(question: str) -> None:
    if len(question) > QUESTION_LIMIT:
        raise Refusal(f"the question is {len(question)} characters; at most {QUESTION_LIMIT}")
    if not question.endswith("?") or question.count("?") != 1 or not question.isprintable():
        raise Refusal("the question is not one sentence ending in ?")


def parse_question(text: str) -> dict:
    found = _object(text, QUESTION_SHAPE)
    _one_line(found["question"])
    options = found["options"]
    if not isinstance(options, list) or not all(isinstance(o, str) for o in options):
        raise Refusal("options must be a list of strings")
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise Refusal(f"a question takes {MIN_OPTIONS} to {MAX_OPTIONS} options, not {len(options)}")
    if any(not o.strip() for o in options):
        raise Refusal("a question takes no empty option")
    keys = [o.strip().casefold() for o in options]
    if len(set(keys)) != len(keys):
        raise Refusal("a question takes no duplicate option")
    if any(WAIVER.search(option) for option in options):
        raise Refusal("a question offers no waiver; deckhand has none a hand can ask for")
    return found


# An option to hold on a story nothing will finish leaves the hand waiting on nothing.
def on_the_board(found: dict, team: str, known: set[str]) -> None:
    named = re.compile(rf"\b{re.escape(team)}-[1-9][0-9]*\b", re.IGNORECASE)
    refs = sorted({ref.upper() for option in found["options"] for ref in named.findall(option)} - known)
    if refs:
        raise Refusal(
            f"an option names {', '.join(refs)}, which no story of this feature is;"
            " offer only what deckhand can carry out"
        )


def question_record(story: str, found: dict) -> Record:
    version = content_hash(json.dumps(found, sort_keys=True))
    return Record(QUESTION, f"{story}:{question_id(found['question'])}", version, HAND, found)


# The same words said again after the other side spoke, or after a new start, are a new message.
def said_record(story: str, text: str, records: Sequence[Record] = (), kind: str = SAID) -> Record:
    since = (REPLIED, HAND_START) if kind == SAID else (SAID,)
    turn = max((r.at for r in records if r.kind in since), default="")
    author = HAND if kind == SAID else CAPTAIN
    return Record(kind, f"{story}:{content_hash(turn + text)[:12]}", "1", author, {"text": text})


# A hand that told the captain something waits, whatever else it records, until a reply, a Done blocker or a new start.
def telling(records: Sequence[Record]) -> Record | None:
    newest = max((r for r in records if r.kind == SAID), key=lambda r: r.at, default=None)
    heard = max((r.at for r in records if r.kind in (REPLIED, UNBLOCKED, HAND_START)), default="")
    return newest if newest is not None and newest.at > heard else None


def said(records: list[Record]) -> list[str]:
    return [str(r.data.get("text", "")) for r in records if r.kind == SAID]


def parse_edit(text: str) -> dict:
    found = _object(text, EDIT_SHAPE)
    parts = PurePosixPath(posixpath.normpath(found["path"])).parts
    for at, part in enumerate(parts[:-1]):
        if part == ".claude" and parts[at + 1] in _OWN_FILES:
            raise Refusal(f"{found['path']} is deckhand's own; a hand edits those files itself")
    return found


def edit_id(found: dict) -> str:
    return content_hash(json.dumps(found, sort_keys=True))[:12]


def edit_record(story: str, found: dict) -> Record:
    return Record(EDIT_REQUEST, f"{story}:{edit_id(found)}", edit_id(found), HAND, found)


def proposal_record(finding: str, version: str, reason: str, answer: str = review.DECLINE, title: str = "") -> Record:
    data = {"reason": reason, "answer": answer} | ({"title": title} if title else {})
    return Record(PROPOSAL, finding, version, "agent:review", data)


def proposed_answer(proposal: Record) -> str:
    return proposal.data.get("answer", review.DECLINE)


# A proposal on a finding later grouped under another head moves to that head, which is asked.
def open_proposals(records: list[Record]) -> list[Record]:
    settled = set(review.decided(records)) | review.waived_anywhere(records)
    newest: dict[str, Record] = {}
    for record in (r for r in records if r.kind == PROPOSAL and r.subject not in settled):
        head = review.group(records, record.subject)[0]
        if head not in settled:
            newest[head] = replace(record, subject=head)
    return list(newest.values())


def proposed(records: list[Record], finding: str) -> Record | None:
    return next((r for r in open_proposals(records) if r.subject == finding), None)


def proposal_line(proposal: Record, feature: bool = False) -> str:
    verb = "fix" if proposed_answer(proposal) == review.ACCEPT else "leave"
    who = "the captain" if feature else "the hand"
    return f"{who} proposes to {verb} it: {proposal.data.get('reason', '')}"


def _holding(records: list[Record], prefix: str, finding: str) -> Record:
    held, _ = review.counted(records, prefix)
    return next(r for r in reversed(held) if any(f["id"] == finding for f in r.data["findings"]))


def resolutions(
    records: list[Record],
    prefix: str,
    accept: list[str],
    propose: list[tuple[str, str]],
    reason: str,
    where: str,
    ref: str = "",
    title: str = "",
) -> list[Record]:
    last = review.last(review.rounds_of(records, prefix))
    held = {item["id"]: item for item in last.data["findings"]} if last else {}
    owner, stage = prefix.rsplit(":", 1)
    earlier = {f["id"]: f for f in review_gaps.undecided_delivery(records, owner, stage)}
    earlier |= {f["id"]: f for f in review_gaps.left_open(records, owner, stage) if not settle.by_agent(f)}
    decided = review.decisions(records)
    ids = accept + [id for id, _ in propose]
    if propose and not title.strip():
        raise Refusal(f"a proposal needs --title TEXT, at most {settle.TITLE_LIMIT} characters")
    if len(propose) > 1:
        raise Refusal("one --title names one proposal; propose each finding in its own call")
    if propose and len(title) > settle.TITLE_LIMIT:
        raise Refusal(f"--title is {len(title)} characters; at most {settle.TITLE_LIMIT}")
    for id in ids:
        if id not in held and id not in earlier:
            raise Refusal(f"{id} is not a finding of the last round of {where}")
        item = held.get(id) or earlier[id]
        if item.get("group", id) != id:
            raise Refusal(f"{id} is grouped under {item['group']}; resolve {item['group']}, which decides the group")
        if settle.by_agent(item):
            raise Refusal(f"{id}: the agent settles P2 and P3 at round save; run settle apply {ref} --stage {stage}")
        if id in decided:
            raise Refusal(f"{id} is already decided: the person decided {decided[id].data.get('answer')}")
        if ids.count(id) > 1:
            raise Refusal(f"{id} takes one resolution in a call")
        if id in accept and item.get("changes_delivery") and stage != "feature" and not settle.fixable(item, stage):
            raise Refusal(
                f"{id} changes what the story delivers, so the person answers it; propose an answer with"
                f" --propose-accept {id} or --propose-decline {id} --reason TEXT --title TEXT"
            )
    version = {id: last.version if id in held else _holding(records, prefix, id).version for id in ids}
    found = [review.accept_record(id, version[id]) for id in accept]
    return found + [proposal_record(id, version[id], reason, answer, title) for id, answer in propose]


def _person(record: Record) -> bool:
    return record.author.startswith(review.PERSON)


def answer_of(records: list[Record], subject: str, kind: str) -> Record | None:
    found = [r for r in records if r.kind == kind and r.subject == subject]
    return found[-1] if found else None


def _finding_waited(records: list[Record], finding: str, story: str) -> bool:
    found = review.locate(records, finding)
    if found is None or not found[0].subject.startswith(f"{story}:"):
        return False
    return found[1].get("changes_delivery") is True or any(r.kind == PROPOSAL and r.subject == finding for r in records)


def _waited(records: list[Record], decision: Record, story: str) -> bool:
    asked = {ANSWER: QUESTION, EDIT: EDIT_REQUEST}.get(decision.kind)
    if asked is not None:
        return any(r.kind == asked and r.subject == f"{story}:{decision.subject}" for r in records)
    if decision.kind == review.DECISION:
        return _finding_waited(records, decision.subject, story)
    if decision.kind == review.CAP_DECISION:
        return review.cap_prefix(decision.subject) in (f"{story}:plan", f"{story}:branch")
    return decision.subject == story


# A working hand writes records of its own, so only a wake or a start after a Not yet says the hand has it.
def _not_yet(record: Record) -> bool:
    return record.kind in (signoff.KIND, signoff.SECOND) and record.data.get("answer") == signoff.NOT_YET


# A decision made before the merge was for the build the merge finished, so it is never due after.
def wakes_due(records: list[Record], story: str, merged_at: str = "") -> list[Record]:
    if not any(r.kind == HAND_START for r in records):
        return []
    floor = max([merged_at, *(r.at for r in records if not _person(r) and r.kind not in TALK)])
    woken = max([merged_at, *(r.at for r in records if r.kind in (WAKE, HAND_START))])
    newest = {r.kind: r.at for r in sorted(records, key=lambda r: r.at) if r.kind in (signoff.KIND, signoff.SECOND)}
    due = [r for r in records if _person(r) and r.kind in WAITING and _waited(records, r, story)]
    due = [r for r in due if r.at == newest.get(r.kind, r.at)]
    due = [r for r in due if r.at > (woken if _not_yet(r) else floor)]
    due = [r for r in due if not signoff.wants_words(r)]
    return sorted(due, key=lambda r: r.at)


def wake_due(records: list[Record], story: str, merged_at: str = "") -> Record | None:
    return next(iter(reversed(wakes_due(records, story, merged_at))), None)
