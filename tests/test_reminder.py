from __future__ import annotations

import json
from dataclasses import replace

import pytest

from deckhand import asks, checks, gaps, reminder, review, seeding, settle, signoff, versions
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


def test_the_reminder_names_a_crossing_that_checks_left_without_a_contract_test():
    line = "no contract test between api and web; web declares no [contract] table"
    record = checked()
    record = replace(record, data=record.data | {"untested": [line]})
    assert reminder.checks([record], STORY, "c2") == ["checks: passed at this head", f"checks: {line}"]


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


def denied(tool: str, command: str, reason: str, event: str = "PermissionDenied") -> Record:
    return gaps.record("s1", event, tool, command, reason)


def test_each_classifier_denial_is_one_line_with_tool_short_command_and_category():
    shown = lines(
        checked(),
        denied("Bash", "git rm -q src/env.d.ts", "[Destructive or Unwanted Actions]"),
        denied("WebFetch", "", "Auto mode could not evaluate this action and is blocking it for safety"),
    )
    start = shown.index("denied by the auto mode classifier:")
    assert shown[start + 1 : start + 3] == [
        "- Bash: git rm (Destructive or Unwanted Actions)",
        "- WebFetch (no verdict)",
    ]


def test_a_denial_line_never_shows_a_path_or_a_secret():
    command = "cd /Users/me/work && GH_TOKEN=ghp_abcdef0123456789 curl -H 'Authorization: Bearer xyz' https://x.io/a"
    shown = lines(checked(), denied("Bash", command, "Classifier unavailable"))
    line = shown[shown.index("denied by the auto mode classifier:") + 1]
    assert line == "- Bash: cd, curl (classifier unavailable)"


def test_the_same_short_command_denied_twice_is_one_line_with_a_count():
    shown = lines(
        checked(),
        denied("Bash", "git rm a.ts", "[Irreversible Local Destruction]"),
        denied("Bash", "git rm b.ts", "[Irreversible Local Destruction]"),
    )
    assert "- Bash: git rm (Irreversible Local Destruction), 2 times" in shown


def test_a_permission_prompt_is_no_classifier_denial():
    shown = lines(checked(), denied("Bash", "git push", "", event="PermissionRequest"))
    assert "denied by the auto mode classifier:" not in shown


def test_a_free_form_reason_is_never_shown():
    shown = lines(checked(), denied("Bash", "make", "the user said no to /Users/me/secret.txt"))
    assert "- Bash: make (no category given)" in shown


def built(sha: str | None = "r1", head: str = "c2") -> Record:
    hunks = [{"path": "f.txt", "reason": "contract site"}]
    return Record(signoff.TUICR, "s1", head, "agent:signoff", {"head": head, "base": "b0", "sha": sha, "hunks": hunks})


def said(*records: Record) -> list[str]:
    return lines(checked(), *records)


def test_the_reminder_says_how_many_reasons_were_seeded() -> None:
    assert "tuicr: 1 reason is seeded as a comment" in said(
        built(), Record(seeding.KIND, "s1", "r1", "e", {"seeded": 1})
    )


def test_the_reminder_says_comments_were_not_seeded_and_why() -> None:
    skipped = Record(seeding.KIND, "s1", "r1", "e", {"seeded": 0, "why": "tuicr is not installed"})
    assert "tuicr comments were not seeded: tuicr is not installed" in said(built(), skipped)
    assert "tuicr comments were not seeded: the engine has not seeded them yet" in said(built())


def test_the_reminder_says_nothing_of_seeding_without_a_review_commit_at_this_head() -> None:
    assert not any("seeded" in line for line in said(built(head="c1")))


def denial_line(command: str, reason: str = "[Data Exfiltration]") -> str:
    shown = lines(checked(), denied("Bash", command, reason))
    return shown[shown.index("denied by the auto mode classifier:") + 1]


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("cat credentials", "- Bash: cat (Data Exfiltration)"),
        ("echo hunter2", "- Bash: echo (Data Exfiltration)"),
        ("cd src && npm publish", "- Bash: cd, npm publish (Data Exfiltration)"),
        ("cat <<EOF > notes\nsecret words; more | private\nEOF", "- Bash: cat (Data Exfiltration)"),
        ("'my secret' arg", "- Bash (Data Exfiltration)"),
    ],
)
def test_a_denial_shows_no_argument_of_any_command(command: str, shown: str):
    assert denial_line(command) == shown


def test_a_bracket_later_in_a_reason_is_no_category():
    assert denial_line("make", "blocked because [secret value] was seen").endswith("(no category given)")


STDERR = (
    "<sandbox_violations>\ndeny network-outbound example.com:443 (not in this command's allowed_domains)\n"
    "deny file-write-create /Users/me/secret/x.txt\n</sandbox_violations>"
)


def test_a_sandbox_refusal_is_its_own_line_with_the_short_command_and_what_was_denied():
    refused = gaps.violation("s1", "cd /Users/me && curl -sI https://example.com", STDERR)
    assert refused is not None
    shown = lines(checked(), refused)
    start = shown.index(gaps.REFUSED)
    assert shown[start + 1 :][:1] == ["- Bash: cd, curl (network-outbound example.com:443, file-write-create)"]
    assert "/Users/me" not in "\n".join(shown)


def test_the_digest_lists_a_p1_the_agent_fixed_and_what_it_touches():
    fixed = found("api", "server.go", 9, "P1", "empty cart", "Accept") | {
        "changes_delivery": True,
        "touches": "Contract: returns 400",
    }
    [round, _] = settled((fixed, "", False))
    shown = lines(checked(), round)
    digest = shown.index("1 settled by the agent: 1 accepted, 0 declined")
    reason = SETTLED["reason"]
    assert shown[digest + 1] == f"- accepted P1 api server.go:9: empty cart ({reason}); touches: Contract: returns 400"


def test_a_p1_waiting_for_the_person_is_not_settled_by_the_agent():
    asked = found("api", "server.go", 9, "P1", "empty cart", "Accept")
    [round, _] = settled((asked, "", False))
    id = round.data["findings"][0]["id"]
    proposal = asks.proposal_record(id, "hash1", "why", "Accept", "empty cart")
    assert not any("settled by the agent" in line for line in lines(checked(), round, proposal))
