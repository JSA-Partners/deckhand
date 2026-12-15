---
name: signoff
description: "Walk the person through one story's sign-off, from a reminder in chat through tuicr, and record their decision."
arguments: story
argument-hint: "<story>"
effort: high
allowed-tools: Bash(deckhand *) Read Grep Glob AskUserQuestion
---

# Sign-off $story

!`deckhand signoff context $story`

Above: where the sign-off stands at this head and what is still missing. REF is $story. Talk to
the person plainly.

Every decision runs the same way: run `deckhand decide context KIND REF`, say its `chat:` lines,
pass its JSON unchanged to the question dialog, then run `deckhand decide apply NONCE` once
answered and follow what it prints.

First take what the hand left for the person. Only a P1 the hand proposes to leave unfixed and a
product choice are asked: decide each finding a `missing:` line says to decide, with
`deckhand decide context finding REF --finding ID`; one that waits for the hand is not yet the
person's. A stage stopped at its cap is decided with
`deckhand decide context review-cap REF --stage branch`, or `--stage plan`. When the context above
shows no change summary, the hand is not done: stop here.

Then run `deckhand signoff apply REF review` and show the tuicr line it prints, which the engine
opens in a new tab or copies. When it selects no hunk, go to the sign-off question. Otherwise decide
`deckhand decide context tuicr REF`, even when the person says tuicr is done. Its chat lines are
the reminder: what the story was for, what changed, its checks and what the agent settled, then
the hand's plain answers to the person's comments, which the person may answer in their own words.
Unless Done or Send my words is recorded, stop. Then `decide apply` reads what goes to the hand
itself: when it says the story waits on its hand's change, tell the person the hand has it and
stop; when it names the sign-off question, ask it.

Last, decide `deckhand decide context sign-off REF`. While anything is missing it offers
"Not yet" and "Back"; "Back" records nothing. "Not yet" reaches the hand only as the person's own
words of what to change. A bare "Not yet" holds the story without them: say so in one line and
stop, and decide again only once the person writes them. Otherwise the answer is final: never ask
again. On "Sign off", tell the person the hand merges it next, pinned to this head. Any new commit
needs review and sign-off again. When deckhand refuses because the story waits on a change the
person asked for, say so and stop.
