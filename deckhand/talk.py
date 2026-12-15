from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from deckhand import decisions, signoff, tuicr, versions
from deckhand.answers import Answer
from deckhand.git import Runner
from deckhand.records import Record, content_hash
from deckhand.store import Store

SENT = "tuicr-sent"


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
    story = pending.stories[0]
    said = unsent(tuicr.person_comments(worktree, built, runner), records, story, pending.version)
    words = pending.words.splitlines() if found.answer == signoff.SEND_WORDS else []
    note = "\n".join([*words, *map(tuicr.comment_line, said)])
    if not note:
        return ()
    asked = decisions.change_request(store, pending, by, found.session_id, note)
    return (asked, *([sent_record(records, story, pending.version, said, asked.author)] if said else []))
