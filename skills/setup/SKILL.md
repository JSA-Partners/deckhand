---
name: setup
description: "Fit a Linear team to the story process, name its repositories and clones on this machine, set the slot cap, and open the engine and captain tabs."
disable-model-invocation: true
allowed-tools: Bash(deckhand *) AskUserQuestion Read Grep Glob Write
---

# Setup

!`deckhand setup context`

Above: what setup found for the team in config and what it would change, or what setup needs.
Without a team, ask the person for its key: the prefix of their Linear team's issue ids.
When it names a missing credentials file, tell the person which file and stop; it holds a secret,
so they write it themselves, owner-only, and never paste it here.

Then settle, asking each in a dialog:

- Each repository the team works in, with a short label: `--repository LABEL=owner/name`. The label
  becomes a Linear label in the Repository group.
- Where each one is cloned on this machine: `--clone LABEL=PATH`, an existing directory.
- How many hands may run at once: `--slot-cap N`, a positive number. Each hand is a Claude Code
  session; start low.

Run `deckhand setup context --team-key KEY --repository LABEL=owner/name` with every flag settled
and show the person the planned changes and the files it would write.

For each clone the context names as missing a policy, read the repository's README, CI workflows,
task runner files and CLAUDE.md for the commands it runs to lint and test. Ask the person to
confirm them, whether the repository has interface or design work of any kind (`design`), and which
hosts its tests reach (`sandbox_domains`). Write the facts as JSON, with `checks`,
`sensitive_paths`, `sandbox_domains` and `design`, only in the folder the context names for policy
facts, and pass `--policy LABEL=FILE` on the next run. Setup opens a pull request with the policy;
tell the person stories start once they merge it.

The context also names the tool that draws the person's status line and how setup would add the
captain's one-line segment to it. Ask whether they want it, with what it would change; on Yes in a
dialog run `deckhand setup apply --statusline`. It backs up each file first, and a rerun changes
nothing. `deckhand setup apply --statusline-remove` puts every file back as it was. When managed
settings block the status line, say so and leave it.

Last, run `deckhand setup apply --team-key KEY --repository LABEL=owner/name` with every settled
flag, once, never earlier. Ask for a Yes in a dialog first unless the last context printed
`apply changes nothing; it only opens tabs`. Only apply opens the engine and captain tabs. Say what
setup did and give each line apply left to copy. This session is done.
