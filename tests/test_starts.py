from __future__ import annotations

import pytest

from deckhand import queue, starts

BAD_KEY = "\x1b[2mclaude --bg\x1b[0m\n\x1b[31mError:\x1b[0m Invalid API key sk-ant-test-0123456789\r\n\n"


def test_a_start_error_is_its_last_line_with_no_escape_or_environment_value(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-0123456789")
    assert starts.clean(BAD_KEY) == "Error: Invalid API key [redacted]"


def test_a_long_start_error_is_cut_to_its_limit():
    line = starts.clean("word " * 60)
    assert len(line) <= starts.LONGEST and line.endswith("...")


def test_a_hand_is_asked_about_only_from_its_third_failed_start():
    rows = {f"{starts.FAILED}hand-ACME-1": {"count": 2, "line": "Error: Invalid API key", "label": "ACME-1"}}
    assert starts.items(rows, {"hand-ACME-1"}) == []
    rows[f"{starts.FAILED}hand-ACME-1"]["count"] = 3
    assert starts.items(rows, set()) == []
    [item] = starts.items(rows, {"hand-ACME-1"})
    assert (item.kind, item.ref, item.state, item.next) == (starts.KIND, "ACME-1", queue.ASKS, [])
    assert item.lines == [
        "ACME-1 failed to start 3 times: Error: Invalid API key",
        "deckhand keeps retrying; the cause is outside deckhand",
    ]
