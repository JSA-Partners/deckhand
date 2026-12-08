---
name: improve
description: "Find where deckhand made someone work by hand, across this machine's sessions and its own state, keep the findings as a numbered list, and ship the list as one release when it is ripe."
disable-model-invocation: true
allowed-tools: Bash(deckhand *) Read Grep Glob Skill
---

# Improve

!`deckhand improve context`

Above: the pulse from deckhand's own state, the evidence from recent sessions that ran deckhand, and
the open candidates list. deckhand's bugs show as a person, or a hand, doing by hand what deckhand
should have done. A pass is this context and a paragraph, never whole transcripts.

Say the pulse, the wait on the queue included, in two or three sentences. A version marked stale
means a newer install may already fix what is under it: check before filing from it.

Read the evidence by weight. Worked around it is the strongest: deckhand could not express what the
work needed. A refusal asks whether the rule is right; several of one rule are one finding. A typed
gate is a question always answered the same way. Person said is the only trace of an answer wrong
without an error. To see what led up to a line, run
`deckhand improve context --session ID --around TEXT`. While watching,
`deckhand improve context --new` prints only what no earlier `--new` printed; `--since 72` looks
further back.

Confirm each finding against the code: open the module or skill it names and check the rule
behaves that way. A finding names what is at fault, what it cost live, and the fix. Weigh by hand
work, not by oddness, and skip what the candidates list already holds.

Record with `deckhand improve apply add --cost correctness --text "..."`, or speed or wording, and
end the text with its root cause from `${CLAUDE_SKILL_DIR}/bug-classes.md`. On the third patch to
one mechanism, propose removing it. Remove a finding with `deckhand improve apply drop N`.

The list is ripe when each correctness finding would cost a hand fix again tomorrow, or past about
eight. Several findings often collapse into one change. Then run `deckhand improve context --ship`
and read `${CLAUDE_SKILL_DIR}/shipping.md`.

Suggest the next step and stop. If a pass finds nothing, say so in one line.
