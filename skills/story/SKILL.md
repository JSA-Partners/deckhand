---
name: story
description: "Build one story in its worktree, from implementation plan through review to its change summary, then stop for the person's sign-off."
arguments: story
argument-hint: "<story>"
effort: high
disable-model-invocation: true
allowed-tools: Bash Read Write Edit Grep Glob Agent Skill(superpowers:*) Skill(impeccable:*) Skill(deckhand:*)
---

# Story $story

!`deckhand build context $story`

Above: your worktree and approved spec; build to it. REF is $story. Never address the person or
name a command in text. Work outside your plan, missing, broken or removed elsewhere, goes first to
the captain: `deckhand ask apply REF --say --file FOLDER/NOTE.md`. Only a choice your story's plan
leaves open is a question, `--file FOLDER/QUESTION.json` as `deckhand ask context REF` prints; then
stop. A Claude Code config change adds `--edit`, sign-off answers `--reply`.
On `deckhand: a message waits` or a turn opening with one, do what `deckhand mail context REF` says,
then `deckhand mail apply REF ack SEQ`. A rerun resumes at the first undone step;
`deckhand merge context REF` shows a sign-off. Fix the rule a refusing command names; on
RATELIMITED, wait in-turn and rerun. Run every deckhand command alone. Write input files in the
input folder, FOLDER, by literal path. Never narrate reviewer returns or reread contexts.

Plan with superpowers:writing-plans and a manifest shaped as
`deckhand implplan context REF` prints; save both with `deckhand implplan apply REF --plan FOLDER/PLAN.md --manifest FOLDER/MANIFEST.json`.

Review the plan in rounds from `deckhand review context REF --stage plan`: one deckhand:reviewer per
lens at once, each given its stage, scope, lens, target, spec paths and carried findings, then
deckhand:confidence on the joined list, target, spec and the settle shape context prints. Save
with `deckhand review apply REF round --stage plan --findings FOLDER/FILE --target HASH`, then
`deckhand settle apply REF --stage plan`. Resolve only P1s and what a gap line names, with
`deckhand review apply REF resolve --stage plan --accept ID` (repeatable) or
`--propose-accept ID` or `--propose-decline ID` with `--title TEXT --reason TEXT`.
A P1 left unfixed, a fix that changes the Contract and the review cap are the person's; no docs
decision excuses one. Fix, rerun context.

Build with superpowers:test-driven-development, and impeccable:impeccable when a person sees it;
commit with `deckhand build apply REF commit --message FOLDER/FILE`, then deckhand:document,
committing its edits. Sync with `deckhand build apply REF sync`, committing resolved conflicts, then
`deckhand checks apply REF` and `deckhand build apply REF push`.

Review the branch likewise with `--stage branch`. Fix only what settle names, commit, rerun checks
and push; each new head owes a round.

Write the change summary by intent, shaped as `deckhand signoff context REF` prints, with
`to_check` the riskiest lines and why each matters; save with
`deckhand signoff apply REF summary --summary FOLDER/SUMMARY.json`, then stop.

After sign-off, run `deckhand merge apply REF`; fix and review a void. Once merged, take main with
`deckhand after apply REF sync` and do what you can of `deckhand after context REF` with
`deckhand after apply REF done N --note TEXT`, others with `person N --why TEXT`.
