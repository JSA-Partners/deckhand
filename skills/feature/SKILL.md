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
Read and Grep in the planning worktree; on resuming, `deckhand feature apply fetch`.
A story marked `algorithm` needs the `lean` decision; a tier 3 story needs a model, as
`deckhand model context REF` says.
Shape it with superpowers:brainstorming before its Frame. Mark no option recommended, in chat or
dialog. Save what is settled to the Frame after each answer. Use impeccable:impeccable for a story
a person sees.
For every decision, run `deckhand decide context KIND SUBJECT`, pass its JSON unchanged to the
dialog, then `deckhand decide apply NONCE` once answered. At the Frame the person sets one or two
weeks with `deckhand decide context budget PROJECT`; approval waits for it. feature-approval takes
the project id.

`deckhand plan context` lists the sections and each answered spike's KEY. Save each section
with `deckhand plan apply SECTION --file PATH --drafted`. Structured sections take the JSON
`deckhand plan context SECTION` prints.

At Facts, ask as a spike each fact that needs a command run, its one-line question in a file:
`deckhand hand apply spike --repository LABEL --file QUESTION.md`. Draft the rest, then end
the turn. Read each spike `deckhand plan context` marks unread with
`deckhand plan context spike KEY` and fold it into its fact, which names KEY.

Map the stories from `deckhand stories context`. Save the map with
`deckhand stories apply --file MAP.json`, which names each REF; ask each item with
`deckhand decide context decision-item ITEM --story REF`.

Take each Draft, on `deckhand: a draft was saved`, with `deckhand draft apply REF take`,
unasked. For a Change dropping a draft, run `deckhand draft apply REF drop`.

Settle each gap `deckhand feature context` names. For the feature review, pass the
lens and target `deckhand feature-review context` prints to deckhand:reviewer, deckhand:confidence
scores the list; save it with
`deckhand feature-review apply round --findings FILE --target TARGET_HASH`. Decide a proposed
finding with
`deckhand decide context finding PROJECT --finding ID`, the cap with
`deckhand decide context review-cap PROJECT --stage feature`. Once no gap remains, and again
after revising for a Change, show `deckhand plan context approval` and decide feature-approval.
