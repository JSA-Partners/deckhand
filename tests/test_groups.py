from __future__ import annotations

from dataclasses import replace

from deckhand import groups
from deckhand.review import Finding

BASE = Finding("correctness", "P3", "a.py", 1, "A gap.", "Fill it.", "a.py:1", 0.9)


def test_a_chain_of_same_as_reaches_its_root():
    found = [BASE, replace(BASE, same_as=0), replace(BASE, same_as=1), BASE]
    assert groups.roots_of(found) == [0, 0, 0, 3]


def test_the_lead_is_the_most_severe_then_the_most_confident():
    found = [BASE, replace(BASE, severity="P1", confidence=0.4, same_as=0), replace(BASE, confidence=0.99, same_as=0)]
    assert groups.leads(found) == [1, 1, 1]
    found = [BASE, replace(BASE, confidence=0.99, same_as=0)]
    assert groups.leads(found) == [1, 1]
