# deckhand

## Tech Stack

- Python package: `deckhand/`, standard library only, behind `bin/deckhand`, a uv script entry
  point that runs `deckhand/cli.py`
- `cli.py` dispatches `<command> context|apply` to the registry, prints a `Refusal`, a Linear error
  or a git error on stderr at exit 1, and never prints the text of an unexpected exception;
  `step.py` the registry, `Refusal`, and the shared TOML read
- `steps/` one module per command, each registered by name: setup, the feature and its planning
  (`feature`, `plan`, `stories`, `decide`, `hook`), and the build (`build`, `model`, `implplan`,
  `review` and `feature-review`, `settle`, `checks`, `signoff`, `merge` and `after`), `upgrade`,
  which prints the move from 5.x and the 5.x work a clone still holds for the `next` skill to
  explain, a hand's planning work (`spike`, `draft`), its questions (`ask`) and its messages
  (`mail`), and the person's fleet (`hand` lists the fleet and asks the engine for a spike,
  `captain` prints the brief, the top item and whether the engine runs from the snapshot alone, the
  status line segment and the board, `engine` says whether the engine runs and how to start it, and
  runs it with its screen, `watch` rings a session's doorbell and beats the captain's watcher);
  `commit` and `document` only report
- The core modules beside them hold the rules the steps share and never print: features and their
  phases, decisions and their pending answers, versions of held records, tiers, implementation plans
  and their checks, review rounds and their stops, lenses, checks, the change summary and its lines
  to check, tuicr and the sign-off; `screens.py` the lines of the change summary, the evidence and
  the folded findings, cleaned of escape codes; `reminder.py` the sign-off reminder said in chat
  before tuicr; `seen.py` the head and lines of a reminder the person answered, so the next one shows
  only what changed; `bypass.py` a story that changes `admin_merge`, named at its sign-off; `clipboard.py` copying a line for the person, proved by reading it back;
  `terminal.py` opening a line in a new tab of the person's terminal, else copying it, the tuicr
  line the engine opens or copies, and the one-time kitty command setup prints; `talk.py` the
  person's tuicr comments, each sent to the hand once as an item it answers in plain words or
  changes, and those answers shown to the person; `places.py` a
  finding's file as its repository and path; `groups.py` the findings that share one fix and the
  head of each; `review_facts.py` the review context's stops and lines; `settle.py` the agent's
  settle of P2 and P3 findings and its shape; `texts.py` the reviewed plan texts kept for the next
  round's diff; `review_gaps.py` the review's gaps, worded for the hand or the person, and the
  shared outcome of the feature review they are read from, and `approval.py` the feature's approval
  screen and its gaps; `queue.py` the person's ranked items, `clone_items.py` its items
  about a clone, `rows.py` the snapshot's story rows, `fleet.py` the Claude Code sessions and
  their slots, `startable.py` which stories a hand may start and when one is due, `claims.py` who
  owns a story, `asks.py` a hand's questions and wakes, `wakes.py` the text of the messages a hand
  is sent, `gaps.py` permission gaps and sandbox refusals, `spikes.py` spike questions and
  answers, `order.py` the build order, `answers.py` the dialog answers the hook stores, `inputs.py`
  the files a hand may hand in;
  `stage.py` where each story is in the build and its review round, `reading.py` the full read the
  engine makes, `spec.py` what the person approved for a story and how a hand's context fits its
  injection, `status.py` the snapshot kept in deckhand's local SQLite file, `standing.py` how the
  snapshot and the fleet sort into needs you, working, stopped, queued, team and done today,
  `brief.py` the brief and the status line segment, `board.py` the board's sections and rows,
  `chores.py` the after-merge chores of a merged story and their answers, `merged.py` a merge GitHub
  reports, recorded and read as finished while Linear lags, `stalls.py` a hand that stopped before
  its work was done; `watch.py` when a session's watcher rings and when the captain's has gone
  silent
- The engine: `reconcile.py` turns the fleet, the local rows and the last Linear read into the
  actions of `actions.py` and writes nothing, `idle.py` which live hands sit idle past their turn,
  `turns.py` a hand's turn rules, which finished hands and answered spikes stop, answers posted as
  wakes, a change its hand ended at the same head, nudges, sibling sync, and which spikes launch or
  restart, `behind.py` which story's sync waits behind the person's review and whether main conflicts,
  `acts.py` carries one action out and builds every hand's launch, `starts.py` a hand that
  keeps failing to start and its needs-you item, `worker.py` runs them in order on one thread,
  `poller.py` reads the fleet and Linear on their own threads, `linker.py` the Linear read the
  engine takes from that thread, `lines.py` the failures the engine shows, `shown.py` the snapshot
  the engine writes and the stories, slots and resuming hands it holds, and `engine.py` is the loop,
  its lock and its heartbeat; `delivery.py` which message goes to which hand and when a hand is
  resumed for it, `mirror.py` what Linear shows a person of an approval, a sign-off, the story
  map and the project status, written by its owner's engine from the shared records and never read;
  `projects.py` a feature's project status, its priority and the order priority gives features
- Several operators: `crew.py` who crews a feature and its join item, `settings.py` the team's
  settings issue and its flags, `reassign.py` a story that changed hands mid-build and the hand it
  stops, `feature_items.py` the items of a feature, by whether the reader plans or only crews it,
  `drafts.py` a story's draft state as every machine reads it, `strays.py` a feature record left
  on a story that moved out of its feature, which its writer's engine writes again on the anchor
- `spec/` the TLA+ model of the lifecycle, its one- and two-story configs, its checker and the
  replay exporter
- `monitors/monitors.json` registers `watch.sh`, the watcher every session runs; in a session that
  is neither captain nor hand it parks rather than exits, since an exit costs a model turn
- The budget and the close: `clock.py` a feature's clock, its budget in weeks and its days,
  `deadline.py` the Cut, Reshape or Keep building item, `cuts.py` what a cut or a reshape does to
  the open stories and the story-cut records, `sections.py` the Shape, Pre-mortem and Facts
  sections and their JSON tail, `timebox.py` a spike's box, `learning.py` the plannable marks,
  queue times and classes of miss, `close.py` the close report, its item and what keeps coming up,
  `dialogs.py` the dialog tables of each decision kind, `wording.py` each dialog's question line
  and chat block, `screen.py` the text a dialog shows, its chat lines above the question, and
  what a long one gives up first, `chat.py` the person's own chat words read from the captain's transcript,
  `unanswered.py` the one refusal of a dialog asked over a typed message nobody answered,
  `later.py` an item answered Later or Back, or whose dialog was dismissed, held until the
  person's next message, `conversation.py` the plan the captain talks through with the person, which
  never rings and is never the next item, and whether it waits on their words, `hand_pins.py` the decisions a hand raises (its box, a prompt, a stalled spike), `timing.py` the
  queue time recorded for each answer, `effects.py` what an answer writes and the notes it leaves
- `improve` reads recent transcripts in `transcripts.py`, their signals in `evidence.py`, deckhand's own
  state and the wait on the queue in `pulse.py`, and keeps the findings in `candidates.py`
- `frame.py` lays the board out to a width and `tui.py` draws it full screen, row by row in plain
  escape codes; `statusline.py` installs and removes the captain's segment in the person's status
  line, with a backup, and writes the `deckhand` launcher in deckhand's config directory; `hosts.py`
  what each status line tool needs, the words setup says of it, and the launcher scripts
- `linear/` every Linear call: the GraphQL client and its errors, the meter that reads its budget
  headers, the app token, every query, what setup reads and plans for a team, and a client for the
  app or the person; `budget.py` the Linear budget each role's meter keeps in the local state
- `store/` the issue store: the `Store` protocol with Linear UUIDs for ids, the in-memory fake the
  tests use, and the store backed by Linear; `shared.py` which record kinds are shared and the
  snapshot a record travels in, `snapshots.py` building and sending one, `cache.py` the snapshots
  read and the outbox of writes Linear has not taken; `local.py` the machine's records in deckhand's
  local SQLite file, `state.py` its message, hand and engine rows; `nodes.py` the shape of a
  Linear node, `attachments.py` an issue's attachments in a read, `canceled.py` a team's canceled
  state, `statuses.py` the workspace's project status of each type; `ops.py` the idempotent
  ensure operations over any store, with deterministic ids
- `git.py` every git call, `process.py` the environment each program runs with and which PATH
  entries are trusted, which environment names are secret and where the SSH agent's socket is kept,
  and `gh.py` every `gh` call, each behind an injected runner; `policy.py` a repository's
  `.claude/deckhand.toml` and `policyfile.py` the file setup renders and proposes in a pull request;
  `commands.py` every policy command and its environment, `running.py` a story's one live checks
  or model run, ended when its session stops or a newer run begins, `models.py` a tier 3 model, its check and
  its skeleton, `proof.py` what checks run for a story and the model files a skeleton commits,
  `contracts.py` the other side of a repository boundary, `invariants.py` the lifecycle invariants
  that tests and replays assert;
  `config.py` and `credentials.py` what stays on one person's machine; `launch.py` the sandboxed
  settings a hand or the captain runs under, and `sandbox.py` the paths in them a hand may read or
  write; `upgrade.py` the 5.x work a clone still holds, the first run of this machine and the newer
  version an engine is told of; `skills/next/SKILL.md` is the one 5.x people still type, and it only
  explains
- Skills: `skills/<name>/SKILL.md` with YAML frontmatter: a hand's (story, spike, draft) and the
  person's (setup, captain, feature, signoff, commit, document); review lenses in
  `skills/story/lenses/`, a project's own in its `.claude/deckhand/lenses/`; agents
  `agents/<name>.md`
- `README.md` the process; `skills/document/reference.md` the shape of `docs/claude/` files

## Purpose

- The glue between superpowers, impeccable and Linear, where the story process lives
- Never reimplements a superpowers or impeccable skill; never encodes language or framework facts

## Development Workflow

```bash
uv sync
uv run pre-commit install
uv run pytest
uv run ruff check .
claude plugin validate .
claude --plugin-dir .        # then /reload-plugins after edits
```

## Code Style

- If a step can be computed, it is a `deckhand` command; the model does only what remains
- `context` prints what the model needs and never fails; `apply` validates everything, then writes,
  and a `Refusal` names the failed rule on stderr at exit 1 before any write
- Agents hand deckhand JSON in the shape its context prints; markdown is for people
- Every question deckhand builds fits the dialog: one question line of at most 80 characters, a
  header chip, two to four options, the recommended one first when there is one
- Python: `from __future__ import annotations`, type hints on public functions, no module over 400
  lines
- Tests: one module per module under test, fakes for Linear, git and `gh` passed in, `acme/widgets`
  in the fixtures; an apply asserts the exact recorded calls, a refusal asserts no write
- Skills: short bodies, judgment over directive stacks, no capitalized emphasis, one injection line,
  each under its own word limit, every named command written so it parses;
  `tests/test_skills.py` enforces the shape
- Severity P1, P2, P3; a clean result is `Nothing found.`
- kebab-case file names; no em dashes or en dashes in prose
- Commit messages: subject under 72, body as paragraphs on their own lines, no trailers of any
  kind, ever; `.gitlint` enforces the rest, at commit-msg only, so never commit with `--no-verify`

## Releases

Nothing is committed to `main`. Every change is a branch and a pull request, squash merged, so the
pull request title becomes the commit subject and is a conventional subject under 72 characters. A
change to this repository is not a deckhand story; its design and plan stay in the scratchpad.

The release is the `chore(release): X.Y.Z` pull request that release-please opens and keeps up to
date as work merges. It bumps the version in `pyproject.toml`, `deckhand/__init__.py`,
`.claude-plugin/plugin.json` and `.release-please-manifest.json`, and writes the `CHANGELOG.md`
entry. Merging it creates the tag and the GitHub Release. The number is computed from the
conventional types that landed: `fix` a patch, `feat` a minor, `!` or `BREAKING CHANGE` a major.

`uv.lock` records the project's own version too, and release-please does not bump it, so the release
workflow relocks the open release branch on every push to `main`. CI installs with
`uv sync --frozen`, and a lock behind the version fails `tests/test_cli.py`.

The changelog hides `refactor`, `chore`, `test`, `build`, `style` and `ci`, so a change of one of
those types opens no release on its own and ships with the next one. A refactor of what users
install reaches them when the next fix or feature does.

`tests/test_cli.py` fails when the version strings disagree.

## Common Mistakes

- Do not fetch context by instruction when `deckhand` can inject it
- A story's status is never written by deckhand; Linear moves a story from the pull request: draft
  to In Progress, ready to In Review, merged to Done. A feature's project status is the one deckhand
  writes, only forward and once per step, so a status the person sets by hand stays theirs
- Approval, sign-off and the answer to anything a hand raises for the person come from a recorded
  dialog answer in the person's session, never from anything else; planning is settled in chat, and
  the captain saves it
- A finding is the person's only when a P1 would be declined or a story's fix would change the
  approved Contract; the agent settles the rest, and approval covers what a feature review changed
- A hand never asks. It tells the captain with `ask --say` of work outside its plan, and records a
  question with `ask` only for a choice inside its story, then stops until its message arrives
- A hand is a background session per story, draft or spike, under settings that hold no
  credential; every write it causes goes through `deckhand`, and a raw write fails
- Sessions never message each other: a row in deckhand's local SQLite file is the message, and a
  session's watcher, a plugin monitor, is only the doorbell
- Only the engine starts, resumes or stops a hand; a waiting hand frees its slot, a planning hand
  holds one
- Only the engine writes the snapshot, for the captain, the status line and the board, and nothing
  decides from it
- A hand does the after-merge chores it can; only the rest reach the person's queue
- `.claude/` is Claude Code's: a hand may edit `.claude/deckhand.toml` and
  `.claude/deckhand/lenses/`, and the instruction files in its branch (CLAUDE.md, CLAUDE.local.md,
  AGENTS.md, `.claude/rules/`, `.claude/output-styles/`), each of which sign-off names on its
  what-to-check screen; every other `.claude/` change becomes a queue item through
  `ask apply --edit`
- A hand reads nothing in home but what `launch.py` reopens, a credential never reaches its
  environment, and only deckhand's own push uses the SSH agent; a decision's `via` in a plain
  session is what the session reported, never proof
- `checks apply` runs a hand's tests and check commands with deckhand's access, a gap the README
  names
- Records a teammate reads live in Linear as typed snapshot attachments, one writer each, and the
  rest live in deckhand's local SQLite file; documents hold only text a person reads, plus the
  JSON tail a section keeps in a `deckhand` fenced block
- Never parse prose to decide; read typed records, and print prose only for people
- Every skill calls the bare `deckhand`, its injection line included, which the plugin puts on
  the path, so each call matches the sandbox's exempt `deckhand *` pattern; a piped, redirected or
  prefixed call, or one chained with another program, runs sandboxed and fails, so a hand's Bash
  hook denies one, and hooks keep the full plugin path
- Never print a credential or the text of an unexpected exception; a `Refusal` rule carries no
  secret
- Do not hardcode organization, team, or repository values in code or tests; only the plugin
  manifests and the install commands carry them
- The build happens in the story's worktree; a branch is never checked out by hand, and the clone
  stays on main
- Review rounds are computed from records: never rerun on an unchanged target, scope a revision to
  the story's own change, review every head that merges at that head, and count toward the cap only
  rounds that left a P1 open; the cap is the person's
- The captain is denied, never prompted, for anything outside its allowlist; planning reads
  `origin`, never the clone's own checkout
- tuicr is never watched: the person says when it is done, and its comments are read then
- Findings are ordered by confidence and never deleted; a doubtful one is folded, the agent
  settles what is not the person's
- Sign-off, the change summary and the checks are pinned to one head; merging is pinned to
  the signed head, never auto-merge, and a moved head, a merge conflict, or any check GitHub
  reports as failed on the pull request, required or not, voids the sign-off; a check named in
  the repository's `ignored_checks` is left out
- `admin_merge` adds GitHub's admin bypass to the same pinned merge. The bypass skips every rule, so
  right before it deckhand reads the key and the rules from GitHub, the checks on the signed head
  and the sign-off again, and a failed read or a required check that is missing stops the merge
- Several agents may share one checkout's index: commit with an explicit pathspec
  (`git commit -- <files>`), never `git add -A`, `git commit -a`, or a bare `git stash`, and let
  only the orchestrator commit. pre-commit stashes unstaged edits, so run it only when no other
  agent is editing
