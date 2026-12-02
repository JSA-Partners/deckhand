---
name: lookout
description: Use when a contributor asks what deckhand's sessions are doing, whether deckhand has bugs, how long the person waits on the queue, or to resume the self-improvement loop
allowed-tools: Bash(uv run .claude/skills/lookout/scripts/*) Bash(bin/deckhand captain context*) Read Grep Glob
---

# Watching deckhand improve itself

deckhand's bugs rarely show in its own tests. They show as a person doing by hand what the plugin
should have done, in one of the Claude Code sessions running a story. This loop finds those moments,
turns them into a list, and ships the list as one release. A pass is two commands and a paragraph.
Reading whole transcripts is what it exists to avoid.

## 1. Take the pulse

From the development copy, so the pass sees fixes that are not released yet:

```bash
bin/deckhand captain context --board --no-color
```

This reads only the engine's snapshot in SQLite, never Linear. It prints the needs-you, working,
stopped, queued, team and done-today sections and the brief. Say the answer in two or three
sentences and stop. A session that holds no story is an open hand, not a fault.

## 2. Scan for evidence

```bash
uv run .claude/skills/lookout/scripts/scan_sessions.py --since 24
```

Each block opens with the session's role and story (`hand-REF`, `spike-KEY`, `captain`, with an
operator prefix when several people share a team) and the deckhand version it ran. A block marked
stale was raised by code a release has since replaced, so check the fix before filing from it.

Signals, heaviest first: worked around it (a raw `gh` write, `git push`, `curl` to Linear, `sqlite3`
on `deckhand.db`, Python importing deckhand), typed a gate (a turn of only `go` or `next`), person
said (a correction), failed, refused, sandbox refused, read deckhand's source, went looking (a
context run twice in one turn), retried.

Add `--new` to print only what no earlier run printed. Use `--session ID --around PATTERN` to read
what surrounds a match, and `--match` and `--since` to narrow rather than read more.

Then the wait on the queue:

```bash
uv run .claude/skills/lookout/scripts/time_study.py --since 14
```

It prints, per question kind, the count, median and 90th percentile of the wait, how many answers
left no record, and questions shown and never answered.

## 3. Decide what is a finding

Confirm before writing anything down. Open the module a refusal names and check the rule behaves
that way. A finding names the module or skill at fault, says what it cost the person live, and
proposes the fix. "A session seemed confused" is not one. Weigh by hand work, not by oddness.

## 4. Record it

Keep candidates in your own Claude project memory for this repository, one file per release, never
in the repository and never with a client name. Group by cost: correctness, then speed, then
wording. Tag each with its root cause from `references/bug-classes.md`. Before proposing a fix,
count how often that class has been patched there. On the third patch to one mechanism, propose
removing or redesigning it.

## 5. Ship when ripe

The list is ripe when each correctness finding would cost a hand fix again tomorrow, or it has run
past about eight items. A bigger batch makes a better design, because several findings often
collapse into one change. Then read `references/shipping.md`.

Suggest the next step and stop. If a pass finds nothing, say so in one line.
