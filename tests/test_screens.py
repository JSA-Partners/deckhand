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


def test_sure_p1_and_p2_come_first_and_minor_then_doubtful_are_left_to_fold():
    must, rest = screens.ranked([item("P3", 1), item("P2", 2, 0.2), item("P2", 3), item("P1", 4)])
    assert [line.split()[2] for line in must] == ["id4", "id3"]
    assert rest[0].startswith("- P3 id1") and rest[1].startswith("- doubtful P2 id2")


def test_fold_keeps_every_must_line_and_counts_what_it_folds():
    must = [f"m{n}" for n in range(10)]
    assert screens.fold(must, ["r1", "r2"]) == [*must, "and 2 more"]
    assert screens.fold(["m"], [f"r{n}" for n in range(9)]) == ["m", *(f"r{n}" for n in range(6)), "and 3 more"]
    assert screens.fold(["m"], ["r1", "r2"]) == ["m", "r1", "r2"]
