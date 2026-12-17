from __future__ import annotations

import json
from dataclasses import replace

import pytest

from deckhand import asks, checks, gaps, reminder, review, screen, seeding, seen, settle, signoff, versions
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


def later_round(n: int = 2) -> Record:
    return review.round_record("s1", "branch", review.RoundPlan(n, False, ""), f"hash{n}", [], "c2")


def lines(*records: Record, url: str = URL) -> list[str]:
    return reminder.chat(Repos(), FEATURE, STORY, [summarized(), *records], "c2", url)


def test_the_reminder_lines():
    accepted = (found("api", "server.go", 54, "P3", "trailing JSON", "Accept"), "cheap to fix", False)
    declined = (found("web", "vite.config.ts", 4, "P2", "proxy port", "Decline"), "out of scope", False)
    shown = lines(checked(), *settled(accepted, declined), later_round())
    assert shown[0].startswith("ACME-1 Charge each order once") and "Checkout" in shown[0]
    assert "api and web" in shown[1]
    assert (
        "- Retries reuse the idempotency key: one charge per order" in shown and "- The proxy forwards the key" in shown
    )
    assert "checks: passed at this head" in shown
    eye = shown.index(reminder.EYE)
    assert shown[eye + 1 : eye + 3] == [
        "- In web vite.config.ts:4: proxy port (P2). The agent decided against a fix: out of scope.",
        "The agent settled 1 minor finding: 1 accepted. Ask to see them.",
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


def decided(*items: dict) -> Record:
    return Record("stub", "s1", "v", "agent:stories", {"decisions": list(items)})


def numbered(count: int) -> list[dict]:
    return [{"item": f"Item {n}?", "draft": f"d{n}"} for n in range(count)]


MORE = "Ask to see them."


def test_a_story_with_many_decisions_names_three_and_counts_the_rest():
    shown = lines(decided(*numbered(7)))
    at = shown.index(reminder.DECIDED)
    assert shown[at + 1 : at + 4] == ["- Item 0: d0", "- Item 1: d1", "- Item 2: d2"]
    assert shown[at + 4] == f"Left out here: 4 more decisions. {MORE}"


def test_a_story_with_three_decisions_has_no_count():
    assert not any(MORE in line for line in lines(decided(*numbered(3))))


def test_a_story_that_joined_after_the_approval_shows_every_decision():
    late = Record(versions.ADDED, "s1", "v", "agent:stories", {versions.LATE: True})
    shown = lines(decided(*numbered(7)), late)
    assert "- Item 6: d6" in shown and not any(MORE in line for line in shown)


def rank_of(line: str, shown: list[str]) -> int:
    return screen.ranks(shown)[shown.index(line)]


def test_only_decisions_the_person_never_approved_outlast_a_long_dialog():
    late = Record(versions.ADDED, "s1", "v", "agent:stories", {versions.LATE: True})
    for records, rank in (([], screen.REST), ([late], screen.KEPT)):
        shown = lines(decided(*numbered(2)), *records)
        assert [rank_of(line, shown) for line in (reminder.DECIDED, "- Item 1: d1")] == [rank, rank]


def test_a_long_answer_is_cut_to_its_first_sentence_and_counted():
    item = {"item": "Which files?", "draft": "Only the named ones. With none it prints a usage message."}
    shown = lines(decided(item))
    at = shown.index("- Which files: Only the named ones ...")
    assert shown[at + 1] == f"Left out here: the rest of 1 line cut short above. {MORE}"


def test_every_customer_data_answer_shows_in_full():
    items = [{"item": f"Data {n}?", "draft": f"Keep it. For {n} years.", "customer_data": True} for n in range(5)]
    shown = lines(decided(*items))
    at = shown.index(reminder.CUSTOMER)
    assert shown[at + 1 : at + 6] == [f"- Data {n}: Keep it. For {n} years." for n in range(5)]


def test_intents_past_three_are_counted():
    made = {"intents": [{"title": f"Part {n}", "lines": []} for n in range(5)], "new_here": [], "screenshots": []}
    summary = parse_summary(json.dumps(made | {"state_diagram": None, "to_check": []}))
    shown = reminder.chat(Repos(), FEATURE, STORY, [signoff.summary_record("s1", "c2", summary)], "c2", "")
    assert "- Part 2" in shown and "- Part 3" not in shown and f"Left out here: 2 more changes. {MORE}" in shown


def test_a_second_look_says_what_changed_and_repeats_nothing():
    old = (found("web", "vite.config.ts", 4, "P2", "proxy port", "Decline"), "out of scope", False)
    new = (found("api", "server.go", 9, "P2", "slow retry", "Accept"), "cheap", False)
    stub = decided(*numbered(5), {"item": "Emails?", "draft": "Delete them", "customer_data": True})
    first = lines(checked(), stub, *settled(old))
    looked = seen.Seen("c1", frozenset(first), ["Changed since you last looked, at c1:", "- 9a8b7c6 fix: retry once"])
    records = [summarized(), checked(), stub, *settled(old, new), later_round()]
    assert reminder.chat(Repos(), FEATURE, STORY, records, "c2", URL, looked) == [
        "ACME-1 Charge each order once, a story of Checkout",
        "Changed since you last looked, at c1:",
        "- 9a8b7c6 fix: retry once",
        "checks: passed at this head",
        reminder.EYE,
        "- In api server.go:9: slow retry (P2). The agent agreed to fix it: cheap.",
        reminder.FULL,
    ]


def test_the_reminder_says_checks_have_not_run_at_this_head():
    assert "checks: not run at this head" in lines(checked(head="c1"))


def test_the_digest_lists_accepts_left_open_past_the_cap():
    accepted = (found("api", "server.go", 54, "P3", "trailing JSON", "Accept"), "cheap to fix", False)
    declined = (found("web", "vite.config.ts", 4, "P2", "proxy port", "Decline"), "out of scope", False)
    left = (found("api", "server.go", 90, "P2", "slow retry", "Accept"), "worth a story", True)
    shown = lines(checked(), *settled(accepted, declined, left))
    assert "- In api server.go:90: slow retry (P2). The agent left it as it is: worth a story." in shown


def test_a_nit_left_open_is_counted_as_left_open():
    left = (found("api", "server.go", 90, "P3", "slow retry", "Accept"), "worth a story", True)
    assert any(
        line.startswith("The agent settled 1 minor finding: 1 left open. ") for line in lines(checked(), *settled(left))
    )


def test_the_findings_screen_lists_every_settled_finding():
    accepted = (found("api", "server.go", 54, "P3", "trailing JSON", "Accept"), "cheap to fix", False)
    assert reminder.settled([*settled(accepted), later_round()], "s1") == [
        "1 settled by the agent: 1 accepted, 0 declined",
        "- In api server.go:54: trailing JSON (P3). The agent agreed to fix it: cheap to fix.",
    ]


def test_a_grouped_finding_is_one_line_under_its_head():
    head = found("api", "server.go", 54, "P3", "trailing JSON", "Accept")
    member = {k: v for k, v in found("api", "server.go", 55, "P3", "same cause", "Accept").items() if k != "settle"}
    findings = review.parse_findings(json.dumps([head, member | {"same_as": 0}]))
    round = review.round_record("s1", "branch", review.RoundPlan(1, False, ""), "hash1", findings, "c2")
    data = {"answer": "Accept", "reason": "cheap to fix", "by": "agent"}
    decided = [Record(review.DECISION, f["id"], "hash1", settle.AUTHOR, data) for f in round.data["findings"]]
    shown = lines(checked(), round, *decided, later_round())
    assert "The agent settled 1 minor finding: 1 accepted. Ask to see them." in shown


def test_a_persons_decision_is_not_the_agents():
    accepted = (found("api", "server.go", 54, "P3", "trailing JSON", "Accept"), "cheap to fix", False)
    held = settled(accepted)
    person = Record(review.DECISION, held[1].subject, "hash1", "person:sess", {"answer": "Decline"})
    assert not any("agent" in line for line in lines(checked(), *held, person))


def test_the_decisions_a_story_carries_are_named_with_its_purpose():
    item, draft = "Retry how often?", "Three times"
    stub = Record("stub", "s1", "v", "agent:stories", {"decisions": [{"item": item, "draft": draft}]})
    version = versions.item_version(item, draft)
    answered = Record("decision-item", versions.item_subject(item), version, "person:sess", {"answer": draft})
    assert "- Retry how often: Three times" in lines(stub, answered)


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
    digest = shown.index(reminder.EYE)
    reason = SETTLED["reason"]
    said = f"- In api server.go:9: empty cart (P1). The agent agreed to fix it: {reason.rstrip('.')}."
    assert shown[digest + 1] == f"{said} This touches Contract: returns 400."


def test_an_accepted_finding_no_later_review_shows_fixed_says_so_and_outlasts_a_long_dialog():
    held = settled((found("api", "server.go", 9, "P2", "slow retry", "Accept"), "cheap", False))
    said = "- In api server.go:9: slow retry (P2). The agent agreed to fix it"
    shown = lines(checked(), *held)
    [line] = [line for line in shown if line.startswith(said)]
    assert line == f"{said}, but no later review shows it fixed: cheap."
    assert rank_of(line, shown) == screen.KEPT
    shown = lines(checked(), *held, later_round())
    assert rank_of(f"{said}: cheap.", shown) == screen.REST


def test_a_minor_finding_no_later_review_shows_fixed_is_counted_apart():
    held = settled((found("api", "server.go", 9, "P3", "slow retry", "Accept"), "cheap", False))
    counted = "The agent settled 1 minor finding: 1 accepted but not shown fixed. Ask to see them."
    assert counted in lines(checked(), *held)


def test_a_declined_finding_says_what_its_fix_would_have_touched():
    scope = {"changes_delivery": True, "touches": "README changes"}
    declined = found("web", "docs/testing.md", 4, "P3", "no entry", "Decline") | scope
    shown = lines(checked(), *settled((declined, "Docs are out of scope.", False)))
    said = "The agent decided against a fix: Docs are out of scope. A fix would touch README changes."
    assert f"- In web docs/testing.md:4: no entry (P3). {said}" in shown


def test_a_p1_waiting_for_the_person_is_not_settled_by_the_agent():
    asked = found("api", "server.go", 9, "P1", "empty cart", "Accept")
    [round, _] = settled((asked, "", False))
    id = round.data["findings"][0]["id"]
    proposal = asks.proposal_record(id, "hash1", "why", "Accept", "empty cart")
    assert not any("agent" in line for line in lines(checked(), round, proposal))


def test_only_a_failed_seeding_outlasts_a_long_dialog() -> None:
    seeded, failed = said(built(), Record(seeding.KIND, "s1", "r1", "e", {"seeded": 1})), said(built())
    assert rank_of("tuicr: 1 reason is seeded as a comment", seeded) == screen.REST
    assert rank_of("tuicr comments were not seeded: the engine has not seeded them yet", failed) == screen.KEPT
