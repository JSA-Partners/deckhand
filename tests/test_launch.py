from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deckhand import launch, process
from deckhand.config import LocalConfig
from deckhand.policy import Policy
from deckhand.step import Refusal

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


SYSTEM_TEMP = launch.TEMP


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = (tmp_path / "home").resolve()
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    # The test folder sits under the system temp folders, where a sandbox_write entry may never be.
    monkeypatch.setattr(launch, "TEMP", ())
    return path


def linked(tmp_path: Path, name: str) -> tuple[Path, Path]:
    real = (tmp_path / f"real-{name}").resolve()
    real.mkdir()
    link = tmp_path / name
    link.symlink_to(real)
    return link, real


def rule(tool: str, path: Path, suffix: str = "") -> str:
    return f"{tool}(//{str(path).lstrip('/')}{suffix})"


@pytest.fixture
def layout(tmp_path: Path, home: Path) -> dict:
    config, config_real = linked(tmp_path, "config")
    state, state_real = linked(tmp_path, "state")
    clone, clone_real = linked(tmp_path, "clone")
    worktree, worktree_real = linked(tmp_path, "worktree")
    protected = launch.protected(config, state)
    policy = Policy(repository_label="widgets", sandbox_domains=["github.com", "proxy.golang.org"])
    (home / ".cache" / "uv").mkdir(parents=True)
    (tmp_path / "cache").mkdir()
    local = LocalConfig(sandbox_write=["~/.cache/uv", str(tmp_path / "cache")])
    settings = launch.hand_settings("ACME-7", clone, worktree, policy, local, protected, environ={})
    return {
        "settings": settings,
        "protected": protected,
        "captain": launch.captain_settings(protected),
        "secrets": [config, config_real, home / ".config" / "deckhand", home / ".config" / "gh"],
        "state": (state, state_real),
        "clone": (clone, clone_real),
        "worktree": (worktree, worktree_real),
        "cache": tmp_path / "cache",
    }


def settings(layout: dict, environ: dict[str, str]) -> dict:
    clone, worktree, policy = layout["clone"][0], layout["worktree"][0], Policy(repository_label="widgets")
    return launch.hand_settings("ACME-7", clone, worktree, policy, LocalConfig(), layout["protected"], environ=environ)


NAMES = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,30}", fullmatch=True)
ENDINGS = st.sampled_from(["", *process.SECRET_SUFFIXES])
VARIABLES = st.one_of(NAMES, st.builds("{}{}".format, NAMES, ENDINGS), st.builds("ANTHROPIC_{}".format, NAMES))


@given(st.dictionaries(VARIABLES, st.just("v")))
def test_every_secret_named_variable_is_denied_to_a_hands_bash(environ: dict[str, str]) -> None:
    denied = launch.denied_env(environ)
    assert denied == sorted({*launch.SECRET_ENV, *filter(process.secret, environ)})


def test_the_model_credentials_are_denied_to_a_hands_bash(layout: dict) -> None:
    model = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"]
    model += ["CLAUDE_CODE_CLIENT_KEY_PASSPHRASE"]
    env = {name: "a" for name in model} | {"MY_KEY_ID": "d", "NPM_TOKEN": "n"}
    envs = settings(layout, environ=env)["sandbox"]["credentials"]["envVars"]
    names = {entry["name"] for entry in envs}
    assert {*model, "GH_TOKEN", "NPM_TOKEN"} <= names
    assert "MY_KEY_ID" not in names
    assert {entry["mode"] for entry in envs} == {"deny"}
    assert [entry["name"] for entry in envs] == sorted(names)


def test_a_hand_cannot_write_the_captains_input_folders(layout: dict) -> None:
    deny = layout["settings"]["permissions"]["deny"]
    deny_write = layout["settings"]["sandbox"]["filesystem"]["denyWrite"]
    for form in launch.captain_inputs():
        assert str(form) in deny_write
        assert rule("Edit", form, "/**") in deny


def covers(pattern: str, target: str) -> bool:
    if pattern.endswith("/**"):
        root = pattern[:-3]
        return target == root or target.startswith(root + "/")
    return target == pattern or target.startswith(pattern + "/")


def test_every_protected_path_denied_to_reads_writes_and_tools(layout: dict) -> None:
    for settings in (layout["settings"], layout["captain"]):
        deny = settings["permissions"]["deny"]
        filesystem = settings["sandbox"]["filesystem"]
        files = settings["sandbox"]["credentials"]["files"]
        for path in layout["secrets"]:
            assert rule("Read", path, "/**") in deny
            assert rule("Edit", path, "/**") in deny
            assert str(path) in filesystem["denyWrite"]
            assert str(path) in filesystem["denyRead"]
            assert {"path": str(path), "mode": "deny"} in files
        envs = settings["sandbox"]["credentials"]["envVars"]
        assert envs == [{"name": name, "mode": "deny"} for name in ("GH_TOKEN", "GITHUB_TOKEN", "LINEAR_API_KEY")]


def test_state_dir_readable_but_never_writable(layout: dict) -> None:
    for settings in (layout["settings"], layout["captain"]):
        deny = settings["permissions"]["deny"]
        filesystem = settings["sandbox"]["filesystem"]
        files = [entry["path"] for entry in settings["sandbox"]["credentials"]["files"]]
        for state in layout["state"]:
            target = str(state / "review" / "target.md")
            assert not [p for p in reads_denied(settings) if covers(p, target)]
            assert rule("Edit", state, "/**") in deny
            assert str(state) in filesystem["denyWrite"]
            assert str(state) not in filesystem["denyRead"] and str(state) not in files


def reads_denied(settings: dict) -> list[str]:
    rules = [entry[6:-1] for entry in settings["permissions"]["deny"] if entry.startswith("Read(")]
    files = [entry["path"] for entry in settings["sandbox"]["credentials"]["files"]]
    return rules + settings["sandbox"]["filesystem"]["denyRead"] + files


@pytest.mark.parametrize("name", ["con*fig", "con?fig", "con[f]ig"])
def test_a_path_with_wildcard_characters_refuses(tmp_path: Path, home: Path, name: str) -> None:
    with pytest.raises(Refusal, match="wildcard"):
        launch.protected(tmp_path / name, tmp_path / "state")
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    with pytest.raises(Refusal, match="wildcard"):
        launch.hand_settings(
            "ACME-7", tmp_path / name, tmp_path, Policy(repository_label="w"), LocalConfig(), protected
        )


def test_no_exempt_pattern_runs_git(layout: dict) -> None:
    sandbox = layout["settings"]["sandbox"]
    assert sandbox["excludedCommands"] == ["deckhand *", "gh pr view *", "gh pr diff *", "gh pr checks *"]
    assert layout["captain"]["sandbox"]["excludedCommands"] == ["deckhand *"]
    for each in (layout["settings"], layout["captain"]):
        assert not any(c.split()[0] == "git" for c in each["sandbox"]["excludedCommands"])
        assert each["sandbox"]["enabled"] is True
        assert each["sandbox"]["allowUnsandboxedCommands"] is False
    assert layout["settings"]["sandbox"]["autoAllowBashIfSandboxed"] is True
    assert settings(layout, {})["permissions"]["allow"] == ["Bash(deckhand *)"]


def test_a_hand_without_domains_has_no_web_tools(layout: dict) -> None:
    hand = settings(layout, {})
    assert {"WebSearch", "WebFetch"} <= set(hand["permissions"]["deny"])
    assert not any(entry.startswith("WebFetch") for entry in hand["permissions"]["allow"])
    assert hand["env"]["DECKHAND_WEB"] == ""


def test_a_hand_fetches_only_listed_domains(layout: dict) -> None:
    permissions = layout["settings"]["permissions"]
    fetches = [entry for entry in permissions["allow"] if entry.startswith("WebFetch")]
    assert fetches == ["WebFetch(domain:github.com)", "WebFetch(domain:proxy.golang.org)"]
    assert "WebSearch" in permissions["deny"]
    assert "WebFetch" not in permissions["deny"]
    assert layout["settings"]["env"]["DECKHAND_WEB"] == "github.com proxy.golang.org"


def test_a_hand_refuses_peer_messages_and_cannot_notify(layout: dict) -> None:
    settings = layout["settings"]
    deny = settings["permissions"]["deny"]
    assert {"AskUserQuestion", "SendMessage", "ListAgents", "PushNotification"} <= set(deny)
    assert settings["crossSessionInbound"] == "refuse"
    assert "SendMessage" not in settings["permissions"]["allow"]
    assert settings["env"]["DECKHAND_ROLE"] == "hand"
    assert settings["env"]["DECKHAND_STORY"] == "ACME-7"
    assert settings["sandbox"]["network"]["allowedDomains"] == ["github.com", "proxy.golang.org"]
    assert settings["sandbox"]["filesystem"]["allowWrite"] == ["~/.cache/uv", str(layout["cache"])]


def test_a_hand_sandbox_allows_no_unix_socket(layout: dict) -> None:
    network = layout["settings"]["sandbox"]["network"]
    assert network["allowAllUnixSockets"] is False
    assert "allowUnixSockets" not in network


def test_git_metadata_unwritable(layout: dict) -> None:
    deny = layout["settings"]["permissions"]["deny"]
    deny_write = layout["settings"]["sandbox"]["filesystem"]["denyWrite"]
    for clone in layout["clone"]:
        assert rule("Edit", clone / ".git", "/**") in deny
        assert str(clone / ".git") in deny_write
    for worktree in layout["worktree"]:
        assert rule("Edit", worktree / ".git") in deny
        assert str(worktree / ".git") in deny_write


def test_claude_config_denied_to_file_tools(layout: dict) -> None:
    deny = layout["settings"]["permissions"]["deny"]
    for worktree in layout["worktree"]:
        for name in CLAUDE_CONFIG:
            assert f"Edit(//{str(worktree).lstrip('/')}/{name})" in deny
    assert not any(".claude" in path for path in layout["settings"]["sandbox"]["filesystem"]["denyWrite"])


def test_deckhand_policy_and_lenses_stay_editable(layout: dict) -> None:
    settings = layout["settings"]
    patterns = [
        entry.split("(", 1)[1][:-1][1:]
        for entry in settings["permissions"]["deny"]
        if entry.startswith(("Edit(", "Read("))
    ]
    patterns += settings["sandbox"]["filesystem"]["denyWrite"]
    for worktree in layout["worktree"]:
        for target in (worktree / ".claude" / "deckhand.toml", worktree / ".claude" / "deckhand" / "lenses" / "x.md"):
            assert not [p for p in patterns if covers(p, str(target))], target


def test_the_captain_can_ask_read_and_plan_but_not_send_or_notify(layout: dict) -> None:
    permissions = layout["captain"]["permissions"]
    tools = [rule for rule in permissions["allow"] if not rule.startswith(("Write(", "Edit("))]
    assert tools == [
        "Bash(deckhand *)",
        "Read",
        "Grep",
        "Glob",
        "Agent",
        "AskUserQuestion",
        "Skill(deckhand:feature)",
        "Skill(deckhand:signoff)",
        "Skill(superpowers:*)",
        "Skill(impeccable:*)",
    ]
    assert not {"Bash", "Write", "Edit"} & set(permissions["allow"])
    assert permissions["defaultMode"] == "default"
    assert {"SendMessage", "PushNotification", "NotebookEdit", "mcp__*"} <= set(permissions["deny"])
    assert "AskUserQuestion" not in permissions["deny"]
    assert layout["captain"]["sandbox"]["autoAllowBashIfSandboxed"] is False
    assert layout["captain"]["env"] == {"DECKHAND_ROLE": "captain"}


def test_captain_settings_hold_no_read_only_shell_allows(layout: dict) -> None:
    shell = [rule for rule in layout["captain"]["permissions"]["allow"] if rule.startswith("Bash")]
    assert shell == ["Bash(deckhand *)"]
    assert not hasattr(launch, "READ_ONLY")


def test_the_captain_may_read_each_clone_planning_worktree(tmp_path: Path) -> None:
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    clones = [tmp_path / "widgets", tmp_path / "gadgets"]
    settings = launch.captain_settings(protected, clones=clones)
    listed = settings["permissions"]["additionalDirectories"]
    assert listed[-2:] == [str(clone / ".worktrees" / "planning") for clone in sorted(clones)]
    assert launch.captain_current(settings, protected, clones)
    assert launch.captain_current(settings, protected, clones[::-1])
    assert not launch.captain_current(settings, protected)


def test_the_captain_writes_only_in_the_deckhand_input_folders(layout: dict) -> None:
    permissions = layout["captain"]["permissions"]
    roots = launch.captain_inputs()
    assert {root.name for root in roots} == {launch.INPUT}
    assert {root.parent for root in roots} == set(launch.input_roots())
    writes = [rule for rule in permissions["allow"] if rule.startswith(("Write(", "Edit("))]
    assert writes == [rule(tool, root, "/**") for root in roots for tool in ("Write", "Edit")]
    assert not {"Write", "Edit"} & set(permissions["allow"])
    assert permissions["additionalDirectories"] == [str(root) for root in roots]
    assert str(Path(tempfile.gettempdir()).resolve() / launch.INPUT) in permissions["additionalDirectories"]
    assert f"/tmp/claude-{os.getuid()}/{launch.INPUT}" in permissions["additionalDirectories"]
    for path in layout["secrets"]:
        assert rule("Edit", path, "/**") in permissions["deny"]


def test_the_captain_rings_the_terminal_bell_and_refuses_peer_messages(layout: dict) -> None:
    captain = layout["captain"]
    assert (captain["preferredNotifChannel"], captain["crossSessionInbound"]) == ("terminal_bell", "refuse")


def test_a_hand_runs_uv_without_a_cache(layout: dict) -> None:
    assert layout["settings"]["env"]["UV_NO_CACHE"] == "1"


PLUGIN_BIN = str(Path(launch.__file__).resolve().parent.parent / "bin")


def test_hand_env_carries_dirs_and_plugin_bin_first(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    policy = Policy(repository_label="widgets")
    monkeypatch.setenv("DECKHAND_CONFIG_DIR", "/c")
    monkeypatch.setenv("DECKHAND_STATE_DIR", "/s")
    monkeypatch.setenv("PATH", "/usr/bin")
    env = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected)["env"]
    assert env == {
        "UV_NO_CACHE": "1",
        "DECKHAND_ROLE": "hand",
        "DECKHAND_HAND_KIND": "story",
        "DECKHAND_STORY": "ACME-7",
        "DECKHAND_CONFIG_DIR": "/c",
        "DECKHAND_STATE_DIR": "/s",
        "DECKHAND_WEB": "",
        "PATH": f"{PLUGIN_BIN}:/usr/bin",
    }
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", "/plugin")
    env = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected)["env"]
    assert env["PATH"] == "/plugin/bin:/usr/bin"
    monkeypatch.delenv("PATH")
    env = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected)["env"]
    assert env["PATH"] == "/plugin/bin"


@pytest.mark.parametrize(("kind", "variable"), [("draft", "DECKHAND_STORY"), ("spike", "DECKHAND_SPIKE")])
def test_hand_env_names_the_kind_of_hand(tmp_path: Path, home: Path, kind: str, variable: str) -> None:
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    policy = Policy(repository_label="widgets")
    env = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected, kind=kind)["env"]
    assert (env["DECKHAND_HAND_KIND"], env[variable]) == (kind, "ACME-7")
    assert {"DECKHAND_STORY", "DECKHAND_SPIKE"} & env.keys() == {variable}


def test_hand_path_holds_only_trusted_entries(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    temp, clone, worktree, state = (tmp_path / name for name in ("temp", "clone", "worktree", "state"))
    for directory in (temp, clone, worktree, state):
        directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("DECKHAND_STATE_DIR", str(state))
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", "/plugin")
    dirty = [".", f"{temp}/x", "", "rel", f"{clone}/bin", f"{worktree}/node/bin", f"{state}/bin", "/usr/bin", "/bin"]
    monkeypatch.setenv("PATH", os.pathsep.join(dirty))
    protected = launch.protected(tmp_path / "config", state)
    policy = Policy(repository_label="widgets")
    env = launch.hand_settings("ACME-7", clone, worktree, policy, LocalConfig(), protected)["env"]
    assert env["PATH"].split(os.pathsep) == ["/plugin/bin", "/usr/bin", "/bin"]


def test_hand_argv_carries_settings_and_ends_in_the_prompt() -> None:
    settings = {"env": {"DECKHAND_ROLE": "hand"}, "sandbox": {"enabled": True}}
    argv = launch.hand_argv("hand-ACME-7", settings, "A decision of the person's is recorded.", None)
    assert argv[:8] == [
        "claude",
        "--bg",
        "--name",
        "hand-ACME-7",
        "--permission-mode",
        "auto",
        "--settings",
        argv[7],
    ]
    assert json.loads(argv[7]) == settings
    assert argv[8:] == ["A decision of the person's is recorded."]
    assert "--plugin-dir" not in argv


def test_start_argv_names_the_prompt_and_plugin_dir_for_testing() -> None:
    argv = launch.hand_argv("hand-ACME-7", {}, "/deckhand:story ACME-7", Path("/plugin"))
    assert argv == [
        "claude",
        "--bg",
        "--name",
        "hand-ACME-7",
        "--permission-mode",
        "auto",
        "--settings",
        "{}",
        "--plugin-dir",
        "/plugin",
        "/deckhand:story ACME-7",
    ]


CREDENTIALS = (".ssh", ".git-credentials", ".netrc", ".config/git/credentials", ".gnupg", ".aws", ".config/gcloud")


def test_file_tools_write_only_in_working_directories(
    tmp_path: Path, layout: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp, temp_real = linked(tmp_path, "temp")
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    policy = Policy(repository_label="widgets")
    permissions = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected)["permissions"]
    assert permissions["blockWritesOutsideWorkingDirectories"] is True
    uid = os.getuid()
    sandbox_tmp = [f"/tmp/claude-{uid}", str(Path(f"/tmp/claude-{uid}").resolve())]
    inputs = [str(temp), str(temp_real), *dict.fromkeys(sandbox_tmp)]
    assert permissions["additionalDirectories"][: len(inputs)] == inputs
    assert "blockWritesOutsideWorkingDirectories" not in layout["captain"]["permissions"]


def test_hand_has_no_mcp_tools(layout: dict) -> None:
    assert "mcp__*" in layout["settings"]["permissions"]["deny"]
    assert layout["settings"]["disableClaudeAiConnectors"] is True
    assert "disableClaudeAiConnectors" not in layout["captain"]


def both_roles(tmp_path: Path) -> list[dict]:
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    policy = Policy(repository_label="widgets")
    hand = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected)
    return [hand, launch.captain_settings(protected)]


def test_credentials_unreadable_to_both_roles(tmp_path: Path, home: Path) -> None:
    real_ssh = (tmp_path / "keys").resolve()
    real_ssh.mkdir()
    (home / ".ssh").symlink_to(real_ssh)
    for settings in both_roles(tmp_path):
        deny = settings["permissions"]["deny"]
        deny_read = settings["sandbox"]["filesystem"]["denyRead"]
        for path in [*(home / name for name in CREDENTIALS), real_ssh]:
            assert rule("Read", path) in deny
            assert rule("Read", path, "/**") in deny
            assert str(path) in deny_read


def test_the_captain_cannot_read_a_key_or_cat_netrc(tmp_path: Path, home: Path) -> None:
    captain = both_roles(tmp_path)[1]
    reads = [r[len("Read(/") : -1] for r in captain["permissions"]["deny"] if r.startswith("Read(")]
    assert any(covers(pattern, str(home / ".ssh" / "id_ed25519")) for pattern in reads)
    sandbox = captain["sandbox"]
    assert sandbox["enabled"] is True and sandbox["allowUnsandboxedCommands"] is False
    assert not [command for command in sandbox["excludedCommands"] if command.startswith("cat")]
    assert any(covers(pattern, str(home / ".netrc")) for pattern in captain["sandbox"]["filesystem"]["denyRead"])


@pytest.mark.parametrize("entry", ["tools", "tools/bin"])
def test_sandbox_write_holding_a_path_dir_refuses(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    bin_dir = tmp_path / "tools" / "bin"
    bin_dir.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere-temp"
    elsewhere.mkdir()
    # The test folder may sit under /tmp, which deckhand never trusts on PATH.
    monkeypatch.setattr(process, "_untrusted_roots", lambda extra=(): [elsewhere.resolve()])
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}{bin_dir}")
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    policy = Policy(repository_label="widgets")
    local = LocalConfig(sandbox_write=[str(tmp_path / entry)])
    with pytest.raises(Refusal, match="PATH"):
        launch.hand_settings("ACME-7", tmp_path / "clone", tmp_path / "clone", policy, local, protected)
    (tmp_path / "cache").mkdir()
    local = LocalConfig(sandbox_write=[str(tmp_path / "cache")])
    launch.hand_settings("ACME-7", tmp_path / "clone", tmp_path / "clone", policy, local, protected)


def test_a_path_dir_named_in_another_case_refuses_on_macos(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(Refusal, match="a PATH directory a hand could plant a command in$"):
        reach_settings(tmp_path, reach, [], ("~/.LOCAL/BIN",))


def test_the_captain_opens_in_focus_view_and_a_hand_does_not(layout: dict) -> None:
    assert layout["captain"]["viewMode"] == "focus"
    assert "viewMode" not in layout["settings"]


LAUNCH_OUTPUT = (
    "Starting background service\u2026\nbackgrounded \u00b7 1444880d \u00b7 probe-c\n"
    "  claude agents             list sessions\n  claude attach 1444880d    open in this terminal\n"
    "  claude logs 1444880d      show recent output\n  claude stop 1444880d      stop this session\n"
)
COPY_OUTPUT = (
    "note: session 1444880d is already running in the background, so this started a copy as 4a65b4bd."
    " `claude attach 1444880d` opens the original.\nbackgrounded \u00b7 4a65b4bd\n"
    "  claude agents             list sessions\n  claude attach 4a65b4bd    open in this terminal\n"
)


def test_backgrounded_reads_the_short_id_and_a_copy() -> None:
    assert launch.backgrounded(LAUNCH_OUTPUT) == ("1444880d", None)
    assert launch.backgrounded(COPY_OUTPUT) == ("4a65b4bd", "4a65b4bd")
    assert launch.backgrounded("") == (None, None)


def test_a_resume_names_the_session_its_mode_settings_plugin_and_the_text() -> None:
    settings = {"env": {"DECKHAND_ROLE": "hand"}}
    argv = launch.resume_argv("sid-1", "Mail.", settings, None)
    shown = json.dumps(settings)
    assert argv == ["claude", "--bg", "--resume", "sid-1", "--permission-mode", "auto", "--settings", shown, "Mail."]
    argv = launch.resume_argv("sid-1", "Mail.", settings, Path("/plugin"))
    assert argv == [
        "claude", "--bg", "--resume", "sid-1", "--permission-mode", "auto",
        "--settings", shown, "--plugin-dir", "/plugin", "Mail.",
    ]  # fmt: skip


def test_the_input_folder_is_made_private_under_the_temporary_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    folder = launch.input_folder()
    assert folder == tmp_path / launch.INPUT
    assert folder.is_dir() and (folder.stat().st_mode & 0o777) == 0o700
    assert launch.input_folder() == folder


def test_a_hands_path_names_the_running_plugin(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    versions = tmp_path / "cache" / "acme" / "deckhand"
    for name in ("6.0.0", "6.1.0"):
        (versions / name / "bin").mkdir(parents=True)
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(versions / "6.0.0"))
    monkeypatch.setenv("PATH", "/usr/bin")
    policy = Policy(repository_label="widgets")
    env = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected)["env"]
    assert env["PATH"] == f"{versions / '6.0.0' / 'bin'}:/usr/bin"


def test_an_installed_hands_path_names_the_plugin_it_runs_from(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DECKHAND_PLUGIN_DIR", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    policy = Policy(repository_label="widgets")
    env = launch.hand_settings("ACME-7", tmp_path, tmp_path, policy, LocalConfig(), protected)["env"]
    installed = Path(launch.__file__).resolve().parent.parent
    assert env["PATH"] == f"{installed / 'bin'}:/usr/bin"


@pytest.fixture
def reach(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    tools, plugin = home / ".local" / "bin", home / "plugin"
    tools.mkdir(parents=True)
    (home / ".cache" / "uv").mkdir(parents=True)
    plugin.mkdir()
    # The test folder sits under the temporary directory, which deckhand never trusts on PATH.
    monkeypatch.setattr(process, "_untrusted_roots", lambda extra=(): [])
    monkeypatch.setenv("PATH", os.pathsep.join([str(tools), str(home / ".config" / "deckhand"), "/usr/bin"]))
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(plugin))
    protected = launch.protected(tmp_path / "config", tmp_path / "state")
    return {"tools": tools, "plugin": plugin, "protected": protected}


def reach_settings(tmp_path: Path, reach: dict, sandbox_read: list[str], sandbox_write: tuple[str, ...] = ()) -> dict:
    local = LocalConfig(
        clones={"widgets": tmp_path / "clone"}, sandbox_read=sandbox_read, sandbox_write=list(sandbox_write)
    )
    policy, worktree = Policy(repository_label="widgets"), tmp_path / "clone" / ".worktrees" / "acme-7"
    return launch.hand_settings("ACME-7", tmp_path / "clone", worktree, policy, local, reach["protected"], environ={})


def test_a_hand_reads_only_what_it_needs_in_home(tmp_path: Path, home: Path, reach: dict) -> None:
    hand = reach_settings(tmp_path, reach, ["~/.cargo"])
    plugin = reach["plugin"]
    expected = [*reach["protected"].state, plugin, plugin / "bin", reach["tools"], home / ".cargo"]
    assert hand["permissions"]["blockReadsOutsideWorkingDirectories"] is True
    assert hand["sandbox"]["filesystem"]["allowRead"] == [str(path) for path in expected]
    inputs = [str(path) for path in launch.input_roots()]
    assert hand["permissions"]["additionalDirectories"] == [*inputs, *(str(path) for path in expected)]


def test_a_path_directory_under_home_stays_readable(tmp_path: Path, home: Path, reach: dict) -> None:
    allow_read = reach_settings(tmp_path, reach, [])["sandbox"]["filesystem"]["allowRead"]
    assert str(reach["tools"]) in allow_read
    assert "/usr/bin" not in allow_read
    assert str(home / ".config" / "deckhand") not in allow_read


def test_every_reopened_read_stays_unwritable(tmp_path: Path, home: Path, reach: dict) -> None:
    hand = reach_settings(tmp_path, reach, [str(home / ".cargo")])
    reopened = hand["sandbox"]["filesystem"]["allowRead"]
    assert reopened
    for path in reopened:
        assert rule("Edit", Path(path), "/**") in hand["permissions"]["deny"]
        assert path in hand["sandbox"]["filesystem"]["denyWrite"]


SECRET_ENTRIES = ["~", "~/.config", "~/.ssh/id", "~/.config/gh", "~/.config/deckhand", "~/.npmrc", "~/.docker"]
SECRET_ENTRIES += ["~/.kube", "~/.config/doctl", "~/Library/Application Support/doctl", "~/.claude.json", "~/.claude"]


@pytest.mark.parametrize("entry", SECRET_ENTRIES)
def test_a_sandbox_read_entry_that_opens_a_secret_refuses(tmp_path: Path, home: Path, reach: dict, entry: str) -> None:
    with pytest.raises(Refusal, match=f"^sandbox_read entry {re.escape(entry)} would open .*, which a hand must never"):
        reach_settings(tmp_path, reach, [entry])


def test_a_secret_named_in_another_case_refuses_on_macos(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(Refusal, match="would open"):
        reach_settings(tmp_path, reach, ["~/.SSH"])


def test_a_relative_sandbox_read_entry_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, ["cache"])
    assert refused.value.rule == "sandbox_read entry cache is not an absolute path"


@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_with_a_nul_byte_refuses(tmp_path: Path, home: Path, reach: dict, key: str) -> None:
    local = LocalConfig(**{key: ["/tmp/x\x00y"]})
    with pytest.raises(Refusal, match="holds a control character$"):
        launch.check_sandbox_read(local, reach["protected"])
    with pytest.raises(Refusal, match="holds a control character$"):
        launch.suggested_reads({"PATH": str(reach["tools"])}, local, reach["protected"])


@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_through_tmp_and_back_into_home_refuses(tmp_path: Path, home: Path, reach: dict, key: str) -> None:
    entry = f"/tmp/..{home}/.ssh"
    with pytest.raises(Refusal) as refused:
        launch.check_sandbox_read(LocalConfig(**{key: [entry]}), reach["protected"])
    assert refused.value.rule == f"{key} entry {entry} has a .. segment"


@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_under_another_users_home_refuses(tmp_path: Path, home: Path, reach: dict, key: str) -> None:
    local = LocalConfig(**{key: ["~nosuchuserzz/x"]})
    with pytest.raises(Refusal, match="is not an absolute path$"):
        launch.check_sandbox_read(local, reach["protected"])
    with pytest.raises(Refusal, match="is not an absolute path$"):
        launch.suggested_reads({"PATH": str(reach["tools"])}, local, reach["protected"])


@pytest.mark.parametrize(
    ("entry", "held"), [("{tmp}/clone", "{tmp}/clone"), ("{tmp}/clone/.worktrees", "{tmp}/clone/.worktrees/acme-7")]
)
def test_a_sandbox_read_entry_holding_a_clone_or_worktree_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str, held: str
) -> None:
    entry, held = entry.format(tmp=tmp_path), held.format(tmp=tmp_path)
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [entry])
    assert refused.value.rule == f"sandbox_read entry {entry} would make {held} unwritable to a hand"


def test_a_sandbox_read_entry_holding_a_sandbox_write_entry_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, ["~/.cache"], ("~/.cache/uv/*",))
    assert refused.value.rule == f"sandbox_read entry ~/.cache would make {home / '.cache' / 'uv'} unwritable to a hand"


def test_a_plugin_dir_holding_a_clone_refuses(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(tmp_path))
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [])
    assert refused.value.rule == f"the plugin dir {tmp_path} holds clone widgets; run deckhand from a separate checkout"


def test_a_sandbox_write_entry_in_home_is_readable_and_stays_writable(tmp_path: Path, home: Path, reach: dict) -> None:
    hand = reach_settings(tmp_path, reach, [], ("~/.cache/uv",))
    cache = str(home / ".cache" / "uv")
    assert cache in hand["sandbox"]["filesystem"]["allowRead"]
    assert cache in hand["permissions"]["additionalDirectories"]
    assert cache not in hand["sandbox"]["filesystem"]["denyWrite"]
    assert rule("Edit", Path(cache), "/**") not in hand["permissions"]["deny"]


def test_a_path_entry_linked_into_a_secret_is_dropped_whole(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".aws" / "bin").mkdir(parents=True)
    (home / "aws-tools").symlink_to(home / ".aws" / "bin")
    monkeypatch.setenv("PATH", os.pathsep.join([str(home / "aws-tools"), "/usr/bin"]))
    allow_read = reach_settings(tmp_path, reach, [])["sandbox"]["filesystem"]["allowRead"]
    assert str(home / "aws-tools") not in allow_read and str(home / ".aws" / "bin") not in allow_read


def test_a_sandbox_read_entry_opening_the_config_dir_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal, match=f"would open {tmp_path / 'config'}, which"):
        reach_settings(tmp_path, reach, [str(tmp_path)])


@pytest.mark.parametrize("output", ["2.1.257 (Claude Code)", "2.1.332 (Claude Code)\n", "3.0.0"])
def test_a_recent_claude_passes(output: str) -> None:
    launch.require_claude(output)


@pytest.mark.parametrize(
    ("output", "shown"),
    [("2.1.200 (Claude Code)", "2.1.200"), ("1.9.999", "1.9.999"), ("", "unknown"), ("oops", "oops")],
)
def test_an_old_or_unreadable_claude_refuses(output: str, shown: str) -> None:
    with pytest.raises(Refusal) as refused:
        launch.require_claude(output)
    assert refused.value.rule == (
        f"Claude Code {shown} is older than 2.1.257, which a hand needs to keep your home unreadable; "
        "update Claude Code"
    )


WRITE_SECRETS = [("~", ""), ("~/*", ""), ("~/.ssh", ".ssh"), ("~/.ssh/keys", ".ssh"), ("~/.gitconfig", ".gitconfig")]
WRITE_SECRETS += [
    ("~/.config/git", ".config/git/credentials"),
    ("~/.config/git/hooks/*", ".config/git"),
    ("~/.aws/*", ".aws"),
]
STARTUP = [".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".config/zsh", ".bashrc", ".bash_profile"]
STARTUP += [".bash_login", ".profile", ".config/fish", ".local/share/fish/vendor_conf.d"]
WRITE_SECRETS += [(f"~/{name}", name) for name in [*STARTUP, "Library/LaunchAgents"]]
WRITE_SECRETS += [("~/.config/fish/conf.d", ".config/fish"), ("~/Library/LaunchAgents/*", "Library/LaunchAgents")]


@pytest.mark.parametrize(("entry", "opened"), WRITE_SECRETS)
def test_a_sandbox_write_entry_that_opens_a_secret_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str, opened: str
) -> None:
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [], (entry,))
    path = home / opened if opened else home
    assert refused.value.rule == f"sandbox_write entry {entry} would open {path}, which a hand must never write"


@pytest.mark.parametrize("entry", ["cache", ".ssh", "../home/.ssh"])
def test_a_relative_sandbox_write_entry_refuses(tmp_path: Path, home: Path, reach: dict, entry: str) -> None:
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [], (entry,))
    assert refused.value.rule == f"sandbox_write entry {entry} is not an absolute path"


@pytest.mark.parametrize("entry", ["~/.ZLOGOUT", "~/.Config/ZSH/x", "~/.local/share/FISH"])
def test_a_never_write_path_named_in_another_case_refuses_on_macos(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(Refusal, match="which a hand must never write$"):
        reach_settings(tmp_path, reach, [], (entry,))


@pytest.mark.parametrize("entry", ["~/.config", "{tmp}/state", "{tmp}"])
def test_a_sandbox_write_entry_holding_a_protected_path_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str
) -> None:
    with pytest.raises(Refusal, match="^sandbox_write entry .* which a hand must never write$"):
        reach_settings(tmp_path, reach, [], (entry.format(tmp=tmp_path),))


def test_a_sandbox_write_entry_that_does_not_exist_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [], ("~/cache/*",))
    assert refused.value.rule == "sandbox_write entry ~/cache/* does not exist, so a hand could plant a link there"


@pytest.mark.parametrize(("entries", "outer"), [(("~/a", "~/a/b"), "a"), (("~/a/b/*", "~/a/*"), "a")])
def test_a_sandbox_write_entry_inside_another_refuses(
    tmp_path: Path, home: Path, reach: dict, entries: tuple[str, str], outer: str
) -> None:
    (home / "a" / "b").mkdir(parents=True)
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [], entries)
    inner = next(entry for entry in entries if "/b" in entry)
    rule = f"sandbox_write entry {inner} sits inside {home / outer}, where a hand could plant a link"
    assert refused.value.rule == rule


def test_a_sandbox_write_entry_inside_the_worktree_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    worktree = tmp_path / "clone" / ".worktrees" / "acme-7"
    (worktree / "cache").mkdir(parents=True)
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [], (str(worktree / "cache"),))
    assert refused.value.rule.endswith(f"sits inside {worktree}, where a hand could plant a link")


@pytest.mark.parametrize("entry", ["/tmp", "/tmp/*", "{tmp}/cache"])
def test_a_sandbox_write_entry_in_a_system_temp_folder_refuses(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    (tmp_path / "cache").mkdir()
    monkeypatch.setattr(launch, "TEMP", SYSTEM_TEMP)
    local = LocalConfig(sandbox_write=[entry.format(tmp=tmp_path)])
    with pytest.raises(Refusal, match="^sandbox_write entry .* sits inside .*, where a hand could plant a link$"):
        launch.check_sandbox_read(local, reach["protected"])


def test_a_path_directory_holding_a_sandbox_write_entry_is_not_reopened(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / "tools" / "bin").mkdir(parents=True)
    (home / "tools" / "cache").mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(home / "tools"), str(reach["tools"]), "/usr/bin"]))
    hand = reach_settings(tmp_path, reach, [], ("~/tools/cache",))
    filesystem = hand["sandbox"]["filesystem"]
    assert str(home / "tools") not in filesystem["allowRead"] and str(reach["tools"]) in filesystem["allowRead"]
    assert not [path for path in filesystem["denyWrite"] if covers(path, str(home / "tools" / "cache"))]


@pytest.mark.parametrize("entry", ["~/plugin/deckhand", "~/plugin"])
def test_a_sandbox_write_entry_in_or_over_the_plugin_dir_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str
) -> None:
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [], (entry,))
    assert (
        refused.value.rule == f"sandbox_write entry {entry} would open {reach['plugin']}, which a hand must never write"
    )


def test_a_sandbox_write_entry_over_the_installed_plugin_refuses(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DECKHAND_PLUGIN_DIR")
    installed = Path(launch.__file__).resolve().parent.parent
    with pytest.raises(Refusal, match=f"would open {re.escape(str(installed))}, which a hand must never write"):
        launch.check_sandbox_read(LocalConfig(sandbox_write=[str(installed / "deckhand")]), reach["protected"])


def test_a_path_directory_holding_a_clone_is_not_reopened(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, clone = home / "work", home / "work" / "widgets"
    (work / "bin").mkdir(parents=True)
    clone.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(work), "/usr/bin"]))
    local, policy = LocalConfig(clones={"widgets": clone}), Policy(repository_label="widgets")
    hand = launch.hand_settings("ACME-7", clone, clone / ".worktrees" / "acme-7", policy, local, reach["protected"])
    assert str(work) not in hand["sandbox"]["filesystem"]["allowRead"]
    assert str(work) not in hand["sandbox"]["filesystem"]["denyWrite"]


def test_a_plugin_dir_holding_the_worktree_names_the_worktree(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "clone" / ".worktrees" / "acme-7"
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(worktree))
    with pytest.raises(Refusal) as refused:
        reach_settings(tmp_path, reach, [])
    assert refused.value.rule == (
        f"the plugin dir {worktree} holds the worktree {worktree}; run deckhand from a separate checkout"
    )


def program(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_setup_suggests_the_folder_a_path_program_links_into(tmp_path: Path, home: Path, reach: dict) -> None:
    tools = reach["tools"]
    (tools / "tool").symlink_to(program(home / ".local" / "share" / "tool" / "1.0" / "bin" / "tool"))
    (tools / "here").symlink_to(program(tools / "real"))
    (tools / "system").symlink_to("/bin/sh")
    (tools / "secret").symlink_to(program(home / ".aws" / "bin" / "aws"))
    (tools / "read").symlink_to(program(home / ".cargo" / "bin" / "cargo"))
    (tools / "broken").symlink_to(home / "gone")
    (tools / "cached").symlink_to(program(home / ".cache" / "uv" / "bin" / "uvx"))
    (tools / "cloned").symlink_to(program(home / "work" / "widgets" / "bin" / "w"))
    local = LocalConfig(sandbox_read=["~/.cargo"], sandbox_write=["~/.cache/uv"], clones={"widgets": home / "work"})
    found = launch.suggested_reads({"PATH": f"{tools}{os.pathsep}/usr/bin"}, local, reach["protected"])
    assert found == [home / ".local" / "share" / "tool" / "1.0" / "bin"]


def test_setup_suggests_nothing_without_a_linked_path_program(tmp_path: Path, home: Path, reach: dict) -> None:
    program(reach["tools"] / "tool")
    assert launch.suggested_reads({"PATH": str(reach["tools"])}, LocalConfig(), reach["protected"]) == []
