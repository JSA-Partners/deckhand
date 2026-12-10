from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from deckhand.review import Finding


def roots_of(findings: list[Finding]) -> list[int]:
    found = []
    for index, finding in enumerate(findings):
        while finding.same_as is not None:
            index, finding = finding.same_as, findings[finding.same_as]
        found.append(index)
    return found


# A group is headed by its most severe member, then its most confident, and the head carries the settle.
def leads(findings: list[Finding]) -> list[int]:
    roots, lead = roots_of(findings), {}
    for n, root in enumerate(roots):
        best = lead.get(root, n)
        lead[root] = min(best, n, key=lambda i: (findings[i].severity, -findings[i].confidence, i))
    return [lead[root] for root in roots]
