from __future__ import annotations

import re

from deckhand import (
    asks,
    chores,
    clock,
    close,
    crew,
    deadline,
    fleet,
    projects,
    queue,
    review,
    signoff,
    stalls,
    tiers,
    timebox,
)
from deckhand.questions import MARK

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
    clock.BUDGET,
    projects.PRIORITY,
    deadline.KIND,
    timebox.KIND,
    close.KIND,
    close.OFFER,
)

HEADERS = {
    ITEM: "Decision",
    "lean": "Lean proof",
    "feature-approval": "Approve",
    "finding": "Finding",
    review.CAP_DECISION: "Review cap",
    signoff.KIND: "Sign off",
    signoff.SECOND: "2nd sign-off",
    signoff.IN_TUICR: "tuicr",
    chores.AFTER: "After merge",
    asks.ANSWER: "Question",
    asks.EDIT: "Config edit",
    stalls.STALLED: "Stalled",
    queue.PROMPT: "Prompt",
    crew.JOIN: "Join",
    clock.BUDGET: "Budget",
    projects.PRIORITY: "Priority",
    deadline.KIND: "Deadline",
    timebox.KIND: "Time box",
    close.KIND: "Close",
    close.OFFER: "New check",
}

FIX, LEAVE, LEAN, MAKE_STORY = "Fix it", "Leave it", "Prove in Lean", "Make a story"
SHOWN = {
    "finding": {FIX: review.ACCEPT, LEAVE: review.DECLINE},
    "lean": {LEAN: tiers.LEAN_ANSWER},
    chores.AFTER: {MAKE_STORY: chores.MAKE_STORY},
    close.OFFER: {MAKE_STORY: chores.MAKE_STORY},
}


def recorded(kind: str, label: str) -> str:
    plain = label.removesuffix(MARK)
    return SHOWN.get(kind, {}).get(plain, plain)


PIN_OPTIONS = (ITEM, "finding", asks.ANSWER, signoff.KIND, deadline.KIND)
CUSTOMER_OPTIONS = ["Discuss first", "Later"]
CUSTOMER_DESCRIPTIONS = [
    "nothing is recorded; talk it through, then answer in your own words",
    signoff.AGAIN,
]

OPTIONS = {
    "feature-approval": ["Approve", "Change"],
    ITEM: ["Yes", "Change"],
    "lean": [LEAN, tiers.NOT_NEEDED],
    "finding": [FIX, LEAVE],
    review.CAP_DECISION: [review.PROCEED, review.REWORK],
    signoff.KIND: [signoff.SIGN, signoff.NOT_YET],
    signoff.SECOND: [signoff.SIGN, signoff.NOT_YET],
    signoff.IN_TUICR: [signoff.DONE, signoff.LATER],
    chores.AFTER: [signoff.DONE, chores.DROP, MAKE_STORY],
    asks.EDIT: asks.EDIT_OPTIONS,
    stalls.STALLED: [stalls.RESTART, stalls.LEAVE],
    queue.PROMPT: [signoff.DONE, signoff.LATER],
    crew.JOIN: crew.OPTIONS,
    clock.BUDGET: clock.OPTIONS,
    projects.PRIORITY: projects.OPTIONS,
    deadline.KIND: deadline.OPTIONS_DUE,
    timebox.KIND: timebox.OPTIONS,
    close.KIND: close.OPTIONS,
    close.OFFER: [MAKE_STORY, close.NOT_NOW],
}

SIGN_OFF = {
    signoff.SIGN: "the hand merges it, pinned to this head",
    signoff.NOT_YET: "type what the hand should change; Not yet alone holds the story until you do",
    signoff.BACK: "nothing is recorded",
}
CUT = dict(zip(deadline.OPTIONS_EARLY, deadline.DESCRIPTIONS, strict=True))
BY_OPTION = {signoff.KIND: SIGN_OFF, deadline.KIND: CUT}

DESCRIPTIONS = {
    ITEM: ["the draft is the answer", "type the answer in your own words"],
    "lean": [
        "the hand proves the algorithm in Lean and adds a property-based test",
        "no Lean proof; the story's usual checks still run",
    ],
    "feature-approval": ["the feature moves to the build", "type what to change in your own words"],
    "finding": ["the hand fixes the finding", "the finding stays unfixed"],
    review.CAP_DECISION: [
        "carry on with those P1s open; every later change is still reviewed",
        "the hand reworks it and the rounds count again",
    ],
    signoff.SECOND: [
        "the hand merges it, pinned to the signed head",
        "type what to change; the story waits for a new sign-off",
    ],
    signoff.IN_TUICR: ["your tuicr comments are read now", signoff.AGAIN],
    chores.AFTER: [
        "the item is done",
        "type why instead of picking this; the item is dropped with your words",
        "the item becomes its own parked feature, planned later",
    ],
    asks.EDIT: ["you made the change", "the hand carries on without it"],
    stalls.STALLED: ["the hand is woken, or started again if it stopped", "the hand is stopped"],
    queue.PROMPT: [
        "you answered its prompt; the hand is woken once it clears",
        f"put off for {int(fleet.LATER_FOR // 60)} minutes, or until its hand asks something new",
    ],
    crew.JOIN: crew.DESCRIPTIONS,
    clock.BUDGET: clock.DESCRIPTIONS,
    projects.PRIORITY: projects.DESCRIPTIONS,
    timebox.KIND: timebox.DESCRIPTIONS,
    close.KIND: close.DESCRIPTIONS,
    close.OFFER: close.OFFER_DESCRIPTIONS,
}
# A hand's question carries its own options, so each one gets the same description.
EACH = {asks.ANSWER: "sent to the hand as its answer"}
FEATURE_DESCRIPTIONS = {
    "finding": ["the captain fixes the finding", "the finding stays unfixed"],
    review.CAP_DECISION: [
        "carry on with those P1s open; every later change is still reviewed",
        "the captain reworks the feature and the rounds count again",
    ],
}

RECORDED = (
    "lean",
    "finding",
    review.CAP_DECISION,
    signoff.KIND,
    signoff.SECOND,
    chores.AFTER,
    asks.ANSWER,
    asks.EDIT,
    stalls.STALLED,
    crew.JOIN,
    clock.BUDGET,
    projects.PRIORITY,
    timebox.KIND,
    close.OFFER,
)
CHOSEN = (
    "lean",
    "finding",
    review.CAP_DECISION,
    signoff.KIND,
    signoff.SECOND,
    chores.AFTER,
    asks.EDIT,
    stalls.STALLED,
    queue.PROMPT,
    crew.JOIN,
    clock.BUDGET,
    projects.PRIORITY,
    deadline.KIND,
    timebox.KIND,
    close.KIND,
    close.OFFER,
)

OWN_WORDS = {
    signoff.KIND: signoff.NOT_YET,
    signoff.SECOND: signoff.NOT_YET,
    chores.AFTER: chores.DROP,
    signoff.IN_TUICR: signoff.SEND_WORDS,
}
WORDS = {
    signoff.KIND: signoff.NOT_YET,
    signoff.SECOND: signoff.NOT_YET,
    "feature-approval": "Change",
    ITEM: "Change",
    chores.AFTER: chores.DROP,
    signoff.IN_TUICR: signoff.SEND_WORDS,
}
WORDS_SENT = "sends what you said in chat, shown above"
QUOTED = 64
# With chat words, tuicr offers them as their own option, so Done alone never sends them.
TUICR_WORDS = [signoff.DONE, signoff.SEND_WORDS, signoff.LATER]


def tuicr_words(words: str) -> list[str]:
    said = " ".join(re.sub(r"[`|\\*]+", "", words).replace('"', "'").split())
    cut = said if len(said) <= QUOTED else said[: QUOTED + 1].rsplit(" ", 1)[0].rstrip(".,;:") + "..."
    return [
        "your tuicr comments are read now; what you said in chat is not sent",
        f'sends "{cut}" with your tuicr comments',
        DESCRIPTIONS[signoff.IN_TUICR][1],
    ]


# The answers themselves show beside the dialog, so its pinned description stays short enough to copy exactly.
def with_replies(description: str, replied: list[str]) -> str:
    answered = sum(1 for line in replied if line.startswith("Hand: "))
    if not answered:
        return f"{description}; the hand has not answered your comments yet"
    return f"{description}; the hand answered {answered} comment{'s' if answered != 1 else ''}, shown with this dialog"


MIRRORED = ("feature-approval", signoff.KIND, deadline.KIND)
SIGN_OFF_LABELS = [signoff.SIGN, signoff.NOT_YET, signoff.BACK]

POSITIVE = {
    "feature-approval": "Approve",
    "lean": tiers.LEAN_ANSWER,
    signoff.IN_TUICR: signoff.DONE,
    close.KIND: close.DONE,
}
