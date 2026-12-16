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

When the context above shows the hand's answers, first say all of those lines in full, code
included, then ask in chat, never in a dialog, whether they have more to say. When they reply to the
hand, run `deckhand signoff apply REF reply`, which sends their last message, say the hand has it
and stop; its next answer comes back here. Otherwise go on.

Then take what the hand left for the person. Only a P1 the hand proposes to leave unfixed and a
product choice are asked: decide each finding a `missing:` line says to decide, with
`deckhand decide context finding REF --finding ID`; one that waits for the hand is not yet the
person's. A stage stopped at its cap is decided with
`deckhand decide context review-cap REF --stage branch`, or `--stage plan`. With no change summary
above, the hand is not done: stop here.

Then run `deckhand signoff apply REF review` and show the tuicr line it prints, which the engine
opens in a new tab or copies. When it selects no hunk or names the sign-off question, ask that.
Otherwise decide `deckhand decide context tuicr REF`, even when the person says tuicr is done.
Unless Done or Send my words is recorded, stop. When `decide apply` says the hand has their words,
say every line it prints, code included, and stop; it changes code only where they asked. When it
names the sign-off question, ask it.

Last, decide `deckhand decide context sign-off REF`. While anything is missing it offers
"Not yet" and "Back"; "Back" records nothing. "Not yet" reaches the hand only as the person's own
words. A bare "Not yet" holds the story without them: say so in one line and stop, and decide again
only once they write. Otherwise the answer is final: never ask again. On "Sign off", tell the person
the hand merges it next, pinned to this head. Any new commit needs review and sign-off again. When
deckhand refuses, say why and stop.
