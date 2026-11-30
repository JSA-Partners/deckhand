from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deckhand import git, process
from deckhand.config import LocalConfig, check_entries
from deckhand.policy import Policy
from deckhand.step import Refusal

HAND_EXEMPT = ["deckhand *", "gh pr view *", "gh pr diff *", "gh pr checks *"]
CAPTAIN_EXEMPT = ["deckhand *"]
NO_DIALOG = ["AskUserQuestion", "SendMessage", "ListAgents", "PushNotification", "mcp__*"]
CAPTAIN_ALLOW = ["Bash(deckhand *)", "Read", "Grep", "Glob", "Agent", "AskUserQuestion"]
CAPTAIN_ALLOW += ["Skill(deckhand:feature)", "Skill(deckhand:signoff)", "Skill(superpowers:*)", "Skill(impeccable:*)"]
CAPTAIN_DENY = ["SendMessage", "PushNotification", "NotebookEdit", "mcp__*"]
INPUT = "deckhand-input"
CAPTAIN_SETTINGS = "captain-settings.json"
CREDENTIALS = (".ssh", ".git-credentials", ".netrc", ".config/git/credentials", ".gnupg", ".aws", ".config/gcloud")
NEVER_READ = (*CREDENTIALS, ".npmrc", ".docker", ".kube", ".config/doctl", "Library/Application Support/doctl")
NEVER_READ += (".claude.json", ".claude")
NEVER_WRITE = (".gitconfig", ".config/git", ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".config/zsh")
NEVER_WRITE += (".bashrc", ".bash_profile", ".bash_login", ".profile", ".config/fish")
NEVER_WRITE += (".local/share/fish/vendor_conf.d", "Library/LaunchAgents")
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
WILDCARDS = frozenset("*?[")
TEMP = (*map(Path, ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")), Path(tempfile.gettempdir()))


@dataclass(frozen=True)
class Protected:
    secrets: tuple[Path, ...]
    state: tuple[Path, ...]


def _forms(*paths: Path) -> list[Path]:
    found: list[Path] = []
    for path in paths:
        given = path.expanduser().absolute()
        if WILDCARDS & set(str(given)):
            raise Refusal(f"{given}: a path holding *, ? or [ reads as a wildcard in the sandbox; move it")
        for form in (given, given.resolve()):
            if form not in found:
                found.append(form)
    return found


# A sandboxed shell's $TMPDIR points here, so a hand writes its input files under it.
def sandbox_tmp() -> list[Path]:
    return _forms(Path(f"/tmp/claude-{os.getuid()}"))


def input_roots(temp: Path | None = None) -> list[Path]:
    return _forms(temp or Path(tempfile.gettempdir()), *sandbox_tmp())


def captain_inputs(temp: Path | None = None) -> list[Path]:
    return _forms(*(root / INPUT for root in input_roots(temp)))


def input_folder() -> Path:
    folder = Path(tempfile.gettempdir()) / INPUT
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def protected(config: Path, state: Path) -> Protected:
    home = Path.home() / ".config"
    return Protected(tuple(_forms(config, home / "deckhand", home / "gh")), tuple(_forms(state)))


# Permission rules need a double slash for an absolute path; one slash anchors at the settings source.
def _rule(tool: str, path: Path, suffix: str = "") -> str:
    return f"{tool}(//{str(path).lstrip('/')}{suffix})"


def _guarded(
    protected: Protected, deny: list[str], deny_write: list[str], env: Iterable[str] = SECRET_ENV
) -> dict[str, Any]:
    secrets = [str(path) for path in protected.secrets]
    credentials = _forms(*(Path.home() / name for name in CREDENTIALS))
    permissions_deny = [*deny]
    permissions_deny += [_rule("Read", path, suffix) for path in credentials for suffix in ("", "/**")]
    for path in protected.secrets:
        permissions_deny += [_rule("Read", path, "/**"), _rule("Edit", path, "/**")]
    permissions_deny += [_rule("Edit", path, "/**") for path in protected.state]
    state = [str(path) for path in protected.state]
    return {
        "deny": permissions_deny,
        "filesystem": {"denyWrite": secrets + state + deny_write, "denyRead": secrets + [str(p) for p in credentials]},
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


CLAUDE_FLOOR = (2, 1, 257)
VERSION = re.compile(r"\s*(\d+)\.(\d+)\.(\d+)")


def require_claude(version_output: str) -> None:
    found = VERSION.match(version_output)
    version = tuple(int(part) for part in found.groups()) if found else None
    if version is None or version < CLAUDE_FLOOR:
        shown = ".".join(map(str, version)) if version else next(iter(version_output.strip().splitlines()), "unknown")
        floor = ".".join(map(str, CLAUDE_FLOOR))
        raise Refusal(
            f"Claude Code {shown} is older than {floor}, which a hand needs to keep your home unreadable; "
            "update Claude Code"
        )


# The macOS file system ignores case, so a path compares by its folded text there.
def _key(path: Path) -> Path:
    return Path(str(path).casefold()) if sys.platform == "darwin" else path


def _holds(outer: Path, inner: Path) -> bool:
    return _key(inner).is_relative_to(_key(outer))


def _write_base(entry: str) -> Path:
    cut = min((entry.index(c) for c in WILDCARDS if c in entry), default=len(entry))
    return Path(
        entry[:cut] if cut == len(entry) or entry[cut - 1] == "/" else os.path.dirname(entry[:cut])
    ).expanduser()


def _never_read(protected: Protected, *more: Path) -> Callable[[Path], Path | None]:
    home = _forms(Path.home())
    secrets = [*protected.secrets, *_forms(*(Path.home() / name for name in NEVER_READ), *more)]

    def opened(path: Path) -> Path | None:
        if any(_key(path) == _key(root) for root in home):
            return path
        return next((secret for secret in secrets if _holds(path, secret) or _holds(secret, path)), None)

    return opened


def _clean(paths: Iterable[Path], opened: Callable[[Path], Path | None]) -> list[Path]:
    return _forms(*(path for path in paths if not any(opened(form) for form in _forms(path))))


def _plugin() -> Path:
    plugin = os.environ.get("DECKHAND_PLUGIN_DIR")
    return Path(plugin) if plugin else Path(__file__).resolve().parent.parent


# Git, a shell and launchd run what their config names, and deckhand's push and the plugin run outside the sandbox.
def _check_sandbox_write(local: LocalConfig, protected: Protected, worktrees: list[Path]) -> None:
    opened = _never_read(protected, *protected.state, _plugin(), *(Path.home() / name for name in NEVER_WRITE))
    bases = [_write_base(entry) for entry in local.sandbox_write]
    for index, (entry, base) in enumerate(zip(local.sandbox_write, bases, strict=True)):
        if (path := next(filter(None, map(opened, _forms(base))), None)) is not None:
            raise Refusal(f"sandbox_write entry {entry} would open {path}, which a hand must never write")
        # A hand could make a missing entry, or one in a place it writes, a link to a protected path.
        if not base.exists():
            raise Refusal(f"sandbox_write entry {entry} does not exist, so a hand could plant a link there")
        places = _forms(*bases[:index], *bases[index + 1 :], *worktrees, *TEMP)
        if (outer := next((o for o in places if any(_holds(o, form) for form in _forms(base))), None)) is not None:
            raise Refusal(f"sandbox_write entry {entry} sits inside {outer}, where a hand could plant a link")


def _writable(local: LocalConfig, worktrees: Iterable[Path]) -> list[Path]:
    return _forms(*local.clones.values(), *worktrees, *map(_write_base, local.sandbox_write))


def check_sandbox_read(local: LocalConfig, protected: Protected, worktrees: Iterable[Path] = ()) -> None:
    check_entries(local)
    worktrees = list(worktrees)
    _check_sandbox_write(local, protected, worktrees)
    opened = _never_read(protected)
    writable = _writable(local, worktrees)
    for entry in local.sandbox_read:
        forms = _forms(Path(entry))
        if (secret := next(filter(None, map(opened, forms)), None)) is not None:
            raise Refusal(f"sandbox_read entry {entry} would open {secret}, which a hand must never read")
        if (held := next((path for path in writable if any(_holds(form, path) for form in forms)), None)) is not None:
            raise Refusal(f"sandbox_read entry {entry} would make {held} unwritable to a hand")


def _path_in_home(env: Mapping[str, str]) -> list[Path]:
    home = _forms(Path.home())
    on_path = [Path(entry) for entry in env.get("PATH", "").split(os.pathsep) if entry]
    return [path for path in on_path if any(_holds(root, path.resolve()) for root in home)]


# A reopened path is denied writes, so a PATH directory that holds a writable path is left out.
def _reach(local: LocalConfig, env: Mapping[str, str], protected: Protected, worktrees: Iterable[Path]) -> list[Path]:
    plugin = os.environ.get("DECKHAND_PLUGIN_DIR")
    writable = _writable(local, worktrees)
    kept = [path for path in _path_in_home(env) if not any(_holds(f, w) for f in _forms(path) for w in writable)]
    reach = [*protected.state, *([Path(plugin)] if plugin else []), *kept, *map(Path, local.sandbox_read)]
    return _clean(reach, _never_read(protected))


def _linked_out(folder: Path) -> Iterable[Path]:
    own = folder.resolve()
    for program in folder.iterdir() if folder.is_dir() else ():
        try:
            target = program.resolve()
        except (OSError, RuntimeError):
            continue
        if target.is_file() and os.access(target, os.X_OK) and not _holds(own, target):
            yield target.parent


# A toolchain's PATH program often links into a versions folder elsewhere in home, which a hand cannot read.
def suggested_reads(env: Mapping[str, str], local: LocalConfig, protected: Protected) -> list[Path]:
    check_entries(local)
    home, reach, opened = _forms(Path.home()), _reach(local, env, protected, ()), _never_read(protected)
    found = {path for folder in _path_in_home(env) for path in _linked_out(folder)}
    kept = [path for path in found if any(_holds(root, path) for root in home)]
    writable = _writable(local, ())
    kept = [path for path in kept if not any(_holds(root, path) for root in [*reach, *writable])]
    kept = [path for path in kept if not any(_holds(path, held) for held in writable)]
    return sorted(path for path in kept if not any(map(opened, _forms(path))))


# Reads in home are blocked, so the state, the plugin and the hand's own PATH directories there are reopened.
def readable(
    local: LocalConfig, env: dict[str, str], protected: Protected, worktrees: Iterable[Path] = ()
) -> list[Path]:
    check_sandbox_read(local, protected, worktrees)
    return _reach(local, env, protected, worktrees)


def _writable_in_home(local: LocalConfig, protected: Protected) -> list[Path]:
    home = _forms(Path.home())
    bases = [base for base in map(_write_base, local.sandbox_write) if any(_holds(root, base) for root in home)]
    return _clean(bases, _never_read(protected))


# The plugin's code runs outside the sandbox through the exempt deckhand command, so a hand must never write it.
def _refuse_plugin_in_reach(clone: Path, worktree: Path, local: LocalConfig) -> None:
    plugin = os.environ.get("DECKHAND_PLUGIN_DIR")
    named = [(f"clone {label}", path) for label, path in [*local.clones.items(), (str(clone), clone)]]
    for held, path in [*named, (f"the worktree {worktree}", worktree)] if plugin else []:
        if any(_holds(outer, inner) for outer in _forms(Path(plugin)) for inner in _forms(path)):
            raise Refusal(f"the plugin dir {plugin} holds {held}; run deckhand from a separate checkout")


# The claude process needs its model credential; a hand's Bash never does.
def denied_env(environ: Mapping[str, str]) -> list[str]:
    return sorted({*SECRET_ENV, *filter(process.secret, environ)})


def _hand_env(ref: str, roots: list[Path], kind: str, web: list[str]) -> dict[str, str]:
    env = {
        "UV_NO_CACHE": "1",
        "DECKHAND_ROLE": "hand",
        "DECKHAND_HAND_KIND": kind,
        ("DECKHAND_SPIKE" if kind == SPIKE else "DECKHAND_STORY"): ref,
    }
    env.update({name: os.environ[name] for name in PASSED_DIRS if os.environ.get(name)})
    env["DECKHAND_WEB"] = " ".join(web)
    env["PATH"] = os.pathsep.join([str(_plugin() / "bin"), *filter(None, git.trusted_path(roots).split(os.pathsep))])
    return env


# Exempt commands resolve through PATH, so a writable PATH directory would run planted code unsandboxed.
def _refuse_path_writes(sandbox_write: list[str], search_path: str) -> None:
    dirs = [Path(entry).resolve() for entry in search_path.split(os.pathsep) if entry]
    for entry in sandbox_write:
        root = _write_base(entry).resolve()
        for found in dirs:
            if _holds(root, found):
                raise Refusal(
                    f"sandbox_write entry {entry} holds {found}, a PATH directory a hand could plant a command in"
                )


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
    clones = _forms(clone)
    worktrees = _forms(worktree)
    env = _hand_env(ref, clones + worktrees, kind, policy.sandbox_domains)
    deny = [*NO_DIALOG, "WebSearch", *([] if policy.sandbox_domains else ["WebFetch"])]
    deny += [_rule("Edit", path / ".git", "/**") for path in clones]
    deny += [_rule("Edit", path / ".git") for path in worktrees]
    deny += [_rule("Edit", path / name) for path in worktrees for name in CLAUDE_CONFIG]
    inputs = captain_inputs()
    _refuse_plugin_in_reach(clone, worktree, local)
    reopened = readable(local, env, protected, [worktree])
    _refuse_path_writes(local.sandbox_write, env["PATH"])
    writable = [path for path in _writable_in_home(local, protected) if path not in reopened]
    # additionalDirectories opens the file tools for writes too, so each reopened path is denied them.
    fresh = [path for path in reopened if path not in protected.state]
    deny += [_rule("Edit", path, "/**") for path in [*inputs, *fresh]]
    unwritable = [str(path / ".git") for path in clones + worktrees] + [str(path) for path in [*inputs, *fresh]]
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
            "additionalDirectories": [str(path) for path in [*input_roots(), *reopened, *writable]],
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


def _hand_run(settings: dict[str, Any], prompt: str, plugin_dir: Path | None) -> list[str]:
    plugin = ["--plugin-dir", str(plugin_dir)] if plugin_dir is not None else []
    return ["--permission-mode", "auto", "--settings", json.dumps(settings), *plugin, prompt]


def hand_argv(name: str, settings: dict[str, Any], prompt: str, plugin_dir: Path | None) -> list[str]:
    return ["claude", "--bg", "--name", name, *_hand_run(settings, prompt, plugin_dir)]


def resume_argv(session: str, prompt: str, settings: dict[str, Any], plugin_dir: Path | None) -> list[str]:
    return ["claude", "--bg", "--resume", session, *_hand_run(settings, prompt, plugin_dir)]


def backgrounded(output: str) -> tuple[str | None, str | None]:
    short, copy = BACKGROUNDED.search(output), COPY.search(output)
    return short.group(1) if short else None, copy.group(1) if copy else None
