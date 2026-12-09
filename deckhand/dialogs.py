from __future__ import annotations

from deckhand import asks, chores, clock, close, crew, deadline, queue, review, signoff, stalls, tiers, timebox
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
    deadline.KIND: "Deadline",
    timebox.KIND: "Time box",
    close.KIND: "Close",
    close.OFFER: "New check",
}

SHOWN = {
    "finding": {"Fix it": review.ACCEPT, "Leave it": review.DECLINE},
    "lean": {"Prove in Lean": tiers.LEAN_ANSWER},
    chores.AFTER: {"Make a story": chores.MAKE_STORY},
    close.OFFER: {"Make a story": chores.MAKE_STORY},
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

FINDING_OPTIONS = ["Accept, plannable", "Accept, not plannable", "Decline, plannable", "Decline, not plannable"]
FINDING_DESCRIPTIONS = [
    "the hand fixes it; planning could have caught it",
    "the hand fixes it; planning could not have caught it",
    "it stays unfixed; planning could have caught it",
    "it stays unfixed; planning could not have caught it",
]

OPTIONS = {
    "feature-approval": ["Approve", "Change"],
    ITEM: ["Yes", "Change"],
    "lean": [tiers.LEAN_ANSWER, tiers.NOT_NEEDED],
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
    clock.BUDGET: clock.OPTIONS,
    deadline.KIND: deadline.OPTIONS_DUE,
    timebox.KIND: timebox.OPTIONS,
    close.KIND: close.OPTIONS,
    close.OFFER: close.OFFER_OPTIONS,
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
    signoff.IN_TUICR: ["your tuicr comments are read now", signoff.AGAIN],
    chores.AFTER: [
        "the item is done",
        "type why instead of picking this; the item is dropped with your words",
        "the item becomes its own parked feature, planned later",
    ],
    asks.EDIT: ["you made the change", "the hand carries on without it"],
    stalls.STALLED: ["the hand is woken, or started again if it stopped", "the hand is stopped"],
    queue.PROMPT: ["you answered its prompt; the hand is woken once it clears", signoff.AGAIN],
    crew.JOIN: crew.DESCRIPTIONS,
    clock.BUDGET: clock.DESCRIPTIONS,
    timebox.KIND: timebox.DESCRIPTIONS,
    close.KIND: close.DESCRIPTIONS,
    close.OFFER: close.OFFER_DESCRIPTIONS,
}
FEATURE_DESCRIPTIONS = {
    "finding": ["the finding stays unfixed", "the captain fixes the finding"],
    review.CAP_DECISION: [
        "carry on with those P1s open; every later change is still reviewed",
        "the captain reworks the feature and the rounds count again",
    ],
}

ASKS = {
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
    clock.BUDGET: "Set the budget of",
    deadline.KIND: deadline.ASK,
    timebox.KIND: timebox.ASK,
    close.KIND: close.ASK,
    close.OFFER: close.OFFER_ASK,
}
STAGE_CAP = {
    "branch": "Three review rounds left a P1 open. Proceed to sign-off or rework the branch for",
    "feature": "Three review rounds left a P1 open. Proceed to approval or rework the feature",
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
    deadline.KIND,
    timebox.KIND,
    close.KIND,
    close.OFFER,
)

OWN_WORDS = {signoff.KIND: signoff.NOT_YET, signoff.SECOND: signoff.NOT_YET, chores.AFTER: chores.DROP}
MIRRORED = ("feature-approval", signoff.KIND, deadline.KIND)
SIGN_OFF_LABELS = [signoff.SIGN, signoff.NOT_YET, signoff.BACK]

POSITIVE = {
    "feature-approval": "Approve",
    "lean": tiers.LEAN_ANSWER,
    signoff.IN_TUICR: signoff.DONE,
    close.KIND: close.DONE,
}
