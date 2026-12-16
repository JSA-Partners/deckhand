# deckhand

[![Version](https://img.shields.io/github/v/release/JSA-Partners/deckhand?label=version)](https://github.com/JSA-Partners/deckhand/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/JSA-Partners/deckhand/ci.yaml?branch=main)](https://github.com/JSA-Partners/deckhand/actions/workflows/ci.yaml)
[![License](https://img.shields.io/github/license/JSA-Partners/deckhand)](LICENSE)

A feature process for Claude Code: you plan and review, background sessions build, kept in Linear.

deckhand is a [Claude Code](https://code.claude.com/) plugin that runs on
[superpowers](https://github.com/obra/superpowers) and [impeccable](https://impeccable.style).
superpowers does the brainstorming, planning, and implementation, and impeccable the design of
anything a person sees. deckhand adds the process around them: a feature planned with you a screen
at a time, a hand per story that builds in the background, and one captain that brings you what
needs you, one item at a time.

## Table of Contents

- [Background](#background)
- [Install](#install)
- [Usage](#usage)
- [How it is built](#how-it-is-built)
- [Contributing](#contributing)
- [License](#license)

## Background

A feature is one Linear project and one release, planned for a week and never more than two. A story
is one Linear issue inside it, built by a hand: a background Claude Code session in the story's
worktree. Linear moves each story from its pull request; deckhand moves only the feature's project status.

```mermaid
flowchart TB
    subgraph Plan
        direction LR
        Frame --> StoryMap["Story map"]
        StoryMap --> Approval
    end

    subgraph Build
        direction LR
        Hand --> Review
        Review --> SignOff["Sign-off"]
        SignOff --> Merge
    end

    Plan --> Build
```

| Step | Claude | You, to move it on |
| --- | --- | --- |
| Frame | Shapes the problem with you, then lists the facts it rests on and spikes the unverified ones | Talk it through in chat |
| Story map | Proposes one-line stories with their tiers, state charts, after-merge chores and an answer to each open choice | Discuss what you would change, in your own words |
| Approval | Shows the contract, the examples, the invariants and the story map on one screen, and reviews the stories against each other | Approve or change. A plan changed during the build keeps building, and the stories not yet started wait for your approval again. A story found missing during the build is added without one, and you see it at its sign-off |
| Hand | Writes the implementation plan and builds it with tests | Answer its questions |
| Review | Reviews the plan and the branch in rounds, ordered by confidence | Decide only whether to leave a P1 unfixed, or to change the Contract you approved |
| Sign-off | Shows what changed, the evidence and the riskiest lines with why each matters, then your pass in tuicr, whose comments the hand answers in chat | Answer whether tuicr is done, reply to the hand, then sign off |
| Merge | Merges pinned to the commit you signed, then hands each after-merge chore to the hand once | Answer each chore: Done, Drop with a note, or Make a story |

You talk only to the captain. The engine, in a terminal tab of its own, starts, resumes and stops
every hand up to your slot cap, and carries each of your answers to the hand that waits on it.
While nothing needs you, the captain stays quiet. When something new waits, the engine tab rings
its bell, and the captain asks you the top item in a dialog, which rings the bell again. Every
answer is saved as it is given, so you can stop after any item.

Every feature is searched for after-merge chores, and its release waits while any is open.
After-merge chores run in the development environment; a release or deploy to production is its own
story. A draft you no longer want can be dropped.

Linear shows your plan approval on each story as a link to the Contract document, and your sign-off
on the story as a link to the signed commit. A Story map document in the project holds the story
map for teammates. deckhand writes these and never reads them back. Each command reads Linear fewer
than ten times, except saving the story map, plus at most two reads for the first older feature
with an open chore and one for each further one.

Hands run in Claude Code's sandbox. Claude Code 2.1.345 or later is needed to keep your home
unreadable, to resume a stopped hand with the settings it was launched with, and to have auto mode
check every sandboxed command a hand runs. The captain's Bash hook fails closed, so a command it
cannot read is refused. The captain and the reviewers it runs have no WebFetch or WebSearch, since a
fetched URL could carry planning text out.

- A hand reads nothing in your home outside its worktree, the clone's git folder, the plugin, the
  directories on its PATH and deckhand's state. Everything else in home is denied by default, and
  `sandbox_read` in `config.toml` opens more.
- A hand cannot read credentials (deckhand's config, `gh`, ssh, git), cannot push or write to GitHub
  except through deckhand, cannot forge your answers, cannot write `.git` or Claude Code's settings,
  and runs without MCP tools, messages or notifications. A change it wants to Claude Code's own
  config reaches you as a queue item.
- Model credentials, and any variable ending in `_TOKEN`, `_KEY`, `_SECRET`, `_PASSWORD` or
  `_PASSPHRASE`, never reach a hand's shell.
- WebSearch is off for hands, and WebFetch reaches only the policy's `sandbox.domains`. The sandbox
  opens no Unix sockets.
- The SSH agent is used only by deckhand's own push.
- A hand may change instruction files in its branch (`CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`,
  `.claude/rules/` and `.claude/output-styles/`), and sign-off lists each one to check. It may also
  change the policy file and the project's lenses, which steer checks, network and review once
  merged, and sign-off lists each of those as a `policy file changed:` line on the same screen.
- Every decision is recorded with the role of the session that gave it. In a session that is neither
  captain nor hand, the record's `via` is what that session reported, not proof, so the decision
  rests on trust plus the audit trail.
- One gap is deliberate: `checks apply` runs a hand's tests with deckhand's access. A check a hand
  adds to `.claude/deckhand.toml` runs only after you merge it, since policy is read from origin's
  default branch.

## Install

### Dependencies

- [Claude Code](https://code.claude.com/) with [superpowers](https://github.com/obra/superpowers) and
  [impeccable](https://impeccable.style)
- [uv](https://docs.astral.sh/uv/), git, and [`gh`](https://cli.github.com/), authenticated
- A paid Linear workspace with the GitHub integration installed for each repository
- A Linear OAuth app with client credentials, and your personal API key
- [tuicr](https://github.com/agavra/tuicr), for your pass over the branch at sign-off

deckhand works with Linear and GitHub only.

### Plugins

```bash
claude plugin marketplace add obra/superpowers
claude plugin install superpowers@superpowers-dev
claude plugin marketplace add pbakaus/impeccable
claude plugin install impeccable@impeccable
claude plugin marketplace add JSA-Partners/deckhand
claude plugin install deckhand@jsapartners
```

### Repository policy

`/deckhand:setup` reads each repository and opens a pull request that adds `.claude/deckhand.toml`.
Stories in that repository start after you merge it, because policy is read from origin's default
branch and never from a checkout. The keys:

- `repository_label`: the label the repository carries on the team's board
- `checks`: the commands that lint and test the repository
- `tier_tools`: the commands checks run for a story at that risk tier, keyed `0` to `4`. Tier `4`
  runs for a story the map marks `algorithm`
- `model`: `check` is the model checker. It receives `DECKHAND_MODEL` and `DECKHAND_MODEL_CONFIG`
  (files in a temporary directory), `DECKHAND_REPOSITORY` (a checkout of the repository) and, for
  the runs of one invariant, `DECKHAND_INVARIANT`. `violation` lists the exit codes that mean an
  invariant was violated
- `contract`: optional. `generate` makes the contract tests of a story that crosses to another
  repository, and `test` runs them. On this side both receive `DECKHAND_REPOSITORY`, an empty
  `DECKHAND_CONTRACT_PEER` and `DECKHAND_CONTRACT_PEERS` (the labels of the other sides). The other
  side's `test` receives `DECKHAND_CONTRACT_PEER` (this story's worktree) and
  `DECKHAND_CONTRACT_PEER_LABEL`
- `sensitive_paths`: path globs whose change a review flags
- `extra_lenses`: lenses a review adds at the `plan` or `branch` stage, named from
  `.claude/deckhand/lenses/`
- `design`: whether the repository has design work, which adds the design lens
- `second_signoff`: retired. Setup's `--second-signoff on|off` sets it for the whole team. The key
  still loads and changes nothing
- `ignored_checks`: GitHub check names merge leaves out, for a check that fails by design
- `admin_merge`: off by default. Merges a signed-off story with your admin bypass, for a repository
  whose review rule you cannot meet on your own pull requests. The bypass skips every GitHub rule, so
  deckhand first checks the sign-off, conflicts and every check on the signed head, and a check the
  base branch requires must pass even when `ignored_checks` names it. It does not check that the
  branch is up to date or that review threads are resolved
- `sandbox.domains`: the hosts the tests reach, open to a hand's sandbox

**Proof tiers.** A tier 2 story needs a state chart before code. A tier 3 story needs a model of its
concurrency, with one broken copy per invariant, saved to the story. A tier 4 story, one the map
marks `algorithm`, needs a Lean proof and a property-based test, and your approval covers it.
Deckhand runs the commands the policy names and never chooses a tool. A model is limited to 64 KiB
serialized. The first story of the model's repository in build order is its skeleton. Its worktree
gets the approved model files for the hand to commit, and checks refuse while a model file differs.
A model path must be ASCII, and sign-off waits until checks pass on the current version of every
model the story carries. Tier, model and contract commands run with deckhand's access, like
`checks`, but without secrets or the SSH agent in their environment, because a Lean file or a model
can run code while it is checked. Plain `checks` keep their environment. `contract.test` with an
empty `DECKHAND_CONTRACT_PEER` tests this side alone and must pass on a default branch that holds no
contract yet. When a story crosses to another repository, each operator needs a clone of that
repository in `config.toml`. A repository opts in with the `contract` table on its default branch. A
crossing where either side has none gets no contract test, and approval and sign-off name it, so you
can add a story that sets one up.

Four keys in `~/.config/deckhand/config.toml` are yours alone. `operator` names you in a shared
team, and is described under Several operators. `open_tabs` is described under Opening tabs.
`sandbox_read` lists absolute paths a hand may also read, and `sandbox_write` lists absolute paths
it may also write. Each entry starts with `/` or `~/` and holds no `..` and no control character.
Deckhand refuses a `sandbox_read` entry that opens home itself or a credential folder, or that would
make a clone, a worktree or a `sandbox_write` path unwritable. It refuses a `sandbox_write` entry
that is home itself, that holds or sits inside a credential folder, deckhand's config, state or
plugin, a clone, `~/.gitconfig`, `~/.config/git`, a shell startup file or folder,
`~/.local/share/fish/vendor_conf.d` or `~/Library/LaunchAgents`, or that holds a directory on a
hand's PATH. A `sandbox_write` entry must exist, and must not sit inside another, a clone's
`.worktrees` folder or a system temp folder, where a hand could make it a link.

A PATH program that is a link into another folder under home, such as a toolchain manager's
versions folder, needs that folder in `sandbox_read`. Setup prints a `sandbox_read suggestion:`
line for each such folder a hand cannot read yet, and adds none itself.

### Credentials

Both files live in `~/.config/deckhand/`, readable by you alone (`chmod 600`):

- `linear-app.json`: the app's `client_id` and `client_secret`, for every write a hand causes
- `linear-personal.key`: your personal API key, for your decisions and new features

### Updating

```bash
claude plugin update deckhand@jsapartners
```

Then restart every running Claude Code session, because a session keeps the version it started
with, and the engine too. A running engine stops launching hands and tells you when a newer version
is installed. Run `/deckhand:setup` again when an update changes the captain's settings, since
setup writes them.

### Upgrading from 5.x

6.0 does not migrate. It keeps stories in Linear in place of GitHub issues, and it leaves 5.x data
and worktrees where they are and starts nothing for them. Finish or park 5.x stories first, or pin
5.1.2 until they are done:

```bash
claude plugin marketplace remove jsapartners
claude plugin marketplace add JSA-Partners/deckhand#v5.1.2
claude plugin install deckhand@jsapartners
```

`/deckhand:next` no longer runs a step. It explains the move and names any 5.x worktrees in the
clone. Setup and the engine's first run list the same worktrees. A chore of a story you merged
before deckhand first ran on the machine comes to your queue once, rather than going to a hand.

## Usage

These are slash commands, typed in a Claude Code session in one of your repositories.

| Command | What it does |
| --- | --- |
| `/deckhand:setup` | Fits a Linear team to the process, names its repositories and clones, removes the attachments an older version left on the team, offers the status line, and opens the engine's and the captain's tabs |
| `/deckhand:captain` | Brings you the queue one item at a time, and gives you the command that starts the engine |
| `/deckhand:feature` | Opens, picks or parks a feature, and plans it with you a screen at a time |
| `/deckhand:signoff REF` | Walks you through story REF's sign-off, from the summary screens to tuicr |
| `/deckhand:commit` | Writes a conventional commit for the staged changes |
| `/deckhand:document` | Records what a branch taught in `docs/claude/` |
| `/deckhand:improve` | Finds where deckhand made someone work by hand in recent sessions, and keeps the findings for the next release |

Run setup once per machine, and again when a repository joins. It opens the engine's tab and then
the captain's, or prints their lines when it cannot. The captain's line starts Claude Code under the
captain's own settings, in focus view: your prompt, a line summing up its tool calls, and its reply.
Without a prompt, the captain runs deckhand, reads files, writes in deckhand's own input folders and
asks you. Anything else is denied with a message rather than prompted, and it never messages another
session. It runs the feature and sign-off skills for you when an item needs them. Typed in any other
session, `/deckhand:captain` only opens the captain's tab, once, and prints its line, so you can
quit that session.
Hands run `story`, `spike` and `draft` on their own; you never type those.

When the engine is not running, the captain opens it in a new tab. The engine opens the tuicr line
in a new tab, or puts it on your clipboard, and the captain says which only once the engine has
done it. Setup writes a `deckhand`
launcher in `~/.config/deckhand/` that runs the newest installed version, and the command goes
through it. The engine reads the fleet every five seconds and Linear every minute, and keeps working
while you are away. Its tab shows the board: every story of the feature, full screen, under needs
you, working, stopped, queued, team (the stories a teammate owns) and done today. Press `r` to read
Linear at once. Press `q` to leave: it asks whether to leave the hands running or stop them all.

Each session runs a small watcher, a plugin monitor that prints one line when a row for that
session appears: an item for the captain, or a message for a hand. Sessions never message each
other, so a row is the message and the watcher only rings the doorbell.

The status line follows the captain without asking it anything: one segment, such as `1 needs you`
with the top item's kind, story and wait. On your yes, setup adds it to Claude Code's own, or to
claude-hud, ccstatusline or CCometixLine, and puts it on a second line under any other. It backs up
each file first, and setup can take it out again, removing only what it added.

### Opening tabs

deckhand opens the engine, the captain, tuicr and a hand's session waiting on a permission prompt in
new tabs of the terminal it runs in. In kitty and tmux the focus stays where you are, and a kitty
tab stays open when its command ends, so an error stays readable. Each tab gets the PATH deckhand
runs with. Every line it opens is printed too, so you can run it by hand. Setup says which terminal
it found, and opens no second engine or captain. Where no tab opens, the line goes to your clipboard
instead, except a hand's attach line, which is only printed.

- **tmux and WezTerm.** Nothing to enable. Inside tmux, deckhand opens a tmux window.
- **Ghostty, iTerm2 and Terminal.app.** macOS asks once to let deckhand control the terminal.
  Terminal.app opens a window rather than a tab.
- **kitty.** Remote control is off by default. Setup prints this command and copies it; run it
  once in any shell:

  ```sh
  sh -c 'dir="$HOME/.config/kitty"; if grep -qs "^allow_remote_control" "$dir/kitty.conf"; then echo "kitty.conf already sets allow_remote_control; left as is"; exit 0; fi; umask 077; mkdir -p "$dir" && pw=$(openssl rand -hex 24) && printf "%s\n" "$pw" > "$dir/rc-pass" && chmod 600 "$dir/rc-pass" && printf "\n# deckhand opens tabs\nallow_remote_control password\nlisten_on unix:kitty\nremote_control_password \"%s\" launch\n" "$pw" >> "$dir/kitty.conf"'
  ```

  It writes a random password to `~/.config/kitty/rc-pass`, readable by you alone, and adds
  `allow_remote_control password`, `listen_on unix:kitty` and `remote_control_password "PASSWORD"
  launch` to `kitty.conf`. It changes nothing when `kitty.conf` already sets
  `allow_remote_control`. Then quit kitty fully and reopen it. The password lets a program open a
  tab and nothing else; any other request makes kitty ask you. Any program running as you can read
  the file, so any such program can open a kitty tab running any command. deckhand never reads
  the password and never edits a terminal's config.

To turn it off, set `open_tabs = false` in `~/.config/deckhand/config.toml`.

### The budget and the deadline

A feature's clock starts when the feature is made. It has one week, or two when you say so in chat.
The brief and the board show each open feature as `day N of M`, in calendar days, and a released
feature shows no deadline. Linear's target date is set from the budget for teammates to see and is
never read back. Once half of one week has passed with a feature still in planning, the captain of
each crew member tells you once.

When a feature passes its budget with stories still open, the crew is asked: Cut or
Reshape. A feature stopped before its deadline also gets Keep building.

- **Cut.** Every open story leaves the project, its hand stops, and its draft pull request is
  closed. A story-cut record keeps what was missed and why.
- **Reshape.** The open stories move to a new parked feature named `NAME (reshaped)`, planned again
  when you pick it.
- **Keep building.** Nothing changes.

After a cut or reshape, a feature left with no story in it is retired and drops out of every read.
Its documents stay.

### Shape, Pre-mortem and Facts

Shape, Pre-mortem and Facts are three of the feature's planning sections. Approval waits while a
Pre-mortem item is open or a fact is unverified without an answered spike. Shape holds the rough
flow, the risky unknowns, what is ruled out and one rejected alternative. Pre-mortem lists the ways
the feature fails and what closes each. Facts lists every fact the plan rests on, with how it was
verified or the spike that answers it. Each section is saved as JSON in a `deckhand` fenced block at
the end of its document, and the text above the block is what a person reads. A section drafted for
you is marked drafted until you approve it, and the owner's engine retries a mark that did not land.

A spike runs in a box of minutes, 120 by default. When it runs past the box, you are asked:
Another box or Stop it. A fact resting on a stopped spike reads unverified.

A choice about customer data is yours. The captain asks it in chat and saves what you say, and
approval waits until you have answered and asks you to confirm the answer is yours.

### What a feature teaches

A settled branch finding is also marked plannable or not, meaning the planning could
have caught it. When a feature is released and every chore is settled, every crew member gets a
close item. It says the feature is ready to release and names who does the production release. It
links one close report document: stories planned, discovered, cut and reshaped, the days used up
to the last merge or cut against the budget, the classes of miss, and the queue time of the items
answered on the owner's machine, since the owner's engine writes the report. A class of miss seen
in two features is said once in chat, with how many features it was seen in. Ask for a check on it,
or ignore it.

### Parking a feature

`/deckhand:feature` can park a new idea at once while another feature is open. A
parked feature is listed in Linear's own order for projects, so dragging it in Linear reorders the
parked list.

### Several operators

Several people can run deckhand on one Linear team. Each runs setup, a captain and an engine on
their own machine.

- **Owner.** The owner of a feature is its project lead in Linear. Opening or picking a feature sets
  the lead to you. A feature with no lead belongs to whoever recorded its approval, and a feature
  with neither has no owner, so every operator is offered its planning.
- **Crew.** The crew is the owner plus every operator who answered `Join FEATURE?`. A building
  feature you do not crew, with an unassigned story ready to start, puts that item in your queue.
  `Not now` quiets it until the feature's approval changes. Only a crew member starts its stories.
- **What each reaches.** Planning items, such as sections, drafts, spikes and findings, reach the
  owner only. Approval and re-approval reach every crew member, and any of them may answer; the
  approval names who gave it. While a feature is planned, its owner is its whole
  crew. An operator outside the crew sees `waiting on NAME`. A story assigned to an operator
  belongs to that operator's engine, whatever the crew.
- **Team settings.** One canceled issue named `deckhand team settings` holds the number of features
  in progress (1 to 9, default 1) and whether a second sign-off is required (default off). Setup
  writes it with `--features-in-progress N` and `--second-signoff on|off`. Until it is written, the
  defaults apply and the brief says to run setup. Picking a feature is refused at the limit. More
  open features than the limit only makes a note, and the engine then loads the features you crew
  and names the rest. `second_signoff` in `.claude/deckhand.toml` is read for nothing.
- **Shared and local.** Decisions, the story map, tiers and state charts, implementation plans,
  claims, drafts, approvals, the outcome of the feature review, sign-offs, voids and after-merge
  chores are shared records. Each operator writes one snapshot attachment per issue, titled
  `deckhand records (NAME)`, and every reader takes the highest version of each record across
  them. Everything else stays in one machine's SQLite file: hand starts, wakes, questions, review
  rounds and findings, checks and spikes. The machine that runs the feature review shares what its
  rounds hold, so every crew member's machine reads the same approval gaps.
  The approval and sign-off links and the Story map document are shown and never read.
- **The creator check.** A reader drops a snapshot whose `writer` is not the attachment's creator in
  Linear, so one operator cannot pass a snapshot off as another's. The check has a limit. Anyone
  with write access to the workspace can still edit or delete an attachment in Linear, and deckhand
  does not detect that.
- **Writes Linear does not take.** The record stays queued on your machine, deckhand prints a line
  that Linear did not take it yet, and the engine sends it later with the same token, so a retry
  never duplicates. One issue Linear keeps refusing holds the queue back for a while.
- **Session names.** Set `operator` in `config.toml` to a lowercase slug of at most 32 characters,
  and sessions are named `OPERATOR.captain`, `OPERATOR.hand-REF` and `OPERATOR.spike-KEY`. Each
  engine sees only its own. After you set it, relaunch the captain under its new name with the line
  setup prints. Hands started before keep their old names until they finish. Two engines on one
  machine each need their own `DECKHAND_CONFIG_DIR` and `DECKHAND_STATE_DIR`, an `operator` and a
  clone.
- **A story reassigned mid-build.** When someone else becomes a story's assignee, the engine of the
  operator who held it stops its hand and keeps the worktree. The new assignee's engine starts a
  fresh hand on the previous branch. Sign-off and the implementation plan count only from the
  current assignee, so the new owner plans and signs again.

## How it is built

deckhand is largely written by Claude Code. Every design is worked out with a human in a brainstorm
and a plan, and every change is read by hand before it is committed. It runs daily on real product
work, and what trips it up there becomes the next release.

## Contributing

Questions and bug reports go in [issues](https://github.com/JSA-Partners/deckhand/issues), and pull
requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup and the
commit rules.

## License

[MIT](LICENSE). Built by [JSA+Partners](https://jsapartners.co).
