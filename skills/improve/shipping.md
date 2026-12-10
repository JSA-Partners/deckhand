# Shipping a batch of findings

Read this when the candidates list is ripe. The work happens in the source clone that
`deckhand improve context --ship` names, on a branch; `main` takes no commits. That clone's
`CLAUDE.md` holds the commit, size and release rules, so this file does not repeat them.

## The rhythm

1. Brainstorm with `superpowers:brainstorming`, naming the findings by number. Several usually
   collapse into one change here, which is the point of batching.
2. Design and plan with `superpowers:writing-plans`, both in the session scratchpad, never inside
   the repository.
3. Execute with `superpowers:executing-plans`, one commit per task.
4. Open a pull request with a conventional title under 72 characters. The squash merge makes it the
   commit on `main`, and release-please reads it.
5. The maintainer merges the pull request, then the release pull request release-please keeps open.
   Merging and installing the new version are the person's.

## What bites

- The suite is long, and pre-commit runs it. Give commits and full test runs a long timeout and run
  them in the foreground.
- pre-commit stashes unstaged edits, so an edit made while it runs is lost. Make none.
- A pathspec commit takes the whole file, so another session's uncommitted edit in it is swept in.
  Run `git status` before the first task.
- A new file needs `git add` before a pathspec commit will take it.
- When the formatter rewrites files, the commit fails. Run the same commit again.
- A new command or skill must be added to the registries the tests enumerate. The failures are
  clear but arrive after the code is written.

## After the release

Findings the release cleared may have left damage: a story closed that should not have been, a
record a hand wrote by hand. Repair those once the new version is installed, and verify each. Drop
the findings the release closed. Once the new version runs, new findings go to a list named for it,
and the old list shows as an older list until it is empty.
