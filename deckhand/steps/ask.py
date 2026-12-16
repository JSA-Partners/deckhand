from __future__ import annotations

import json

from deckhand import asks, claims, features, inputs, ops, talk
from deckhand.step import Refusal, hand_role, register, team_key
from deckhand.steps.build import StoryStep, parse

USAGE = (
    "ask takes REF and [--team-key KEY]; context [--json], apply --file QUESTION.json, apply --edit --file EDIT.json,"
    " apply --reply --file REPLY.json, or apply --say --file MESSAGE.md"
)


SAY_FIRST = (
    "work outside this story's plan, missing, broken or removed in any repository, goes first to the captain with"
    " --say --file NOTE.md, and the captain adds a story or asks the person"
)
SAID_NEXT = (
    "the captain is told: do what does not need an answer, then stop;"
    " if it adds a story yours waits for, you are woken once that story is Done"
)
REPLIED_NEXT = "the hand is woken with your answer"


def _read(path: str) -> str:
    return inputs.read(path, "--file", USAGE)


def _arguments(args: list[str]) -> dict:
    rest, flags = [], {"edit": False, "reply": False, "say": False, "file": ""}
    it = iter(args)
    for arg in it:
        if arg in ("--edit", "--reply", "--say"):
            flags[arg[2:]] = True
        elif arg == "--file":
            flags["file"] = next(it, "")
        else:
            rest.append(arg)
    parsed = parse(rest, USAGE)
    if len(parsed["words"]) != 1:
        raise Refusal(f"ask takes one story REF; {USAGE}")
    if sum((flags["edit"], flags["reply"], flags["say"])) > 1:
        raise Refusal(f"--edit, --reply and --say are three kinds of file; {USAGE}")
    return parsed | flags


def _message(text: str) -> str:
    line = talk.joined(text)
    if not line:
        raise Refusal("the message is empty")
    if len(line) > asks.SAY_LIMIT:
        raise Refusal(f"the message is {len(line)} characters; at most {asks.SAY_LIMIT}")
    return line


def _status(answer: object) -> str:
    return answer if isinstance(answer, str) else "open"


@register("ask")
class Ask(StoryStep):
    def _located(self, parsed: dict) -> tuple[dict, list, set[str]]:
        store = self._store_for_run()
        feature = features.owning(store, team_key(parsed), parsed["words"][0])
        story = features.story(store, feature, parsed["words"][0])
        return story, feature.records.get(story["id"], []), {s["identifier"] for s in feature.live}

    def context(self, args: list[str]) -> None:
        parsed = _arguments(args)
        if not parsed["json"]:
            inputs.name_folder()
        story, records, _ = self._located(parsed)
        questions = [{"id": r.subject.rpartition(":")[2]} | r.data for r in records if r.kind == asks.QUESTION]
        edits = [{"id": r.subject.rpartition(":")[2]} | r.data for r in records if r.kind == asks.EDIT_REQUEST]
        for held in questions:
            held["answer"] = _answer(records, held["id"], asks.ANSWER)
        for held in edits:
            held["answer"] = _answer(records, held["id"], asks.EDIT)
        shape = {"question": asks.QUESTION_SHAPE, "edit": asks.EDIT_SHAPE, "reply": talk.REPLY_SHAPE}
        held = talk.waiting(records, story["id"])
        waiting = talk.items(held) if held is not None else []
        if parsed["json"]:
            print(
                json.dumps(
                    {
                        "story": story["identifier"],
                        "shape": shape,
                        "limits": {"question": asks.QUESTION_LIMIT},
                        "options": asks.OPTIONS_RULE,
                        "questions": questions,
                        "edits": edits,
                        "reply": waiting,
                    },
                    indent=2,
                )
            )
            return
        print(f"ask {story['identifier']}: {SAY_FIRST}")
        print(
            f"a choice inside this story that its plan leaves open is a question, as {json.dumps(asks.QUESTION_SHAPE)}"
        )
        print(f"question: {asks.QUESTION_RULE}")
        print(f"options: {asks.OPTIONS_RULE}")
        print(f"or a change to Claude Code's own config as {json.dumps(asks.EDIT_SHAPE)} with --edit")
        for held in questions:
            print(f"{held['id']} {held['question']} {_status(held['answer'])}")
        for held in edits:
            print(f"{held['id']} {held['path']} {_status(held['answer'])}")
        if waiting:
            print(f"or plain answers to the person's items as {json.dumps(talk.REPLY_SHAPE)} with --reply:")
        for item in waiting:
            print(f"{item['id']} {talk.item_line(item)}")

    def apply(self, args: list[str]) -> None:
        parsed = _arguments(args)
        story, records, known = self._located(parsed)
        claims.owned(story, self.viewer())
        text = _read(parsed["file"])
        held, ref = talk.waiting(records, story["id"]), story["identifier"]
        if parsed["reply"] and held is None:
            raise Refusal(f"no comment from the person waits for a reply on {ref}")
        if not (parsed["reply"] or parsed["edit"] or parsed["say"]) and talk.owed(records, story["id"]):
            raise Refusal(f"answer the person's sign-off items first, in plain words, with ask apply {ref} --reply")
        if parsed["reply"] and held is not None:
            record = talk.reply_record(story["id"], held, talk.parse_reply(text, held))
        elif parsed["say"]:
            kind = asks.SAID if hand_role() else asks.REPLIED
            record = asks.said_record(story["id"], _message(text), records, kind)
        elif parsed["edit"]:
            record = asks.edit_record(story["id"], asks.parse_edit(text))
        else:
            found = asks.parse_question(text)
            asks.on_the_board(found, story["identifier"].rpartition("-")[0], known)
            record = asks.question_record(story["id"], found)
        ops.ensure_record(self._store_for_run(), story["id"], record)
        print(f"done: recorded {record.kind} {record.subject.rpartition(':')[2]} on {story['identifier']}")
        if parsed["say"]:
            print(SAID_NEXT if hand_role() else REPLIED_NEXT)


def _answer(records: list, subject: str, kind: str) -> str | None:
    found = asks.answer_of(records, subject, kind)
    return found.data["answer"] if found else None
