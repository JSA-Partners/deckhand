from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from deckhand import decisions, screens, signoff, tuicr, versions
from deckhand.answers import Answer
from deckhand.git import Runner
from deckhand.records import HAND, Record, content_hash, epoch
from deckhand.step import Refusal
from deckhand.store import Store

SENT = "tuicr-sent"
REPLY = "hand-reply"
REPLY_SHAPE = {"ID": "ANSWER"}
ANSWER_LIMIT = 2000
ITEMS = "Each item the person left is a question or a change request:"
ANSWER_RULE = (
    "Make each change asked for. Answer every item in plain words, never as a question with options: the"
    " answer to a question, or what you changed. Save the answers as one JSON object of item id to answer with"
    " deckhand ask apply {ref} --reply --file FILE, a file in your input folder, before you stop."
)
ANSWERED = "{key}'s hand answered you:"
UNANSWERED = "{key}'s hand has not answered you yet:"
TO_REPLY = "To answer the hand, type your reply as your answer to the dialog."


# An edited comment changes its content, so it counts as a new one and is sent again.
def comment_key(comment: dict) -> str:
    fields = [str(comment.get(name, "")) for name in ("id", "path", "location", "content")]
    return content_hash(json.dumps(fields))[:12]


def sent(records: Sequence[Record], story: str, sha: str) -> frozenset[str]:
    held = versions.held(list(records), SENT, story)
    return frozenset(held.data.get("keys", [])) if held is not None and held.version == sha else frozenset()


def unsent(comments: list[dict], records: Sequence[Record], story: str, sha: str) -> list[dict]:
    done = sent(records, story, sha)
    return [comment for comment in comments if comment_key(comment) not in done]


def sent_record(records: Sequence[Record], story: str, sha: str, comments: list[dict], author: str) -> Record:
    keys = sorted(sent(records, story, sha) | {comment_key(c) for c in comments})
    return Record(SENT, story, sha, author, {"keys": keys})


def typed(comments: list[dict], words: str = "") -> list[dict]:
    found = [{"id": content_hash(words)[:12], "location": "", "content": words}] if words else []
    for comment in comments:
        place, said = str(comment.get("location") or ""), str(comment.get("content", ""))
        found.append({"id": comment_key(comment), "location": place, "content": said})
    return found


# A Not yet typed in the sign-off dialog carries its words alone, so they are its one item.
def items(record: Record) -> list[dict]:
    held = record.data.get("comments")
    if isinstance(held, list) and held:
        return [item for item in held if isinstance(item, dict) and isinstance(item.get("id"), str)]
    return typed([], str(record.data.get("note") or ""))


def item_line(item: dict) -> str:
    return f"{item['location']}: {item['content']}" if item.get("location") else str(item.get("content", ""))


def wake_lines(record: Record, ref: str) -> list[str]:
    return [ITEMS, *(f"- {item['id']}: {item_line(item)}" for item in items(record)), ANSWER_RULE.format(ref=ref)]


def asked(records: Sequence[Record], story: str) -> Record | None:
    held = signoff.signed(list(records), story)
    if held is None or held.data.get("answer") != signoff.NOT_YET or not held.data.get("note"):
        return None
    return held


# A change request stays open through a new head, until the hand replies or the person decides again.
def waiting(records: Sequence[Record], story: str) -> Record | None:
    held = asked(records, story)
    return held if held is not None and not signoff.lifted(records, held) else None


def answer_of(records: Sequence[Record], story: str, held: Record) -> Record | None:
    reply = versions.held(list(records), REPLY, story)
    return reply if reply is not None and reply.version == _nonce(held) else None


def owed(records: Sequence[Record], story: str) -> bool:
    held = waiting(records, story)
    return held is not None and answer_of(records, story, held) is None


def _nonce(record: Record) -> str:
    return str(record.data.get("nonce") or record.version)


def parse_reply(text: str, record: Record) -> dict[str, str]:
    try:
        found = json.loads(text)
    except ValueError:
        raise Refusal("the reply is not valid JSON") from None
    if not isinstance(found, dict):
        raise Refusal(f"the reply must be a JSON object shaped {json.dumps(REPLY_SHAPE)}")
    ids = [item["id"] for item in items(record)]
    if set(found) != set(ids):
        raise Refusal(f"answer every item and only those: {', '.join(ids)}")
    if any(not isinstance(said, str) for said in found.values()):
        raise Refusal("every answer must be a non-empty string")
    answers = {id: one_line(found[id]) for id in ids}
    if not all(answers.values()):
        raise Refusal("every answer must be a non-empty string")
    return answers


# Each answer is shown as one line after "Hand:", so a newline or an escape code can never start a forged line.
def joined(said: str) -> str:
    return " ".join(" ".join(screens.clean([said])).split())


def one_line(said: str) -> str:
    line = joined(said)
    return line if len(line) <= ANSWER_LIMIT else line[: ANSWER_LIMIT - 3].rstrip() + "..."


def reply_record(story: str, record: Record, answers: dict[str, str]) -> Record:
    return Record(REPLY, story, _nonce(record), HAND, {"answers": answers})


# Shown until the person answers tuicr again, so an answer, or its absence, is read once.
def replied(records: Sequence[Record], story: str, key: str, head: str) -> list[str]:
    held = asked(records, story)
    if held is None:
        return []
    reply = answer_of(records, story, held)
    ended = signoff.lifted(records, held) or signoff.signed_head(held) != head
    if reply is None and not ended:
        return []
    done = versions.held(list(records), signoff.IN_TUICR, story)
    since = reply if reply is not None else held
    if done is not None and epoch(done.at) >= epoch(since.at):
        return []
    answers = reply.data.get("answers") or {} if reply is not None else {}
    lines = [(ANSWERED if reply is not None else UNANSWERED).format(key=key)]
    for item in items(held):
        lines += [f"You: {item_line(item)}", *([f"Hand: {answers.get(item['id'], '')}"] if reply else [])]
    return [*lines, TO_REPLY]


def words(pending: decisions.Pending, found: Answer) -> str | None:
    if found.answer == signoff.SEND_WORDS:
        return pending.words
    if decisions.in_own_words(pending, found.answer):
        return found.answer.strip()
    return "" if found.answer == signoff.DONE else None


# The mark follows the change request, so a write that fails between them sends a comment twice, never loses it.
def change(
    store: Store,
    pending: decisions.Pending,
    found: Answer,
    by: str,
    worktree: Path,
    built: dict,
    records: Sequence[Record],
    runner: Runner,
) -> tuple[Record, ...]:
    story, typed_words = pending.stories[0], words(pending, found) or ""
    said = unsent(tuicr.person_comments(worktree, built, runner), records, story, pending.version)
    note = "\n".join([*typed_words.splitlines(), *map(tuicr.comment_line, said)])
    if not note:
        return ()
    asked = decisions.change_request(store, pending, by, found.session_id, note)
    asked = replace(asked, data=asked.data | {"comments": typed(said, typed_words)})
    return (asked, *([sent_record(records, story, pending.version, said, asked.author)] if said else []))
