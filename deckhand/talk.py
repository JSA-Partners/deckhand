from __future__ import annotations

import contextlib
import json
import secrets
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from deckhand import answers, asks, claims, decisions, git, ops, queue, screen, signoff, tuicr, versions
from deckhand.answers import Answer
from deckhand.git import Runner
from deckhand.records import HAND, Record, content_hash, epoch
from deckhand.step import Refusal
from deckhand.store import Store
from deckhand.summary import around

SENT = "tuicr-sent"
REPLY = signoff.REPLY
READ = asks.READ
NEWS = "its hand answered you"
REPLY_SHAPE = {"ID": "ANSWER"}
ANSWER_LIMIT = 2000
CODE_LINES = 6
ITEMS = "Each item the person left is a question or a change request:"
ANSWER_RULE = (
    "Make each change asked for; a question needs no change. Answer every item in plain words, never as a"
    " question with options: the answer to a question, or what you changed. Save the answers as one JSON object"
    f" of item id to answer, each at most {ANSWER_LIMIT} characters, with deckhand ask apply {{ref}} --reply"
    " --file FILE, a file in your input folder, before you save the change summary and before you stop."
)
ANSWERED = "{key}'s hand answered you:"
UNANSWERED = "{key}'s hand has not answered you yet:"
HEARD = (
    "tell the person now: what you wrote went to {key}'s hand, and its answers come back here in chat."
    " It changes code only where you asked for a change. This is what it got:"
)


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
        code = {"code": comment["code"]} if comment.get("code") else {}
        found.append(
            {"id": comment_key(comment), "comment": comment.get("id"), "location": place, "content": said} | code
        )
    return found


# A comment's lines are the review commit's own, or the base's on the old side, never the head's.
def _code(worktree: Path, built: dict, comment: dict, runner: Runner) -> list[str]:
    path, first, last = comment.get("path"), comment.get("start_line"), comment.get("end_line")
    if not path or not isinstance(first, int):
        return []
    commit = built["base"] if comment.get("side") == "old" else built["sha"]
    last = min(last, first + CODE_LINES - 1) if isinstance(last, int) else first
    try:
        text = git.show(worktree, commit, path, runner)
    except git.GitError:
        return []
    return screen.clean(around(text, first, last)) if first <= len(text.splitlines()) else []


# A Not yet typed in the sign-off dialog carries its words alone, so they are its one item.
def items(record: Record) -> list[dict]:
    held = record.data.get("comments")
    if isinstance(held, list) and held:
        return [item for item in held if isinstance(item, dict) and isinstance(item.get("id"), str)]
    return typed([], str(record.data.get("note") or ""))


def item_line(item: dict) -> str:
    return f"{item['location']}: {item['content']}" if item.get("location") else str(item.get("content", ""))


def _code_lines(item: dict) -> list[str]:
    code = item.get("code")
    return [f"    {line}" for line in code] if isinstance(code, list) else []


def wake_lines(record: Record, ref: str) -> list[str]:
    asked = [line for item in items(record) for line in (f"- {item['id']}: {item_line(item)}", *_code_lines(item))]
    return [ITEMS, *asked, ANSWER_RULE.format(ref=ref)]


def heard(record: Record, key: str) -> list[str]:
    return [HEARD.format(key=key), *(line for item in items(record) for line in _yours(item))]


def _yours(item: dict) -> list[str]:
    return [*_indented("You: ", item_line(item)), *_code_lines(item)]


# Only the first line starts at the margin, so no line of the text can pass for a You or a Hand line.
def _indented(who: str, said: str) -> list[str]:
    first, *rest = said.splitlines() or [""]
    return [f"{who}{first}", *(f"      {line}" for line in rest)]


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


# Every new request keeps what the hand has not answered, even once it stopped; an edited comment takes its old place.
def carrying(request: Record, records: Sequence[Record], new: list[dict]) -> Record:
    open = asked(records, request.subject)
    owed = items(open) if open is not None and answer_of(records, request.subject, open) is None else []
    edited = {item["comment"] for item in new if item.get("comment")}
    left = {item["id"]: item for item in [*(i for i in owed if i.get("comment") not in edited), *new]}
    data = {"note": "\n".join(map(item_line, left.values())), "comments": list(left.values())}
    return replace(request, data=request.data | data)


def follow_up(records: list[Record], story: dict, head: str, words: str, session: str, by: str) -> Record:
    key, id = story["identifier"], story["id"]
    held = signoff.signed(records, id)
    if held is not None and held.data.get("answer") == signoff.SIGN and signoff.voided(records, id, held) is None:
        raise Refusal(f"{key} is signed off; a change to it is a Not yet on its sign-off question")
    if not words:
        raise Refusal("the person has typed nothing new in the captain's chat to send")
    open = asked(records, id)
    # A hand at work may have moved the head past its last summary, so the words go to the request already open.
    version = signoff.version_at(records, id, head) or (open.version if open is not None else None)
    if version is None:
        raise Refusal(f"{key} has no change summary at {head} yet; its hand is still at work")
    data = {"answer": signoff.NOT_YET, "nonce": secrets.token_hex(4), "by": by, "via": answers.role()}
    request = Record(signoff.KIND, id, version, f"person:{session}", data | claims.stamp(records))
    return carrying(request, records, typed([], words))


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
    said = {id: "\n".join(screen.clean([found[id]])).strip() for id in ids}
    if not all(said.values()):
        raise Refusal("every answer must be a non-empty string")
    for id, answer in said.items():
        if len(answer) > ANSWER_LIMIT:
            size = f"{len(answer)} characters, over the limit of {ANSWER_LIMIT}"
            raise Refusal(f"the answer to {id} is {size}; shorten it and save the answers again")
    return said


# A message is shown as one line, so a newline or an escape code can never start a forged line.
def joined(said: str) -> str:
    return " ".join(" ".join(screen.clean([said])).split())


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
    return _told(held, reply, key)


def _told(held: Record, reply: Record | None, key: str) -> list[str]:
    said = reply.data.get("answers") or {} if reply is not None else {}
    lines = [(ANSWERED if reply is not None else UNANSWERED).format(key=key)]
    for item in items(held):
        lines += [*_yours(item), *(_indented("Hand: ", said.get(item["id"], "")) if reply else [])]
    return lines


# The mark names the words shown, so it holds through any head or turn and an answer saved anew is shown again.
def read_record(story: str, reply: Record) -> Record:
    said = content_hash(json.dumps(reply.data, sort_keys=True))[:12]
    return Record(READ, story, f"{reply.version}:{said}", "agent:captain", {})


def _unread(records: Sequence[Record], story: str) -> tuple[Record, Record] | None:
    held = asked(records, story)
    reply = answer_of(records, story, held) if held is not None else None
    if held is None or reply is None:
        return None
    mark, seen = read_record(story, reply), versions.held(list(records), READ, story)
    return None if seen is not None and seen.version == mark.version else (held, reply)


# Answers the captain has not shown yet; a new request replaces them.
def unshown(records: Sequence[Record], story: str, key: str) -> list[str]:
    found = _unread(records, story)
    return _told(*found, key) if found is not None else []


# Only the captain's read counts as shown, so an answer read by a person or an agent elsewhere is never lost.
def show(store: Store, records: Sequence[Record], story: str, key: str, head: str) -> list[str]:
    held = asked(records, story)
    reply = answer_of(records, story, held) if held is not None else None
    if reply is None:
        return replied(records, story, key, head)
    lines = unshown(records, story, key)
    if lines and answers.role() == asks.CAPTAIN:
        # A mark that cannot be written shows the answer again rather than hiding it now.
        with contextlib.suppress(Refusal):
            ops.ensure_record(store, story, read_record(story, reply))
    return lines


# An answer reaches the person whatever its hand does next, so no head, gap or finding holds it back.
def news(story: dict, records: list[Record]) -> list[queue.Item]:
    found = _unread(records, story["id"])
    next = [f"{queue.SIGNOFF_SKILL} {story['identifier']}"]
    return [queue.story_item(REPLY, 0, story, found[1].at, [NEWS], next)] if found is not None else []


def unread(worktree: Path, built: dict, records: Sequence[Record], story: str, key: str, runner: Runner) -> bool:
    try:
        return bool(unsent(tuicr.person_comments(worktree, built, runner), records, story, built["sha"]))
    except (git.GitError, ValueError):
        raise Refusal(f"the tuicr comments on {key} cannot be read; run this again once tuicr runs") from None


def words(pending: decisions.Pending, found: Answer) -> str | None:
    if found.answer == signoff.SEND_WORDS:
        return pending.words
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
    coded = [comment | {"code": _code(worktree, built, comment, runner)} for comment in said]
    asked = carrying(asked, records, typed(coded, typed_words))
    return (asked, *([sent_record(records, story, pending.version, said, asked.author)] if said else []))
