from __future__ import annotations

import json
from dataclasses import replace

from deckhand import checks, reminder, review, settle, signoff, versions
from deckhand.features import Feature
from deckhand.records import Record
from deckhand.summary import parse_summary
from tests.test_step_review import SETTLED

STORY = {"id": "s1", "identifier": "ACME-1", "title": "Charge each order once", "labels": ["api", "web"], "team": "t"}
FEATURE = Feature({"id": "p1", "name": "Checkout"})
URL = "https://github.com/acme/widgets/pull/7"
INTENTS = [
    {"title": "Retries reuse the idempotency key", "lines": ["one charge per order"]},
    {"title": "The proxy forwards the key", "lines": []},
]


class Repos:
    def repository_labels(self, team: str) -> list[str]:
        return ["api", "web"]


def summarized(head: str = "c2") -> Record:
    made = {"intents": INTENTS, "new_here": [], "screenshots": [], "state_diagram": None, "to_check": []}
    return signoff.summary_record("s1", head, parse_summary(json.dumps(made)))


def checked(passed: bool = True, commands: list[str] | None = None, head: str = "c2") -> Record:
    data = {"head": head, "passed": passed, "commands": ["uv run pytest"] if commands is None else commands}
    data |= {} if passed else {"command": "uv run pytest", "tail": "FAILED test_orders\n\x1b[31mboom\x1b[0m\n"}
    return Record(checks.KIND, "s1", head, "agent:checks", data)


def found(repo: str, path: str, line: int, severity: str, title: str, answer: str) -> dict:
    item = {"lens": "correctness", "severity": severity, "path": path, "line": line, "summary": f"{title}.", "fix": "f"}
    item |= {"evidence": "e", "confidence": 0.9, "repo": repo, "settle": SETTLED | {"title": title, "answer": answer}}
    return item


def settled(*items: tuple[dict, str, bool]) -> list[Record]:
    parsed = review.parse_findings(json.dumps([item for item, _, _ in items]))
    findings = [replace(f, repo=item["repo"]) for f, (item, _, _) in zip(parsed, items, strict=True)]
    round = review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "hash1", findings, "c2")
    held = [round]
    for saved, (item, reason, unfixed) in zip(round.data["findings"], items, strict=True):
        data = {"answer": item["settle"]["answer"], "reason": reason, "by": "agent"}
        held.append(
            Record(
                review.DECISION, saved["id"], "hash1", settle.AUTHOR, data | ({"left_unfixed": True} if unfixed else {})
            )
        )
    return held


def lines(*records: Record, url: str = URL) -> list[str]:
    return reminder.chat(Repos(), FEATURE, STORY, [summarized(), *records], "c2", url)


def test_the_reminder_lines():
    accepted = (found("api", "server.go", 54, "P3", "trailing JSON", "Accept"), "cheap to fix", False)
    declined = (found("web", "vite.config.ts", 4, "P2", "proxy port", "Decline"), "out of scope", False)
    shown = lines(checked(), *settled(accepted, declined))
    assert shown[0].startswith("ACME-1 Charge each order once") and "Checkout" in shown[0]
    assert "api and web" in shown[1]
    assert "- Retries reuse the idempotency key" in shown and "- The proxy forwards the key" in shown
    assert "checks: passed at this head" in shown
    digest = shown.index("2 settled by the agent: 1 accepted, 1 declined")
    assert shown[digest + 1 : digest + 3] == [
        "- accepted P3 api server.go:54: trailing JSON (cheap to fix)",
        "- declined P2 web vite.config.ts:4: proxy port (out of scope)",
    ]
    assert shown[-1] == "Pull request: https://github.com/acme/widgets/pull/7"


def test_the_reminder_says_no_checks_configured_for_an_empty_check_list():
    shown = lines(checked(commands=[]))
    assert "checks: none configured" in shown and "checks: passed at this head" not in shown


def test_the_reminder_says_what_failed_and_its_tail_copy_safe():
    shown = lines(checked(passed=False))
    start = shown.index("checks: uv run pytest failed")
    assert shown[start + 1 : start + 3] == ["FAILED test_orders", "boom"]
    assert all(line.isprintable() for line in shown)


def test_the_checks_lines_stand_alone_for_a_dialog_that_is_not_the_reminder():
    assert reminder.checks([checked(passed=False)], STORY, "c2")[0] == "checks: uv run pytest failed"


def test_a_story_with_many_decisions_names_five_and_counts_the_rest():
    items = [{"item": f"Item {n}?", "draft": f"d{n}"} for n in range(7)]
    stub = Record("stub", "s1", "v", "agent:stories", {"decisions": items})
    answered = [
        Record(
            "decision-item",
            versions.item_subject(i["item"]),
            versions.item_version(i["item"], i["draft"]),
            "person:s",
            {"answer": i["draft"]},
        )
        for i in items
    ]
    purpose = lines(stub, *answered)[0]
    assert "Item 4: d4" in purpose and "Item 5" not in purpose and purpose.endswith("; and 2 more")


def test_a_story_with_five_decisions_has_no_count():
    items = [{"item": f"Item {n}?", "draft": f"d{n}"} for n in range(5)]
    stub = Record("stub", "s1", "v", "agent:stories", {"decisions": items})
    answered = [
        Record(
            "decision-item",
            versions.item_subject(i["item"]),
            versions.item_version(i["item"], i["draft"]),
            "person:s",
            {"answer": i["draft"]},
        )
        for i in items
    ]
    assert lines(stub, *answered)[0].endswith("Item 4: d4")


def test_the_reminder_says_checks_have_not_run_at_this_head():
    assert "checks: not run at this head" in lines(checked(head="c1"))


def test_the_digest_lists_accepts_left_open_past_the_cap():
    accepted = (found("api", "server.go", 54, "P3", "trailing JSON", "Accept"), "cheap to fix", False)
    declined = (found("web", "vite.config.ts", 4, "P2", "proxy port", "Decline"), "out of scope", False)
    left = (found("api", "server.go", 90, "P2", "slow retry", "Accept"), "worth a story", True)
    shown = lines(checked(), *settled(accepted, declined, left))
    digest = shown.index("3 settled by the agent: 1 accepted, 1 declined, 1 left open")
    assert shown[digest + 3] == "- left open P2 api server.go:90: slow retry (worth a story)"


def test_a_grouped_finding_is_one_line_under_its_head():
    head = found("api", "server.go", 54, "P3", "trailing JSON", "Accept")
    member = {k: v for k, v in found("api", "server.go", 55, "P3", "same cause", "Accept").items() if k != "settle"}
    findings = review.parse_findings(json.dumps([head, member | {"same_as": 0}]))
    round = review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "hash1", findings, "c2")
    data = {"answer": "Accept", "reason": "cheap to fix", "by": "agent"}
    decided = [Record(review.DECISION, f["id"], "hash1", settle.AUTHOR, data) for f in round.data["findings"]]
    assert "1 settled by the agent: 1 accepted, 0 declined" in lines(checked(), round, *decided)


def test_a_persons_decision_is_not_the_agents():
    accepted = (found("api", "server.go", 54, "P3", "trailing JSON", "Accept"), "cheap to fix", False)
    held = settled(accepted)
    person = Record(review.DECISION, held[1].subject, "hash1", "person:sess", {"answer": "Decline"})
    assert not any("settled by the agent" in line for line in lines(checked(), *held, person))


def test_the_decisions_a_story_carries_are_named_with_its_purpose():
    item, draft = "Retry how often?", "Three times"
    stub = Record("stub", "s1", "v", "agent:stories", {"decisions": [{"item": item, "draft": draft}]})
    version = versions.item_version(item, draft)
    answered = Record("decision-item", versions.item_subject(item), version, "person:sess", {"answer": draft})
    assert lines(stub, answered)[0].endswith("; decided: Retry how often: Three times")


def test_no_pull_request_leaves_no_link_line():
    assert not any(line.startswith("Pull request") for line in lines(checked(), url=""))


def clean_round() -> Record:
    return review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "hash1", [], "c2")


def test_a_clean_branch_round_says_nothing_found():
    assert "branch review: Nothing found." in lines(checked(), clean_round())


def test_no_branch_round_says_nothing_of_findings():
    assert not any(line.startswith("branch review") for line in lines(checked()))
