from __future__ import annotations

RETRY_AFTER, RETRY_CAP = 60.0, 900.0


def wait(tries: int) -> float:
    return min(RETRY_AFTER * 2 ** (tries - 1), RETRY_CAP)
