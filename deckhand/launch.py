from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from deckhand import git, process
from deckhand.config import LocalConfig
from deckhand.policy import Policy
from deckhand.sandbox import (
    CLAUDE_DENIED,
    DENIED_READS,
    Protected,
    check_sandbox_read,
    claude_dir,
    forms,
    plugin_root,
    readable,
    refuse_path_writes,
    refuse_plugin_in_reach,
    writable_in_home,
)
from deckhand.step import Refusal

HAND_EXEMPT = ["deckhand *", "gh pr view *", "gh pr diff *", "gh pr checks *"]
CAPTAIN_EXEMPT = ["deckhand *"]
NO_DIALOG = ["AskUserQuestion", "SendMessage", "ListAgents", "PushNotification", "mcp__*"]
CAPTAIN_ALLOW = ["Bash(deckhand *)", "Read", "Grep", "Glob", "Agent", "AskUserQuestion"]
CAPTAIN_ALLOW += ["Skill(deckhand:feature)", "Skill(deckhand:signoff)", "Skill(superpowers:*)", "Skill(impeccable:*)"]
# A fetched URL can carry planning text out, so the captain and its reviewers read local sources only.
CAPTAIN_DENY = ["SendMessage", "PushNotification", "NotebookEdit", "mcp__*", "WebFetch", "WebSearch"]
INPUT = "deckhand-input"
TRANSCRIPTS = "/**/*.jsonl"
CAPTAIN_SETTINGS = "captain-settings.json"
CLAUDE_CONFIG = (
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/skills/**",
    ".claude/agents/**",
    ".claude/commands/**",
    ".claude/hooks/**",
    ".claude/workflows/**",
    ".claude/scheduled_tasks.json",
    ".mcp.json",
)
PASSED_DIRS = ("DECKHAND_CONFIG_DIR", "DECKHAND_STATE_DIR")
SECRET_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "LINEAR_API_KEY")
STORY, DRAFT, SPIKE = "story", "draft", "spike"
PROMPTS = {STORY: "/deckhand:story {}", DRAFT: "/deckhand:draft {}", SPIKE: "/deckhand:spike {}"}
BACKGROUNDED = re.compile(r"^backgrounded \u00b7 (\w+)", re.MULTILINE)
COPY = re.compile(r"started a copy as (\w+)")
UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


# A sandboxed shell's $TMPDIR points here, so a hand writes its input files under it.
def sandbox_tmp() -> list[Path]:
    return forms(Path(f"/tmp/claude-{os.getuid()}"))


def input_roots(temp: Path | None = None) -> list[Path]:
    return forms(temp or Path(tempfile.gettempdir()), *sandbox_tmp())


def hand_input(ref: str, kind: str) -> Path:
    return sandbox_tmp()[0] / f"deckhand-{kind}-{UNSAFE.sub('-', ref)}"


def make_hand_input(ref: str, kind: str, fresh: bool = False) -> Path:
    folder = hand_input(ref, kind)
    try:
        if not folder.is_symlink():
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Opened without following a link, so a folder swapped after this cannot redirect the clearing.
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Refusal(f"{folder} is not a plain folder; remove it so the hand can hand in its files there") from None
    try:
        # A new run must never hand in a file the last one left.
        for entry in os.scandir(fd) if fresh else ():
            if not entry.is_dir(follow_symlinks=False):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(entry.name, dir_fd=fd)
    finally:
        os.close(fd)
    return folder


def captain_inputs(temp: Path | None = None) -> list[Path]:
    return forms(*(root / INPUT for root in input_roots(temp)))


def input_folder() -> Path:
    folder = Path(tempfile.gettempdir()) / INPUT
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def protected(config: Path, state: Path) -> Protected:
    home = Path.home() / ".config"
    return Protected(tuple(forms(config, home / "deckhand", home / "gh")), tuple(forms(state)))


# Permission rules need a double slash for an absolute path; one slash anchors at the settings source.
def _rule(tool: str, path: Path, suffix: str = "") -> str:
    return f"{tool}(//{str(path).lstrip('/')}{suffix})"


def _guarded(
    protected: Protected, deny: list[str], deny_write: list[str], env: Iterable[str] = SECRET_ENV
) -> dict[str, Any]:
    secrets = [str(path) for path in protected.secrets]
    claude = claude_dir()
    credentials = forms(*(Path.home() / name for name in DENIED_READS), *(claude / name for name in CLAUDE_DENIED))
    # forms refuses a wildcard, so the transcript pattern is joined to each form of the projects folder.
    projects = forms(claude / "projects")
    permissions_deny = [*deny]
    permissions_deny += [_rule("Read", path, suffix) for path in credentials for suffix in ("", "/**")]
    permissions_deny += [_rule("Read", path, TRANSCRIPTS) for path in projects]
    for path in protected.secrets:
        permissions_deny += [_rule("Read", path, "/**"), _rule("Edit", path, "/**")]
    permissions_deny += [_rule("Edit", path, "/**") for path in protected.state]
    state = [str(path) for path in protected.state]
    return {
        "deny": permissions_deny,
        "filesystem": {
            "denyWrite": secrets + state + deny_write,
            "denyRead": secrets + [str(p) for p in credentials] + [f"{p}{TRANSCRIPTS}" for p in projects],
        },
        "credentials": {
            "files": [{"path": path, "mode": "deny"} for path in secrets],
            "envVars": [{"name": name, "mode": "deny"} for name in env],
        },
    }


def _sandbox(exempt: list[str], filesystem: dict, credentials: dict, auto_allow: bool = True) -> dict[str, Any]:
    return {
        "enabled": True,
        "allowUnsandboxedCommands": False,
        "autoAllowBashIfSandboxed": auto_allow,
        "excludedCommands": exempt,
        "filesystem": filesystem,
        "credentials": credentials,
    }


class BelowFloor(Refusal):
    pass


CLAUDE_FLOOR = (2, 1, 345)
VERSION = re.compile(r"\s*(\d+)\.(\d+)\.(\d+)")


def require_claude(version_output: str) -> None:
    found = VERSION.match(version_output)
    version = tuple(int(part) for part in found.groups()) if found else None
    if version is None or version < CLAUDE_FLOOR:
        shown = ".".join(map(str, version)) if version else next(iter(version_output.strip().splitlines()), "unknown")
        floor = ".".join(map(str, CLAUDE_FLOOR))
        raise BelowFloor(
            f"Claude Code {shown} is older than {floor}, which a hand's sandbox settings are written for; "
            "update Claude Code"
        )


# The claude process needs its model credential; a hand's Bash never does.
def denied_env(environ: Mapping[str, str]) -> list[str]:
    return sorted({*SECRET_ENV, *filter(process.secret, environ)})


def _hand_env(ref: str, roots: list[Path], kind: str, web: list[str], worktree: Path) -> dict[str, str]:
    env = {
        "UV_NO_CACHE": "1",
        "DECKHAND_ROLE": "hand",
        "DECKHAND_HAND_KIND": kind,
        ("DECKHAND_SPIKE" if kind == SPIKE else "DECKHAND_STORY"): ref,
        "DECKHAND_WORKTREE": str(worktree),
    }
    env.update({name: os.environ[name] for name in PASSED_DIRS if os.environ.get(name)})
    env["DECKHAND_WEB"] = " ".join(web)
    env["PATH"] = _hand_path(roots)
    return env


# A sandboxed uv takes the first python on PATH and fails on the unreadable environment it sits in.
def _hand_path(roots: list[Path]) -> str:
    running = [Path(sys.prefix), *([Path(os.environ["VIRTUAL_ENV"])] if os.environ.get("VIRTUAL_ENV") else [])]
    # Compared only, never written to settings, so a wildcard character in the path refuses nothing.
    left = {(root / "bin").resolve() for root in running}
    kept = [entry for entry in git.trusted_path(roots).split(os.pathsep) if entry and Path(entry).resolve() not in left]
    return os.pathsep.join([str(plugin_root() / "bin"), *kept])


# Every refusal a hand's settings apply, run before a launch writes anything.
def check_hand(clone: Path, worktree: Path, local: LocalConfig, protected: Protected) -> None:
    refuse_plugin_in_reach(clone, worktree, local)
    check_sandbox_read(local, protected, [worktree])
    refuse_path_writes(local.sandbox_write, _hand_path(forms(clone) + forms(worktree)))


def hand_settings(
    ref: str,
    clone: Path,
    worktree: Path,
    policy: Policy,
    local: LocalConfig,
    protected: Protected,
    kind: str = STORY,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    check_hand(clone, worktree, local, protected)
    clones = forms(clone)
    worktrees = forms(worktree)
    env = _hand_env(ref, clones + worktrees, kind, policy.sandbox_domains, worktree)
    deny = [*NO_DIALOG, "WebSearch", *([] if policy.sandbox_domains else ["WebFetch"])]
    deny += [_rule("Edit", path / ".git", "/**") for path in clones]
    deny += [_rule("Edit", path / ".git") for path in worktrees]
    deny += [_rule("Edit", path / name) for path in worktrees for name in CLAUDE_CONFIG]
    inputs = captain_inputs()
    reopened = readable(local, env, protected, [worktree])
    writable = [path for path in writable_in_home(local, protected) if path not in reopened]
    # additionalDirectories opens the file tools for writes too, so each reopened path is denied them.
    fresh = [path for path in reopened if path not in protected.state]
    deny += [_rule("Edit", path, "/**") for path in [*inputs, *fresh]]
    unwritable = [str(path / ".git") for path in clones + worktrees] + [str(path) for path in [*inputs, *fresh]]
    # The sandbox reads a path as its whole subtree, so each ** entry is denied as its folder.
    unwritable += [str(path / name.removesuffix("/**")) for path in worktrees for name in CLAUDE_CONFIG]
    denied = denied_env(os.environ if environ is None else environ)
    guarded = _guarded(protected, deny, unwritable, denied)
    filesystem = {"allowWrite": list(local.sandbox_write), "allowRead": [str(path) for path in [*reopened, *writable]]}
    filesystem.update(guarded["filesystem"])
    sandbox = _sandbox(HAND_EXEMPT, filesystem, guarded["credentials"])
    sandbox["network"] = {"allowedDomains": list(policy.sandbox_domains), "allowAllUnixSockets": False}
    return {
        "env": env,
        "permissions": {
            "allow": ["Bash(deckhand *)", *(f"WebFetch(domain:{domain})" for domain in policy.sandbox_domains)],
            "deny": guarded["deny"],
            "blockWritesOutsideWorkingDirectories": True,
            "blockReadsOutsideWorkingDirectories": True,
            "additionalDirectories": [str(path) for path in [*input_roots(), *reopened, *writable, *worktrees]],
        },
        "crossSessionInbound": "refuse",
        "disableClaudeAiConnectors": True,
        "sandbox": sandbox,
    }


# Planning saves its answers through --file, so the captain writes only in deckhand's own input folders.
def captain_settings(protected: Protected, temp: Path | None = None, clones: Iterable[Path] = ()) -> dict[str, Any]:
    guarded, roots = _guarded(protected, [], []), captain_inputs(temp)
    planning = [str(git.worktree_path(clone, "planning")) for clone in sorted(clones)]
    return {
        "env": {"DECKHAND_ROLE": "captain"},
        "viewMode": "focus",
        "preferredNotifChannel": "terminal_bell",
        "crossSessionInbound": "refuse",
        "permissions": {
            # Pinned so the person's own mode never applies; dontAsk would deny AskUserQuestion.
            "defaultMode": "default",
            "allow": [*CAPTAIN_ALLOW, *(_rule(tool, root, "/**") for root in roots for tool in ("Write", "Edit"))],
            "deny": [*CAPTAIN_DENY, *guarded["deny"]],
            "additionalDirectories": [*(str(root) for root in roots), *planning],
        },
        "sandbox": _sandbox(CAPTAIN_EXEMPT, guarded["filesystem"], guarded["credentials"], auto_allow=False),
    }


# Setup and the captain may see different $TMPDIRs, so the temp folder is taken from the installed file.
def captain_current(installed: object, protected: Protected, clones: Iterable[Path] = ()) -> bool:
    permissions = installed.get("permissions") if isinstance(installed, dict) else None
    listed = permissions.get("additionalDirectories") if isinstance(permissions, dict) else None
    temps = [Path(entry).parent for entry in listed if isinstance(entry, str)] if isinstance(listed, list) else []
    return any(installed == captain_settings(protected, temp, clones) for temp in temps)


def hand_argv(name: str, settings: dict[str, Any], prompt: str, plugin_dir: Path | None) -> list[str]:
    plugin = ["--plugin-dir", str(plugin_dir)] if plugin_dir is not None else []
    run = ["--permission-mode", "auto", "--settings", json.dumps(settings), *plugin, prompt]
    return ["claude", "--bg", "--name", name, *run]


# Any flag on a resume starts a copy; without flags the session continues with its saved options.
def resume_argv(session: str, prompt: str) -> list[str]:
    return ["claude", "--bg", "--resume", session, prompt]


def backgrounded(output: str) -> tuple[str | None, str | None]:
    short, copy = BACKGROUNDED.search(output), COPY.search(output)
    return short.group(1) if short else None, copy.group(1) if copy else None
