---
name: feature
description: "Plan one feature from its frame to its approval, drafting and saving each section without asking."
effort: high
allowed-tools: Bash(deckhand *) Read Grep Glob Agent AskUserQuestion Skill(superpowers:*) Skill(impeccable:*)
---

# Feature

!`deckhand feature context`

Open a feature with `deckhand feature apply new --name N [--park] [--reference REF]`
(`--park` parks an idea mid-feature); pick or park one with
`deckhand feature apply pick --project ID` or `deckhand feature apply park --project ID`. Two
features open? Add `--project ID` to plan, stories, hand and feature-review. Read code only with
Read, Grep and Glob in the planning worktree; on resuming, `deckhand feature apply fetch`.
A story marked `algorithm` needs the `lean` decision; a tier 3 story needs a model, as
`deckhand model context REF` says.
Draft every section from the code, no interview; "your best guess" is final. Save what is
settled to the Frame after each answer. Use impeccable:impeccable for a story a person sees.
For every decision, run `deckhand decide context KIND SUBJECT`, say its `chat:` lines, pass its
JSON unchanged to the dialog, then `deckhand decide apply NONCE` once answered. At the Frame, ask
`deckhand decide context budget PROJECT`, and, while context reads No
priority, `deckhand decide context priority PROJECT`.

`deckhand plan context` lists the sections; save each with
`deckhand plan apply SECTION --file PATH --drafted`. Structured sections take the JSON
`deckhand plan context SECTION` prints.

At Facts, spike each fact that needs a command run, its question in a file:
`deckhand hand apply spike --repository LABEL --name NAME --file QUESTION.md`; its fact names
the printed KEY. Draft the rest and end the turn. Fill each fact's verified_by from its unread
spike, `deckhand plan context spike KEY`; keep a moot fact.

Map the stories from `deckhand stories context`. Save the map with
`deckhand stories apply --file MAP.json`, which names each REF; ask each item with
`deckhand decide context decision-item ITEM --story REF`.

Take each saved Draft, unasked, with `deckhand draft apply REF take`; a Change dropping one runs
`deckhand draft apply REF drop`.

Settle each gap `deckhand feature context` names; ask each `note:` before approval. For the
feature review, pass the lens and target `deckhand feature-review context` prints to
deckhand:reviewer, deckhand:confidence scores, groups and settles the list; save it with
`deckhand feature-review apply round --findings FILE --target TARGET_HASH`, then
`deckhand settle apply PROJECT --stage feature`. Propose only P1s; decide a proposal
with `deckhand decide context finding PROJECT --finding ID`, the cap with
`deckhand decide context review-cap PROJECT --stage feature`. Once no gap remains, and after a
Change, run `deckhand decide context feature-approval PROJECT`, whose chat lines are the summary.
