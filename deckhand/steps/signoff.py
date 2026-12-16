from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

from deckhand import chat as chats
from deckhand import (
    claims,
    gh,
    git,
    implplan,
    inputs,
    ops,
    proof,
    reminder,
    review,
    screens,
    signoff,
    talk,
    terminal,
    tuicr,
    versions,
    wakes,
)
from deckhand.checks import passing, untested
from deckhand.records import Record
from deckhand.step import Refusal, hand_role, register, team_key
from deckhand.steps.build import DEFAULT_BASE, Located, StoryStep, branch_of
from deckhand.summary import (
    SHAPE,
    ChangeSummary,
    around,
    digest,
    instruction_files,
    location,
    parse_summary,
    policy_files,
)

USAGE = (
    "signoff takes REF and [--team-key KEY] on both verbs; context [--screen 1-5] [--json],"
    " apply summary --summary SUMMARY.json, apply review or apply reply"
)
SCREENS = ("what changed", "evidence", "findings", "what to check", "tuicr")
ACTIONS = ("summary", "review", "reply")


def _parse(args: list[str], usage: str) -> dict:
    found: dict = {"words": [], "json": False}
    rest = iter(args)
    for arg in rest:
        if arg == "--json":
            found["json"] = True
        elif arg in ("--team-key", "--summary", "--screen"):
            found[arg[2:].replace("-", "_")] = next(rest, "")
        elif arg.startswith("--"):
            raise Refusal(f"unknown argument {arg}; {usage}")
        else:
            found["words"].append(arg)
    if not found["words"]:
        raise Refusal(f"a story REF is required; {usage}")
    return found


def _read(path: str) -> str:
    return inputs.read(path, "--summary", USAGE)


def _declined(records: list[Record]) -> list[dict]:
    ids = review.declined([r for r in records if r.author.startswith(review.PERSON)])
    found: dict[str, dict] = {}
    for record in records:
        if record.kind == review.KIND:
            found |= {item["id"]: item for item in record.data.get("findings", []) if item["id"] in ids}
    return list(found.values())


@register("signoff")
class Signoff(StoryStep):
    def context(self, args: list[str]) -> None:
        parsed = _parse(args, USAGE)
        at = _from_records(self.locate(parsed["words"][0], team_key(parsed)))
        screen = parsed.get("screen", "")
        if screen and screen not in ("1", "2", "3", "4", "5"):
            raise Refusal(f"--screen takes 1 to 5; {USAGE}")
        facts = self._screen(at, int(screen)) if screen else self._overview(at)
        if parsed["json"]:
            print(json.dumps(facts, indent=2))
            return
        for line in facts["lines"]:
            print(line)

    def _overview(self, at: Located) -> dict:
        sid, head = at.story["id"], at.head
        if head is None:
            missing = [f"{at.story['identifier']} has no worktree on this machine"]
            return {"story": at.story["identifier"], "head": None, "missing": missing, "lines": missing}
        summary = signoff.held_summary(at.records, sid, head)
        built = _built(at)
        comments = self._comments(at)
        status = {
            "what changed": "saved" if summary else "no change summary at this head",
            "evidence": "checks pass" if passing(at.records, sid, head) else "checks are not passing",
            "findings": f"{len(_last_branch(at.records, at.story['id']).get('findings', []))} in the last branch round",
            "what to check": f"{len(summary.to_check)} lines" if summary else "no change summary at this head",
            "tuicr": self._pr_diff(at) if at.path is None else _tuicr_status(at, built, comments),
        }
        approved = proof.approved(self._store_for_run(), at.feature, at.story)
        found_gaps = signoff.gaps(at.records, sid, head, at.story["identifier"], approved)
        missing = [gap.hand if hand_role() else gap.person for gap in found_gaps]
        standing = signoff.standing(at.records, sid, head, at.policy.second_signoff, approved)
        missing += [standing] if standing and standing not in missing else []
        lines = [] if hand_role() else talk.show(self._store_for_run(), at.records, sid, at.story["identifier"], head)
        lines += ["missing:", *(f"- {m}" for m in missing)] if missing else []
        lines += [f"sign-off for {at.story['identifier']} at {head}"]
        lines += [f"{n} {name}: {status[name]}" for n, name in enumerate(SCREENS, start=1)]
        lines += [] if missing else ["signed off at this head"]
        found = {"story": at.story["identifier"], "head": head, "screens": status, "missing": missing}
        if hand_role():
            found["unfixed"] = review.unfixed(at.records)
            lines += wakes.unfixed_lines(at.records)
            shape = ["change summary, a JSON object:", *(f"- {name}: {meaning}" for name, meaning in SHAPE.items())]
            lines += [] if summary else shape
        return found | {"comments": comments, "lines": lines}

    def _screen(self, at: Located, n: int) -> dict:
        if at.head is None:
            return {"screen": n, "lines": [f"{at.story['identifier']} has no worktree on this machine"]}
        lines = [f"{n} {SCREENS[n - 1]} for {at.story['identifier']} at {at.head}"]
        if n == 5 and at.path is None:
            return {"screen": n, "lines": [*lines, self._pr_diff(at)]}
        if n == 5:
            comments = self._comments(at)
            return {"screen": n, "comments": comments, "lines": lines + _tuicr(at, comments)}
        held = {1: screens.what_changed, 2: screens.evidence}.get(n)
        lines += held(at.records, at.story["id"], at.head) if held else {3: self._findings, 4: self._to_check}[n](at)
        return {"screen": n, "lines": lines}

    def _named(self, at: Located) -> list[str]:
        left = untested(at.records, at.story["id"], at.head or "")
        try:
            changed = git.changed_files(at.path or at.clone, DEFAULT_BASE, self._runner, head=at.head)
        except git.GitError:
            return [f"the changed files cannot be read at {at.head}", *left]
        lines = [f"instruction file changed: {path}" for path in instruction_files(changed)]
        lines += [f"policy file changed: {path}" for path in policy_files(changed)]
        return lines + left

    def _to_check(self, at: Located) -> list[str]:
        summary = signoff.held_summary(at.records, at.story["id"], at.head)
        if summary is None or at.head is None:
            return ["no change summary is saved at this head"]
        lines = self._named(at) + ([] if summary.to_check else ["nothing in the diff shows a new line to check"])
        for entry in summary.to_check:
            path, line = location(entry.where)
            try:
                code = around(git.show(at.path or at.clone, at.head, path, self._runner), line)
            except git.GitError:
                code = [f"{path} cannot be read at {at.head}"]
            lines += [f"{entry.where}: {entry.why}", *code]
        return lines

    def _findings(self, at: Located) -> list[str]:
        last = _last_branch(at.records, at.story["id"])
        if not last:
            settled = reminder.settled(at.records, at.story["id"])
            return ["the branch review has not run", *_open_plan(at.records, at.story), *settled]
        lines = [f"branch round {last['n']}"]
        if last.get("head") and last["head"] != at.head:
            lines += [f"reviewed at {last['head']}, not this head", *_unreviewed(at, last["head"], self._runner)]
        lines += screens.folded(last.get("findings", []))
        lines += _open_plan(at.records, at.story)
        declined = _declined(at.records)
        lines += ["declined by the person:", *(screens.finding(f) for f in declined)] if declined else []
        return lines + reminder.settled(at.records, at.story["id"])

    def _pr_diff(self, at: Located) -> str:
        try:
            repo, pr = pull_request(at, self._runner)
        except gh.GhError:
            return "the pull request cannot be read from here; run gh pr diff in a terminal"
        if pr is None:
            return f"{at.story['identifier']} has no open pull request"
        return f"run gh pr diff {pr['number']} --repo {repo} in a terminal"

    def _comments(self, at: Located) -> list[dict]:
        built = _built(at)
        if built is None or not built.get("sha") or at.path is None:
            return []
        if not signoff.done_in_tuicr(at.records, at.story["id"], built["sha"]):
            return []
        try:
            return tuicr.person_comments(at.path, built, self._runner)
        except (git.GitError, ValueError):
            return []

    def apply(self, args: list[str]) -> None:
        parsed = _parse(args, USAGE)
        if len(parsed["words"]) != 2 or parsed["words"][1] not in ACTIONS:
            raise Refusal(f"apply takes REF and summary, review or reply; {USAGE}")
        at = self.locate(parsed["words"][0], team_key(parsed))
        if at.path is None or at.head is None:
            raise Refusal("{0} has no worktree; run build apply {0} worktree".format(at.story["identifier"]))
        if parsed["words"][1] == "summary":
            self._summary(at, parsed)
        elif parsed["words"][1] == "reply":
            self._reply(at)
        else:
            self._review(at)

    def _summary(self, at: Located, parsed: dict) -> None:
        self.owned(at)
        held = [f["id"] for f in signoff.accepted_p1(at.records, at.story["id"])]
        if held:
            raise Refusal(f"the accepted P1 {', '.join(held)} is open; fix it and review the branch before the summary")
        summary = parse_summary(_read(parsed.get("summary", "")))
        if git.dirty(at.path, self._runner):
            raise Refusal(f"{at.path} has uncommitted changes; commit them first so the summary is pinned")
        base = git.merge_base(at.path, "HEAD", DEFAULT_BASE, self._runner)
        signoff.check_to_check(summary, tuicr.parse_hunks(git.diff(at.path, base, runner=self._runner)))
        record = signoff.summary_record(at.story["id"], at.head, summary)
        record = replace(record, data=record.data | claims.stamp(at.records))
        ops.ensure_record(self._store_for_run(), at.story["id"], record)
        print(f"done: saved the change summary for {at.story['identifier']} at {at.head}")

    def _reply(self, at: Located) -> None:
        if hand_role():
            raise Refusal(f"a hand answers with ask apply {at.story['identifier']} --reply")
        self.owned(at)
        sid, key = at.story["id"], at.story["identifier"]
        words, session = chats.typed_since(key)
        record = talk.follow_up(at.records, at.story, at.head, words, session, self.viewer())
        ops.ensure_record(self._store_for_run(), sid, record)
        print(*talk.unshown(at.records, sid, key), *talk.heard(record, key), sep="\n")

    def _review(self, at: Located) -> None:
        sid, head = at.story["id"], at.head
        summary = signoff.held_summary(at.records, sid, head)
        plan = implplan.held(at.records, at.story)
        if summary is None or plan is None:
            raise Refusal(f"{at.story['identifier']} needs its plan and a change summary at {head} first")
        base, hunks, every = review_hunks(at, at.path, summary, plan.data, self._runner)
        held = versions.held(at.records, signoff.TUICR, sid)
        if held is None or (held.data.get("head"), held.data.get("summary")) != (head, digest(summary)):
            sha = tuicr.review_commit(at.path, base, hunks, self._runner) if hunks else None
            selected = [{"path": h.path, "reason": h.reason} for h in hunks]
            left_out = _left_out(every, hunks)
            data = {
                "head": head,
                "base": base,
                "sha": sha,
                "hunks": selected,
                "total": len(every),
                "left_out": left_out,
                "summary": digest(summary),
            }
            held = Record(signoff.TUICR, sid, head, "agent:signoff", data)
            ops.ensure_record(self._store_for_run(), sid, held)
        sha = held.data.get("sha")
        if not sha:
            print(f"done: no hunk of {at.story['identifier']} is selected for review")
            return
        if signoff.done_in_tuicr(at.records, sid, sha):
            key = at.story["identifier"]
            print(UNREAD if talk.unread(at.path, held.data, at.records, sid, key, self._runner) else FINISHED, key)
            return
        first, command, *reasons = _tuicr_lines(at.path, held.data)
        terminal.ask_engine(
            tuicr.command(held.data["base"], sha), at.path, f"tuicr {at.story['identifier']}", time.time()
        )
        print(f"done: {first}", f"{ENGINE}: {command}", *reasons, sep="\n")


def pull_request(at: Located, runner: git.Runner) -> tuple[str, dict | None]:
    branch = branch_of(at.records, at.story)
    repo = gh.repo_name(at.clone, runner)
    return repo, gh.pr_for(branch, repo, runner) if branch else None


# A link gh cannot read leaves the reminder without it, never the person without a question.
def pull_request_url(at: Located, runner: git.Runner) -> str:
    try:
        return str((pull_request(at, runner)[1] or {}).get("url") or "")
    except (gh.GhError, ValueError, KeyError):
        return ""


FINISHED = "done: tuicr is finished at this head; next: decide context sign-off"
UNREAD = "done: tuicr holds comments the hand does not have yet; next: decide context tuicr"
ENGINE = "the engine opens it in a new tab, or copies it"


def told(at: Located) -> tuple[str, ...]:
    data = _built(at)
    if data is None or not data.get("sha"):
        return ()
    return reminder.tuicr(terminal.shown(tuicr.command(data["base"], data["sha"]), at.path), at.story["identifier"])


def review_hunks(
    at: Located, path: Path, summary: ChangeSummary | None, manifest: dict, runner: git.Runner
) -> tuple[str, list[tuicr.Hunk], list[tuicr.Hunk]]:
    base = git.merge_base(path, "HEAD", DEFAULT_BASE, runner)
    findings = _last_branch(at.records, at.story["id"]).get("findings", [])
    doubtful = {f["path"] for f in findings if f["confidence"] < review.DOUBTFUL}
    diff = git.diff(path, base, runner=runner)
    return base, tuicr.select_hunks(diff, at.policy, doubtful, manifest, summary), tuicr.parse_hunks(diff)


def _last_branch(records: list[Record], story: str) -> dict:
    latest = review.last(review.counted(records, f"{story}:branch")[0])
    return latest.data | {"n": latest.subject.rsplit(":", 1)[1]} if latest else {}


def _open_plan(records: list[Record], story: dict) -> list[str]:
    notes, found = _plan_open(records, story)
    return notes + screens.folded(found) if found else []


def _plan_open(records: list[Record], story: dict) -> tuple[list[str], list[dict]]:
    latest = review.last(review.counted(records, f"{story['id']}:plan")[0])
    fixed = review.accepted(records)
    found = (
        [f for f in review.open_findings(latest, review.declined(records)) if f["id"] not in fixed] if latest else []
    )
    if latest is None or not found:
        return [], []
    lines = [f"plan round {latest.subject.rsplit(':', 1)[1]}, open:"]
    plan = implplan.held(records, story)
    if plan is None or review.reviewed(latest) != plan.version:
        lines.append(f"reviewed plan version {review.reviewed(latest)[:12]}, not the current one")
    return lines, found


def _built(at: Located) -> dict | None:
    held = versions.held(at.records, signoff.TUICR, at.story["id"])
    return held.data if held is not None and held.data.get("head") == at.head else None


def _from_records(at: Located) -> Located:
    if at.head is not None:
        return at
    held = versions.held(at.records, signoff.SUMMARY, at.story["id"])
    head = held.data.get("head") if held is not None else None
    return replace(at, head=head) if isinstance(head, str) and head else at


def _tuicr_status(at: Located, built: dict | None, comments: list[dict]) -> str:
    if built is None:
        return "not built at this head"
    if built.get("sha") and not signoff.done_in_tuicr(at.records, at.story["id"], built["sha"]):
        return "built, waiting for Done"
    if not comments:
        return "built"
    return f"built, {len(comments)} comment{'' if len(comments) == 1 else 's'} from you"


def _reasons(built: dict) -> list[str]:
    pairs = [(str(h["path"]), str(h["reason"])) for h in built.get("hunks", [])]
    return [f"- {path}: {reason}" for path, reason in tuicr.file_reasons(pairs).items()]


def _tuicr_lines(worktree: Path | None, data: dict) -> list[str]:
    hunks = data.get("hunks", [])
    left_out = data.get("left_out") or []
    out = f"left out: {', '.join(left_out)}" if left_out else "nothing left out"
    shows = f"tuicr shows a review commit of {len(hunks)} of {data.get('total', len(hunks))} hunks"
    command = terminal.shown(tuicr.command(data["base"], data["sha"]), worktree)
    return [f"{shows} from head {data['head']}; {out}", command, *_reasons(data)]


def _tuicr(at: Located, comments: list[dict]) -> list[str]:
    data = _built(at)
    if data is None:
        return ["no review commit is built at this head"]
    if not data.get("sha"):
        return ["no hunk is selected for review"]
    lines = _tuicr_lines(at.path, data)
    lines += ["your comments:", *(f"- {c.get('location')}: {c.get('content')}" for c in comments)] if comments else []
    done = signoff.done_in_tuicr(at.records, at.story["id"], data["sha"])
    return lines + ([] if done else ["waiting for the person to say Done in tuicr"])


def _left_out(every: list[tuicr.Hunk], selected: list[tuicr.Hunk]) -> list[str]:
    found = []
    for path in sorted({h.path for h in every}):
        total = sum(h.path == path for h in every)
        shown = sum(h.path == path for h in selected)
        if shown < total:
            found.append(path if not shown else f"{path} ({shown} of {total} hunks)")
    return found


def _unreviewed(at: Located, reviewed: str, runner: git.Runner) -> list[str]:
    try:
        return [f"- {line}" for line in git.commits_between(at.path or at.clone, reviewed, at.head or "", runner)]
    except git.GitError:
        return [f"the commits since {reviewed} cannot be read here"]
