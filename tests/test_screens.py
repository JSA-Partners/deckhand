from __future__ import annotations

from deckhand import screens


def item(severity: str, n: int, confidence: float = 0.9) -> dict:
    return {
        "severity": severity,
        "id": f"id{n}",
        "lens": "correctness",
        "path": "src/a.py",
        "line": n,
        "summary": f"Finding {n}.",
        "confidence": confidence,
    }


def test_clean_leaves_only_printable_lines_with_no_trailing_space():
    assert screens.clean(["one\r\n\x1b[31mtwo\x1b[0m\tthree  \n\n  ", "\x1b]8;;x\x07four\x00"]) == [
        "one",
        "two three",
        "four",
    ]
