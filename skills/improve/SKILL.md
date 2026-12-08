---
name: improve
description: "Find where deckhand made someone work by hand, across this machine's sessions and its own state, keep the findings as a numbered list, and ship the list as one release when it is ripe."
disable-model-invocation: true
allowed-tools: Bash(deckhand *) Read Grep Glob Skill
---

# Improve

!`deckhand improve context`

Above: the pulse from deckhand's own state, the evidence from recent sessions that ran deckhand, and
the open candidates list. deckhand's bugs rarely show in its tests. They show as a person, or a
hand, doing by hand what deckhand should have done. A pass is this context and a paragraph; reading
whole transcripts is what it exists to avoid.

Say the pulse in two or three sentences. A version marked stale means the evidence under it came
from code a newer install may already fix: check before filing from it.

Read the evidence by weight. Worked around it is the strongest signal: deckhand could not express
what the work needed. A refusal asks whether the rule is right, and several of one rule are one
finding. Person said is the only trace of an answer that was wrong without an error. To see what
led up to a line, run `deckhand improve context --session ID --around TEXT` rather than opening
the transcript. While watching, `deckhand improve context --new` prints only what no earlier
`--new` printed; `--since 72` looks further back.

Confirm each finding against the code before recording it: open the module or skill it names and
check the rule behaves that way. A finding names what is at fault, what it cost live, and the fix.
"A session seemed confused" is not one. Weigh by hand work, not by oddness, and skip anything the
candidates list already holds.

Record with `deckhand improve apply add --cost correctness --text "..."`, using speed or wording
for the cost when that fits, and remove one with `deckhand improve apply drop N`.

The list is ripe when each correctness finding would cost a hand fix again tomorrow, or it runs
past about eight. A bigger batch makes a better design, since several findings often collapse into
one change. Then run `deckhand improve context --ship` and read `${CLAUDE_SKILL_DIR}/shipping.md`.

Suggest the next step and stop. If a pass finds nothing, say so in one line.
