from __future__ import annotations

from pathlib import Path

import pytest

from deckhand import config
from deckhand.config import LocalConfig
from deckhand.step import Refusal


def write_config(directory: Path, text: str) -> Path:
    path = directory / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_config_reads_clones_and_slot_cap(tmp_path):
    path = write_config(
        tmp_path,
        'slot_cap = 2\n\n[clones]\n"acme/widgets" = "/src/widgets"\n',
    )

    config = LocalConfig.load(path)

    assert config.clones == {"acme/widgets": Path("/src/widgets")}
    assert config.slot_cap == 2


def test_config_paths_expand_user(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = write_config(tmp_path, '[clones]\n"acme/widgets" = "~/code/widgets"\n')

    assert LocalConfig.load(path).clones == {"acme/widgets": tmp_path / "code" / "widgets"}


def test_slot_cap_must_be_positive(tmp_path):
    path = write_config(tmp_path, "slot_cap = 0\n")

    with pytest.raises(Refusal) as refused:
        LocalConfig.load(path)

    assert str(path) in refused.value.rule
    assert "slot_cap" in refused.value.rule


@pytest.mark.parametrize("text", ['slot_cap = "2"\n', "slot_cap = true\n"])
def test_slot_cap_must_be_an_integer(tmp_path, text):
    path = write_config(tmp_path, text)

    with pytest.raises(Refusal) as refused:
        LocalConfig.load(path)

    assert "slot_cap" in refused.value.rule


def test_a_toml_typo_names_its_line_and_column(tmp_path):
    path = write_config(tmp_path, "slot_cap = 2\nteam_key = = 1\n")

    with pytest.raises(Refusal) as refused:
        LocalConfig.load(path)

    assert refused.value.rule.startswith(f"{path}: not valid TOML: ")
    assert "line 2, column" in refused.value.rule


def test_an_unreadable_config_with_no_strerror_still_says_why(tmp_path, monkeypatch):
    path = write_config(tmp_path, "slot_cap = 2\n")

    def unreadable(*args, **kwargs):
        raise OSError("the disk went away")

    monkeypatch.setattr(Path, "open", unreadable)
    with pytest.raises(Refusal) as refused:
        LocalConfig.load(path)

    assert refused.value.rule == f"{path}: cannot be read: the disk went away"


def test_an_empty_clone_path_refuses(tmp_path):
    path = write_config(tmp_path, '[clones]\n"acme/widgets" = ""\n')

    with pytest.raises(Refusal) as refused:
        LocalConfig.load(path)

    assert refused.value.rule == f"{path}: clone acme/widgets is empty"


def test_unknown_key_refuses(tmp_path):
    path = write_config(tmp_path, "slot_capp = 2\n")

    with pytest.raises(Refusal) as refused:
        LocalConfig.load(path)

    assert str(path) in refused.value.rule
    assert "slot_capp" in refused.value.rule


def test_missing_file_gives_defaults(tmp_path):
    config = LocalConfig.load(tmp_path / "absent.toml")

    assert config.clones == {}
    assert config.slot_cap == 1


def test_config_reads_team_key_and_sandbox_write(tmp_path):
    path = write_config(tmp_path, 'team_key = "ACME"\nsandbox_write = ["~/.cache/uv"]\n')

    config = LocalConfig.load(path)

    assert (config.team_key, config.sandbox_write) == ("ACME", ["~/.cache/uv"])


def test_team_key_and_sandbox_write_default_empty(tmp_path):
    config = LocalConfig.load(tmp_path / "missing.toml")

    assert (config.team_key, config.sandbox_write) == ("", [])


def test_sandbox_write_must_be_strings(tmp_path):
    path = write_config(tmp_path, "sandbox_write = [1]\n")

    with pytest.raises(Refusal, match="sandbox_write must be a list of strings"):
        LocalConfig.load(path)


@pytest.mark.parametrize("entry", ["~nobody/x", "~nosuchuserzz/x", "~nobody/../../.zshrc", "x/~/y", "cache"])
@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_not_under_slash_or_tilde_slash_refuses(key, entry):
    with pytest.raises(Refusal) as refused:
        config.check_entries(LocalConfig(**{key: [entry]}))
    assert refused.value.rule == f"{key} entry {entry!r} is not an absolute path"


@pytest.mark.parametrize("entry", ["/opt/../opt/cache", "/tmp/../Users/acme/.ssh", "~/..", "~/x/../.ssh/*"])
@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_with_a_parent_segment_refuses(key, entry):
    with pytest.raises(Refusal) as refused:
        config.check_entries(LocalConfig(**{key: [entry]}))
    assert refused.value.rule == f"{key} entry {entry!r} has a .. segment"


CONTROLLED = ["/tmp/x\x00y", "/opt/a\nb", "~/\tcache", "/opt/cache\x1f", "/opt/\x7f", "~\n", "a\x00/../b"]


@pytest.mark.parametrize("entry", CONTROLLED)
@pytest.mark.parametrize("key", ["sandbox_read", "sandbox_write"])
def test_an_entry_with_a_control_character_refuses(key, entry):
    with pytest.raises(Refusal) as refused:
        config.check_entries(LocalConfig(**{key: [entry]}))
    assert refused.value.rule == f"{key} entry {entry!r} holds a control character"


@pytest.mark.parametrize("entry", ["/opt/cache", "~", "~/", "~/.cache/uv", "/opt/..cache", "/opt/cache.."])
def test_an_entry_under_slash_or_tilde_slash_passes(entry):
    config.check_entries(LocalConfig(sandbox_read=[entry], sandbox_write=[entry]))


def test_sandbox_read_stays_as_written(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/home/acme")
    path = write_config(tmp_path, 'sandbox_read = ["~/.cargo", "/opt/sdk"]\n')

    assert LocalConfig.load(path).sandbox_read == ["~/.cargo", "/opt/sdk"]


def test_sandbox_read_must_be_strings(tmp_path):
    path = write_config(tmp_path, 'sandbox_read = "~/.cargo"\n')

    with pytest.raises(Refusal, match="sandbox_read must be a list of strings"):
        LocalConfig.load(path)


def test_local_reads_the_config_dir_from_the_environment(tmp_path, monkeypatch):
    write_config(tmp_path, 'team_key = "ACME"\n')
    monkeypatch.setenv("DECKHAND_CONFIG_DIR", str(tmp_path))

    assert config.config_dir() == tmp_path
    assert config.local().team_key == "ACME"


def test_config_reads_team_ids(tmp_path):
    path = write_config(tmp_path, 'team_key = "ACME"\n\n[teams]\nACME = "team-1"\n')

    assert LocalConfig.load(path).teams == {"ACME": "team-1"}


def test_team_ids_must_be_strings(tmp_path):
    path = write_config(tmp_path, "[teams]\nACME = 1\n")

    with pytest.raises(Refusal, match="teams.ACME must be a team id string"):
        LocalConfig.load(path)


def test_operator_defaults_to_empty_and_reads_a_slug(tmp_path):
    assert LocalConfig.load(write_config(tmp_path, "slot_cap = 1\n")).operator == ""
    assert LocalConfig.load(write_config(tmp_path, 'operator = "ana-2"\n')).operator == "ana-2"


def test_source_names_the_deckhand_clone(tmp_path):
    assert LocalConfig.load(write_config(tmp_path, "slot_cap = 1\n")).source is None
    assert LocalConfig.load(write_config(tmp_path, 'source = "~/deckhand"\n')).source == Path("~/deckhand").expanduser()
    with pytest.raises(Refusal, match="source must be a path string"):
        LocalConfig.load(write_config(tmp_path, "source = 1\n"))


def test_tabs_open_unless_the_config_turns_them_off(tmp_path):
    assert LocalConfig.load(write_config(tmp_path, "slot_cap = 1\n")).open_tabs is True
    assert LocalConfig.load(write_config(tmp_path, "open_tabs = false\n")).open_tabs is False
    with pytest.raises(Refusal, match="open_tabs must be true or false"):
        LocalConfig.load(write_config(tmp_path, 'open_tabs = "no"\n'))


@pytest.mark.parametrize("value", ['"Ana"', '"2ana"', '"ana.b"', '"ana b"', f'"a{"b" * 32}"', "7"])
def test_operator_must_be_a_lowercase_slug(tmp_path, value):
    path = write_config(tmp_path, f"operator = {value}\n")

    with pytest.raises(Refusal) as refused:
        LocalConfig.load(path)

    assert refused.value.rule == f"{path}: operator must be a lowercase slug of at most 32 characters"
