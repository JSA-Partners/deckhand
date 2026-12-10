from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deckhand import commands, process
from deckhand.commands import Command, environment, missing_rule, run

plain = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,20}", fullmatch=True)
secrets = st.builds(lambda name, suffix: name + suffix, plain, st.sampled_from(process.SECRET_SUFFIXES))
names = st.one_of(plain, secrets, plain.map(lambda name: f"ANTHROPIC_{name}"), st.just("SSH_AUTH_SOCK"))


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "GH_TOKEN", "AWS_SECRET", "DB_PASSWORD", "SSH_AUTH_SOCK"])
def test_a_scrubbed_command_sees_no_secret_and_no_agent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str):
    monkeypatch.setenv(name, "x")
    out = run(Command("tier_tools.4", f'printf %s "${{{name}-unset}}"', tmp_path))
    assert out.tail.strip() == "unset"


def test_a_plain_check_keeps_its_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("DB_PASSWORD", "x")
    assert run(Command("checks", 'printf %s "$DB_PASSWORD"', tmp_path, scrubbed=False)).tail.strip() == "x"
    monkeypatch.setenv("MY_KEY_ID", "kept")
    assert run(Command("model.check", 'printf %s "$MY_KEY_ID"', tmp_path)).tail.strip() == "kept"


def test_extra_names_reach_the_command_as_variables_not_text(tmp_path: Path):
    extra = {"DECKHAND_INVARIANT": "$(echo pwned)"}
    out = run(Command("model.check", 'printf %s "$DECKHAND_INVARIANT"', tmp_path, extra))
    assert out.tail.strip() == "$(echo pwned)"


def test_a_command_the_shell_cannot_find_is_missing(tmp_path: Path):
    out = run(Command("tier_tools.4", "no-such-tool-deckhand", tmp_path))
    assert out.missing and not out.passed
    assert missing_rule(out, "widgets") == (
        "the command for tier_tools.4 in .claude/deckhand.toml of clone widgets "
        "was not found (exit 127); install its tool or fix the key"
    )


def test_expect_names_the_codes_that_pass(tmp_path: Path):
    assert run(Command("model.check", "exit 12", tmp_path, expect=(12,))).passed
    assert not run(Command("model.check", "exit 150", tmp_path, expect=(12,))).passed


@given(held=st.dictionaries(names, st.just("x")))
def test_the_scrubbed_environment_holds_no_secret(held: dict[str, str]):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "environ", held)
        kept = environment({}, scrubbed=True)
    assert not [name for name in kept if process.secret(name) or name == "SSH_AUTH_SOCK"]


def test_the_tail_keeps_the_last_lines_and_redacts_tokens(tmp_path: Path):
    out = run(Command("checks", "seq 30; echo token ghp_abc123secret >&2; exit 1", tmp_path, scrubbed=False))
    lines = out.tail.splitlines()
    assert not out.passed and len(lines) == commands.TAIL_LINES + 1
    assert lines[-1] == "token [redacted]" and "ghp_" not in out.tail


def test_each_tail_line_is_capped_in_length(tmp_path: Path):
    out = run(Command("checks", "head -c 5000 /dev/zero | tr '\\0' x; echo; echo short; exit 1", tmp_path))
    lines = out.tail.splitlines()
    assert lines == ["x" * commands.LINE + commands.CUT.format(commands.LINE), "short"]


def test_commands_run_on_the_trusted_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    temp = tmp_path / "temp"
    temp.mkdir()
    (temp / "git").write_text("#!/bin/sh\necho planted\n")
    (temp / "git").chmod(0o755)
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("PATH", f"{temp}{os.pathsep}{os.environ['PATH']}")
    assert run(Command("checks", "git --version", tmp_path, scrubbed=False)).tail.startswith("git version")


def test_a_timeout_stops_every_process_the_command_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(commands, "TIMEOUT", 1)
    marker = tmp_path / "marker"
    script = f"cd '{tmp_path}' && sh -c 'sleep 2 && touch marker' && true"
    out = run(Command("checks", script, tmp_path, scrubbed=False))
    assert (out.code, out.tail) == (-1, "timed out after 1 seconds")
    time.sleep(2.5)
    assert not marker.exists()


def test_an_interrupted_caller_stops_every_process_the_command_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    marker = tmp_path / "marker"

    def interrupted(self: subprocess.Popen[str], *args: object, **kwargs: object) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
    script = f"cd '{tmp_path}' && sh -c 'sleep 0.5 && touch marker' && true"
    with pytest.raises(KeyboardInterrupt):
        run(Command("checks", script, tmp_path, scrubbed=False))
    time.sleep(1)
    assert not marker.exists()


def test_an_interrupt_after_the_command_exited_reaches_the_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def exited_then_interrupted(self: subprocess.Popen[str], *args: object, **kwargs: object) -> object:
        os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", exited_then_interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(Command("checks", "exit 0", tmp_path, scrubbed=False))


def test_output_cut_short_says_how_much_was_left_out(tmp_path: Path):
    script = "for n in $(seq 1 25); do echo line$n; done; printf '%0500d\\n' 0"
    out = run(Command("checks", script, tmp_path, scrubbed=False))
    lines = out.tail.splitlines()
    assert lines[0] == "(6 earlier lines not shown)"
    assert lines[1] == "line7"
    assert lines[-1] == "0" * commands.LINE + " (line cut at 400 characters)"


def test_output_that_fits_is_shown_whole(tmp_path: Path):
    out = run(Command("checks", "echo one; echo two", tmp_path, scrubbed=False))
    assert out.tail.splitlines() == ["one", "two"]
