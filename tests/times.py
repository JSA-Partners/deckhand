from __future__ import annotations

from deckhand import learning


def without_times(writes: list[tuple]) -> list[tuple]:
    return [w for w in writes if w[2:3] != (learning.QUEUE_TIME,)]
