---
name: next
description: "For people who used deckhand 5.x and typed /deckhand:next: explain what replaced it in 6.0 and what to do with 5.x work in flight."
disable-model-invocation: true
allowed-tools: Bash(deckhand *)
---

# Next

!`deckhand upgrade context`

Above: what `deckhand upgrade context` printed, the move from deckhand 5.x to 6.0 and any 5.x work
it found in this clone. `/deckhand:next` no longer runs a step.

Relay it to the person in a few short lines, naming any clone and worktrees it listed. Do not
finish, park or remove that work yourself; it is theirs to settle on 5.1.2. Then suggest
`/deckhand:setup` to start with 6.0, and stop.
