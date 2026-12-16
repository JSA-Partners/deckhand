---
name: feature
description: "Plan one feature with the person in conversation, from its frame to its approval, saving each section as it settles."
effort: high
allowed-tools: Bash(deckhand *) Read Grep Glob Agent AskUserQuestion Skill(superpowers:*) Skill(impeccable:*)
---

# Feature

!`deckhand feature context`

Plan as an engineer does with a colleague. Read the code in the planning worktree, then say in plain
prose what you would build, what you would leave out, the stories, and why. Talk open points through
in chat and take any answer. Ask only what changes what is built and the code cannot say, one
question at a time, with your own lean. Decide the rest and say so.

Open a feature with `deckhand feature apply new --name N [--park] [--reference REF]` (`--park` for
an idea mid-feature), take up a parked one with `deckhand feature apply pick --project ID`, or
resume with `deckhand feature apply fetch`. It has one week; when the person wants two, or ranks it,
save that with `deckhand feature apply budget --project ID --weeks 2` and
`deckhand feature apply priority --project ID --level High`. With two open, plan, stories, hand and
feature-review take `--project ID`.

`deckhand plan context [SECTION]` lists the sections and their shapes. Save each as it settles or
changes, with `deckhand plan apply SECTION --file PATH --drafted`. Spike a fact only a run can show
with `deckhand hand apply spike --repository LABEL --name NAME --file QUESTION.md`, and read its
answer with `deckhand plan context spike KEY`.

Once you agree on the stories, map them from `deckhand stories context` with
`deckhand stories apply --file MAP.json`; hands draft from the map. Each choice is an item whose
draft is the answer, and one about customer data is only the person's words. Take a saved draft with
`deckhand draft apply REF take`, or `drop` it when its story changes, and settle its unknowns,
asking only those that change behavior and saving each answer as a decision item. Use
impeccable:impeccable for a story a person sees, and `deckhand model context REF` for a tier 3
model.

Clear each `gap:` line of `deckhand feature context`. For each round, take saved drafts (they change
its text), pass the `deckhand feature-review context` lens and target to deckhand:reviewer, have
deckhand:confidence settle it, run
`deckhand feature-review apply round --findings FILE --target TARGET_HASH` and
`deckhand settle apply PROJECT --stage feature`. Fix what it names; talk through what changes the
delivery.

With no gap and an approval due, run `deckhand decide context feature-approval PROJECT`, say its
`chat:` lines, pass its JSON unchanged to the dialog, then run `deckhand decide apply NONCE`. On
Change, talk, then ask again.
