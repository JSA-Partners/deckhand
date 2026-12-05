from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

from deckhand import sandbox
from deckhand.config import LocalConfig
from deckhand.step import Refusal

SYSTEM_TEMP = sandbox.TEMP


def check(tmp_path: Path, reach: dict, sandbox_read: list[str], sandbox_write: tuple[str, ...] = ()) -> None:
    clone = tmp_path / "clone"
    local = LocalConfig(clones={"widgets": clone}, sandbox_read=sandbox_read, sandbox_write=list(sandbox_write))
    worktree = clone / ".worktrees" / "acme-7"
    sandbox.refuse_plugin_in_reach(clone, worktree, local)
    sandbox.check_sandbox_read(local, reach["protected"], [worktree])
    sandbox.refuse_path_writes(local.sandbox_write, os.environ["PATH"])


@pytest.mark.parametrize("entry", ["tools", "tools/bin"])
def test_sandbox_write_holding_a_path_dir_refuses(tmp_path: Path, entry: str) -> None:
    bin_dir = tmp_path / "tools" / "bin"
    bin_dir.mkdir(parents=True)
    search_path = f"/usr/bin{os.pathsep}{bin_dir}"
    with pytest.raises(Refusal, match="PATH"):
        sandbox.refuse_path_writes([str(tmp_path / entry)], search_path)
    sandbox.refuse_path_writes([str(tmp_path / "cache")], search_path)


def test_a_path_dir_named_in_another_case_refuses_on_macos(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    # The entry must exist, and on a case-sensitive file system this spelling is a folder of its own.
    (home / ".LOCAL" / "BIN").mkdir(parents=True, exist_ok=True)
    with pytest.raises(Refusal, match="a PATH directory a hand could plant a command in$"):
        check(tmp_path, reach, [], ("~/.LOCAL/BIN",))


SECRET_ENTRIES = ["~", "~/.config", "~/.ssh/id", "~/.config/gh", "~/.config/deckhand", "~/.npmrc", "~/.docker"]
SECRET_ENTRIES += ["~/.kube", "~/.config/doctl", "~/Library/Application Support/doctl", "~/.claude.json", "~/.claude"]


@pytest.mark.parametrize("entry", SECRET_ENTRIES)
def test_a_sandbox_read_entry_that_opens_a_secret_refuses(tmp_path: Path, home: Path, reach: dict, entry: str) -> None:
    with pytest.raises(Refusal, match=f"^sandbox_read entry {re.escape(entry)} would open .*, which a hand must never"):
        check(tmp_path, reach, [entry])


@pytest.mark.parametrize("name", ["", "projects", ".claude.json"])
def test_a_sandbox_read_entry_in_a_relocated_claude_folder_refuses(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    claude = tmp_path / "claude-config"
    (claude / "projects").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    with pytest.raises(Refusal, match="which a hand must never read"):
        check(tmp_path, reach, [str(claude / name)])
    with pytest.raises(Refusal, match="which a hand must never read"):
        check(tmp_path, reach, ["~/.claude.json"])


def test_a_secret_named_in_another_case_refuses_on_macos(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(Refusal, match="would open"):
        check(tmp_path, reach, ["~/.SSH"])


def test_a_relative_sandbox_read_entry_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, ["cache"])
    assert refused.value.rule == "sandbox_read entry 'cache' is not an absolute path"


@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_with_a_nul_byte_refuses(tmp_path: Path, home: Path, reach: dict, key: str) -> None:
    local = LocalConfig(**{key: ["/tmp/x\x00y"]})
    with pytest.raises(Refusal, match="holds a control character$"):
        sandbox.check_sandbox_read(local, reach["protected"])
    with pytest.raises(Refusal, match="holds a control character$"):
        sandbox.suggested_reads({"PATH": str(reach["tools"])}, local, reach["protected"])


@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_through_tmp_and_back_into_home_refuses(tmp_path: Path, home: Path, reach: dict, key: str) -> None:
    entry = f"/tmp/..{home}/.ssh"
    with pytest.raises(Refusal) as refused:
        sandbox.check_sandbox_read(LocalConfig(**{key: [entry]}), reach["protected"])
    assert refused.value.rule == f"{key} entry {entry!r} has a .. segment"


@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_under_another_users_home_refuses(tmp_path: Path, home: Path, reach: dict, key: str) -> None:
    local = LocalConfig(**{key: ["~nosuchuserzz/x"]})
    with pytest.raises(Refusal, match="is not an absolute path$"):
        sandbox.check_sandbox_read(local, reach["protected"])
    with pytest.raises(Refusal, match="is not an absolute path$"):
        sandbox.suggested_reads({"PATH": str(reach["tools"])}, local, reach["protected"])


@pytest.mark.parametrize(
    ("entry", "held"), [("{tmp}/clone", "{tmp}/clone"), ("{tmp}/clone/.worktrees", "{tmp}/clone/.worktrees/acme-7")]
)
def test_a_sandbox_read_entry_holding_a_clone_or_worktree_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str, held: str
) -> None:
    entry, held = entry.format(tmp=tmp_path), held.format(tmp=tmp_path)
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [entry])
    assert refused.value.rule == f"sandbox_read entry {entry} would make {held} unwritable to a hand"


def test_a_sandbox_read_entry_holding_a_sandbox_write_entry_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, ["~/.cache"], ("~/.cache/uv/*",))
    assert refused.value.rule == f"sandbox_read entry ~/.cache would make {home / '.cache' / 'uv'} unwritable to a hand"


def test_a_plugin_dir_holding_a_clone_refuses(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(tmp_path))
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [])
    assert refused.value.rule == f"the plugin dir {tmp_path} holds clone widgets; run deckhand from a separate checkout"


def test_a_sandbox_read_entry_opening_the_config_dir_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal, match=f"would open {tmp_path / 'config'}, which"):
        check(tmp_path, reach, [str(tmp_path)])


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
        check(tmp_path, reach, [], (entry,))
    path = home / opened if opened else home
    assert refused.value.rule == f"sandbox_write entry {entry} would open {path}, which a hand must never write"


@pytest.mark.parametrize("entry", ["cache", ".ssh", "../home/.ssh"])
def test_a_relative_sandbox_write_entry_refuses(tmp_path: Path, home: Path, reach: dict, entry: str) -> None:
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [], (entry,))
    assert refused.value.rule == f"sandbox_write entry {entry!r} is not an absolute path"


@pytest.mark.parametrize("entry", ["~/.ZLOGOUT", "~/.Config/ZSH/x", "~/.local/share/FISH"])
def test_a_never_write_path_named_in_another_case_refuses_on_macos(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with pytest.raises(Refusal, match="which a hand must never write$"):
        check(tmp_path, reach, [], (entry,))


@pytest.mark.parametrize("entry", ["~/.config", "{tmp}/state", "{tmp}"])
def test_a_sandbox_write_entry_holding_a_protected_path_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str
) -> None:
    with pytest.raises(Refusal, match="^sandbox_write entry .* which a hand must never write$"):
        check(tmp_path, reach, [], (entry.format(tmp=tmp_path),))


def test_a_sandbox_write_entry_that_does_not_exist_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [], ("~/cache/*",))
    assert refused.value.rule == "sandbox_write entry ~/cache/* does not exist, so a hand could plant a link there"


@pytest.mark.parametrize(("entries", "outer"), [(("~/a", "~/a/b"), "a"), (("~/a/b/*", "~/a/*"), "a")])
def test_a_sandbox_write_entry_inside_another_refuses(
    tmp_path: Path, home: Path, reach: dict, entries: tuple[str, str], outer: str
) -> None:
    (home / "a" / "b").mkdir(parents=True)
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [], entries)
    inner = next(entry for entry in entries if "/b" in entry)
    rule = f"sandbox_write entry {inner} sits inside {home / outer}, where a hand could plant a link"
    assert refused.value.rule == rule


@pytest.mark.parametrize("entries", [("~/a/*.x", "~/a/*.y"), ("~/a", "~/a/*"), ("~/a", "~/a")])
def test_sandbox_write_entries_with_the_same_base_pass(
    tmp_path: Path, home: Path, reach: dict, entries: tuple[str, str]
) -> None:
    (home / "a").mkdir()
    check(tmp_path, reach, [], entries)


def test_a_sandbox_write_entry_inside_the_worktree_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    worktree = tmp_path / "clone" / ".worktrees" / "acme-7"
    (worktree / "cache").mkdir(parents=True)
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [], (str(worktree / "cache"),))
    rule = f"sandbox_write entry {worktree / 'cache'} is or sits inside {worktree}, where a hand could plant a link"
    assert refused.value.rule == rule


@pytest.mark.parametrize("entry", ["{clone}/.worktrees", "{clone}/.worktrees/acme-9/cache", "{clone}/.worktrees/*"])
def test_a_sandbox_write_entry_in_another_hands_worktree_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str
) -> None:
    widgets, gadgets = home / "widgets", home / "gadgets"
    (gadgets / ".worktrees" / "acme-9" / "cache").mkdir(parents=True)
    entry = entry.format(clone=gadgets)
    local = LocalConfig(clones={"widgets": widgets, "gadgets": gadgets}, sandbox_write=[entry])
    with pytest.raises(Refusal) as refused:
        sandbox.check_sandbox_read(local, reach["protected"], [widgets / ".worktrees" / "acme-7"])
    worktrees = gadgets / ".worktrees"
    rule = f"sandbox_write entry {entry} is or sits inside {worktrees}, where a hand could plant a link"
    assert refused.value.rule == rule


@pytest.mark.parametrize("entry", ["~/code/widgets", "~/code/widgets/src", "~/code/widgets/.git/*", "~/code", "~/link"])
def test_a_sandbox_write_entry_over_or_in_a_clone_refuses(tmp_path: Path, home: Path, reach: dict, entry: str) -> None:
    clone = home / "code" / "widgets"
    (clone / "src").mkdir(parents=True)
    (clone / ".git").mkdir()
    (home / "link").symlink_to(clone / ".git")
    local = LocalConfig(clones={"widgets": clone}, sandbox_write=[entry])
    with pytest.raises(Refusal) as refused:
        sandbox.check_sandbox_read(local, reach["protected"])
    assert refused.value.rule == f"sandbox_write entry {entry} would open {clone}, which a hand must never write"


def test_a_sandbox_write_entry_in_a_linked_clones_real_folder_refuses(tmp_path: Path, home: Path, reach: dict) -> None:
    real = home / "real-widgets"
    (real / ".git").mkdir(parents=True)
    (home / "c").symlink_to(real)
    local = LocalConfig(clones={"widgets": home / "c"}, sandbox_write=[str(real / ".git")])
    with pytest.raises(Refusal) as refused:
        sandbox.check_sandbox_read(local, reach["protected"])
    assert refused.value.rule == f"sandbox_write entry {real / '.git'} would open {real}, which a hand must never write"


@pytest.mark.parametrize("entry", ["/tmp", "/tmp/*", "{tmp}/cache"])
def test_a_sandbox_write_entry_in_a_system_temp_folder_refuses(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    (tmp_path / "cache").mkdir()
    if entry.startswith("/tmp") and tmp_path.resolve().is_relative_to(Path("/tmp").resolve()):
        pytest.skip("the test's protected folders sit inside /tmp, so the never-write rule refuses first")
    monkeypatch.setattr(sandbox, "TEMP", SYSTEM_TEMP)
    local = LocalConfig(sandbox_write=[entry.format(tmp=tmp_path)])
    with pytest.raises(Refusal, match="^sandbox_write entry .* is or sits inside .*, where a hand could plant a link$"):
        sandbox.check_sandbox_read(local, reach["protected"])


@pytest.mark.parametrize("entry", ["~/plugin/deckhand", "~/plugin"])
def test_a_sandbox_write_entry_in_or_over_the_plugin_dir_refuses(
    tmp_path: Path, home: Path, reach: dict, entry: str
) -> None:
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [], (entry,))
    assert (
        refused.value.rule == f"sandbox_write entry {entry} would open {reach['plugin']}, which a hand must never write"
    )


def test_a_sandbox_write_entry_over_the_installed_plugin_refuses(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DECKHAND_PLUGIN_DIR")
    installed = Path(sandbox.__file__).resolve().parent.parent
    with pytest.raises(Refusal, match=f"would open {re.escape(str(installed))}, which a hand must never write"):
        sandbox.check_sandbox_read(LocalConfig(sandbox_write=[str(installed / "deckhand")]), reach["protected"])


def test_a_plugin_dir_holding_the_worktree_names_the_worktree(
    tmp_path: Path, home: Path, reach: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "clone" / ".worktrees" / "acme-7"
    monkeypatch.setenv("DECKHAND_PLUGIN_DIR", str(worktree))
    with pytest.raises(Refusal) as refused:
        check(tmp_path, reach, [])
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
    found = sandbox.suggested_reads({"PATH": f"{tools}{os.pathsep}/usr/bin"}, local, reach["protected"])
    assert found == [home / ".local" / "share" / "tool" / "1.0" / "bin"]


def test_setup_suggests_nothing_without_a_linked_path_program(tmp_path: Path, home: Path, reach: dict) -> None:
    program(reach["tools"] / "tool")
    assert sandbox.suggested_reads({"PATH": str(reach["tools"])}, LocalConfig(), reach["protected"]) == []
