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

Above: where the sign-off stands and what is missing. REF is $story. Talk to the person plainly.
Before answering about another story, run `deckhand signoff context REF` with its REF, so its words
stay apart.

For every decision, run `deckhand decide context KIND REF`, say its `chat:` lines, pass its JSON
unchanged to the question dialog, then run `deckhand decide apply NONCE` once answered and follow
what it prints.

When the context shows the hand's answers, or that it has not answered yet, first say all those
lines in full, code included, then ask in chat, never in a dialog, what more they have to say. When
they reply, run `deckhand signoff apply REF reply`, which sends what they typed since.
Say every line it prints, check the last `You:` is what they meant, and stop: the next answer comes
back here. Go on only once every comment is answered and they are done.

Then take what the hand left. Only a P1 the hand proposes to leave unfixed and a fix that changes the
Contract are asked: decide each finding a `missing:` line says to decide, with `deckhand decide context finding
REF --finding ID`; one that waits for the hand is not yet the person's. A stage stopped at its cap
is decided with `deckhand decide context review-cap REF --stage branch`, or `--stage plan`. With no
change summary above, the hand is not done: stop here.

Then run `deckhand signoff apply REF review` and show the tuicr line it prints. When it selects no
hunk, go to the sign-off question; when it names a question, ask that; otherwise decide `deckhand
decide context tuicr REF`, even when they say tuicr is done. Unless Done or Send my words is
recorded, stop. When `decide apply` says the hand has their words, say every line it prints and
stop; when it names the sign-off question, ask it.

Last, decide `deckhand decide context sign-off REF`. While anything is missing it offers "Not yet"
and "Back". "Not yet" reaches the hand only as the person's own words. A
bare "Not yet" holds the story without them: say so, stop, and decide again only once they write.
Otherwise never ask again. On "Sign off", tell the person the hand merges it
next, pinned to this head. When deckhand refuses, say why, then follow its `next:` or stop.
