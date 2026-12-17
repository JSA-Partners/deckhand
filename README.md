# deckhand

[![Version](https://img.shields.io/github/v/release/JSA-Partners/deckhand?label=version)](https://github.com/JSA-Partners/deckhand/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/JSA-Partners/deckhand/ci.yaml?branch=main)](https://github.com/JSA-Partners/deckhand/actions/workflows/ci.yaml)
[![License](https://img.shields.io/github/license/JSA-Partners/deckhand)](LICENSE)

A feature process for Claude Code: you plan and review, background sessions build, kept in Linear.

deckhand is a [Claude Code](https://code.claude.com/) plugin that runs on
[superpowers](https://github.com/obra/superpowers) and [impeccable](https://impeccable.style).
superpowers does the brainstorming, planning, and implementation, and impeccable the design of
anything a person sees. deckhand adds the process around them: a feature planned in conversation,
background sessions that build its stories in parallel, and a pull request that merges only at a
commit you have signed off.

## Table of Contents

- [Background](#background)
- [Install](#install)
- [Usage](#usage)
- [How it is built](#how-it-is-built)
- [Contributing](#contributing)
- [License](#license)

## Background

A feature is one Linear project, sized for a week or two. A story is one Linear issue inside it, and
one pull request. You talk to one Claude Code session, the captain. Each story is built by a hand, a
background session in its own worktree. The engine, a program in its own terminal tab, starts and
stops the hands.

```mermaid
flowchart TB
    subgraph Plan
        direction LR
        Conversation --> Stories
        Stories --> Approval
    end

    subgraph Ship
        direction LR
        Build --> Review
        Review --> SignOff["Sign-off"]
        SignOff --> Merge
    end

    Plan --> Ship
```

| Step | Claude | You |
| --- | --- | --- |
| Conversation | Reads the code and says what it would build and leave out | Talk it through |
| Stories | Splits the feature into stories and drafts each one | Change what you disagree with |
| Approval | Reviews the plan and shows it on one screen | Approve it |
| Build | Plans each story and builds it with tests | Answer a hand's question, if it has one |
| Review | Reviews the branch and fixes what it finds | Decide if it would leave a serious finding, or change what you approved |
| Sign-off | Shows what changed, the checks, and what the review settled | Read the diff in tuicr, then sign off |
| Merge | Merges the commit you signed and does the follow-up it can | Do the follow-up it cannot |

Approval and sign-off are the two gates. A new commit after sign-off needs another one.

## Install

### Dependencies

- [Claude Code](https://code.claude.com/) 2.1.345 or newer, with
  [superpowers](https://github.com/obra/superpowers) and [impeccable](https://impeccable.style)
- [uv](https://docs.astral.sh/uv/), git, and [`gh`](https://cli.github.com/), authenticated
- A paid Linear workspace, with its GitHub integration installed for each repository
- Squash merging allowed on each repository
- [tuicr](https://github.com/agavra/tuicr), for reading the diff at sign-off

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

### Credentials

Create a Linear OAuth app with client credentials, and a personal API key. Save both in
`~/.config/deckhand/`, then run `chmod 600` on each file:

- `linear-app.json`: `{"client_id": "...", "client_secret": "..."}`, for what the hands write
- `linear-personal.key`: the personal API key on one line, for your own decisions

### Setup

Run `/deckhand:setup` in a Claude Code session. It asks for your Linear team, your repositories, and
how many hands may run at once, and shows each change before making it. Then it opens the engine and
the captain in new tabs, or gives you the lines to run.

In each repository, it opens a pull request that adds `.claude/deckhand.toml`, which names the checks
to run. Every key is explained in the file. Stories start once you merge it.

### Updating

```bash
claude plugin update deckhand@jsapartners
```

Then restart every running Claude Code session and the engine, because each keeps the version it
started with. Press `q` in the engine's tab to stop it.

### Upgrading from 5.x

6.0 keeps stories in Linear instead of GitHub issues, and does not migrate them. Finish or park 5.x
stories first, or pin 5.1.2 until they are done:

```bash
claude plugin marketplace remove jsapartners
claude plugin marketplace add JSA-Partners/deckhand#v5.1.2
claude plugin install deckhand@jsapartners
```

## Usage

These are slash commands, typed in a Claude Code session.

| Command | What it does |
| --- | --- |
| `/deckhand:setup` | Connects a Linear team and its repositories, and opens the engine and the captain |
| `/deckhand:captain` | Opens the captain, if you closed it |
| `/deckhand:feature` | Plans a feature with you, or parks an idea for later |
| `/deckhand:signoff REF` | Walks you through the sign-off of story REF |
| `/deckhand:commit` | Writes a conventional commit for the staged changes |
| `/deckhand:document` | Records what a branch taught in `docs/claude/` |

Run setup once per machine, and again when a repository joins.

### Your first feature

In the captain's chat, type `/deckhand:feature` and say what you want built. The captain reads the
code, says what it would do and why, and you talk until the plan is right. Once you approve it, the
engine starts a hand for each story that is ready, up to the limit you set.

You can leave it there. The engine's tab shows every story and rings its bell when something needs
you, and the captain brings you one item at a time. If the build turns up a story the plan missed,
the captain adds it and tells you why.

### Sign-off

Comment on any line in tuicr. The hand makes the change or answers in the captain's chat, with the
code beside its answer, and you can reply as often as you like. When you sign off, the hand merges
that commit.

### What a hand can reach

Hands run in Claude Code's sandbox. A hand cannot read your credentials or most of your home folder,
and it pushes only through deckhand. There is one gap: deckhand runs a story's tests outside the
sandbox, with its own access.

### Personal settings

Setup writes `~/.config/deckhand/config.toml`. These keys are yours to add, above the first table:

| Key | What it does |
| --- | --- |
| `open_tabs` | `false` stops deckhand from opening terminal tabs |
| `sandbox_read` | Paths in your home folder a hand may also read, such as a toolchain |
| `sandbox_write` | Paths a hand may also write |
| `operator` | Your short name, when several people share the Linear team |

## How it is built

deckhand is largely written by Claude Code. Every design is worked out with a human in a brainstorm
and a plan, and every change is reviewed before it merges. It runs daily on real product work, and
what trips it up there becomes the next release.

## Contributing

Questions and bug reports go in [issues](https://github.com/JSA-Partners/deckhand/issues), and pull
requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup and the
commit rules.

## License

[MIT](LICENSE). Built by [JSA+Partners](https://jsapartners.co).
