from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

MARK = " (Recommended)"
MIN_OPTIONS, MAX_OPTIONS = 2, 4
NONCE = re.compile(r"[0-9a-f]{8}")
RECOMMENDED = re.compile(r"\brecommended\b", re.IGNORECASE)


def valid_nonce(nonce: str) -> bool:
    return NONCE.fullmatch(nonce) is not None


@dataclass(frozen=True)
class Question:
    nonce: str
    header: str
    text: str
    options: list[str]
    kind: str = ""
    subject: str = ""
    descriptions: tuple[str, ...] = ()


def build(
    kind: str,
    subject: str,
    text: str,
    options: list[str],
    descriptions: list[str] | None,
    header: str,
    recommended: str = "",
    reason: str = "",
) -> Question:
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise ValueError(f"the question dialog shows {MIN_OPTIONS} to {MAX_OPTIONS} options, not {len(options)}")
    said = list(descriptions or [""] * len(options))
    shown = list(options)
    if recommended:
        if recommended not in shown:
            raise ValueError(f"the recommended option {recommended!r} is not one of {', '.join(shown)}")
        at = shown.index(recommended)
        shown = [recommended + MARK, *shown[:at], *shown[at + 1 :]]
        said = [reason, *said[:at], *said[at + 1 :]]
    return Question(secrets.token_hex(4), header, text, shown, kind, subject, tuple(said))


def as_tool_input(q: Question) -> dict:
    descriptions = q.descriptions or ("",) * len(q.options)
    return {
        "questions": [
            {
                "question": q.text,
                "header": q.header,
                "options": [
                    {"label": label, "description": description}
                    for label, description in zip(q.options, descriptions, strict=True)
                ],
                "multiSelect": False,
            }
        ]
    }
