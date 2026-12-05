from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from deckhand import git, inputs
from deckhand.step import Refusal, register

USAGE = "document context [DIR] [--json] audits the docs, docs/claude by default; the editor writes them"
DEFAULT_DIR = "docs/claude"
BASE = "origin/HEAD"
# A backticked token with an extension; whether it names a path is decided by _references.
REFERENCE = re.compile(r"`([\w./-]+\.[\w-]+(?::\d+)?)`")
HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$", re.MULTILINE)
FENCE = re.compile(r"^[ \t]*([`~]{3,})[^\n]*\n.*?(?:^[ \t]*\1[`~]*[ \t]*$\n?|\Z)", re.MULTILINE | re.DOTALL)
ELSEWHERE = "a file in another repository is a link"
BRANCH_HEADING = "Docs naming a file this branch changed:"


class Audit:
    def __init__(self, root: Path, runner: git.Runner) -> None:
        self.root = root
        self.runner = runner
        self.dates: dict[Path, datetime | None] = {}

    def text(self, doc: Path) -> str:
        return FENCE.sub("", inputs.read_or_none(doc) or "")

    def name(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    def findings(self, directory: Path) -> dict[Path, list[str]]:
        files = sorted(p for p in directory.rglob("*.md") if p.is_file())
        found: dict[Path, list[str]] = {f: [] for f in files}
        headings: dict[str, list[Path]] = {}
        for f in files:
            text = self.text(f)
            for match in HEADING.finditer(text):
                headings.setdefault(match.group(1).strip(), []).append(f)
            for ref, target in self.references(f, text):
                if target is None:
                    found[f].append(f"broken reference: `{ref}` ({ELSEWHERE})")
                elif self.later(target, f):
                    found[f].append(f"stale reference: `{ref}` changed after this file was last updated")
        for heading, places in headings.items():
            if len(places) < 2:
                continue
            for f in sorted(set(places)):
                others = sorted(set(places) - {f})
                names = ", ".join(self.name(o) for o in others)
                where = f"also in {names}" if others else f"repeated in {self.name(f)}"
                found[f].append(f'duplicate heading "{heading}" {where}')
        return found

    def references(self, doc: Path, text: str) -> list[tuple[str, Path | None]]:
        found = []
        for match in REFERENCE.finditer(text):
            if text[max(match.start() - 1, 0) : match.start()] == "[" and text[match.end() : match.end() + 2] == "](":
                continue
            token = match.group(1)
            part = token.split(":", 1)[0]
            target = next((b / part for b in (self.root, doc.parent) if (b / part).exists()), None)
            if target is None and ("/" not in part or self.ignored(part)):
                continue
            found.append((token, target))
        return found

    def ignored(self, part: str) -> bool:
        return self.runner(["git", "check-ignore", "-q", "--no-index", part], self.root, None).returncode == 0

    def date(self, path: Path) -> datetime | None:
        if path not in self.dates:
            done = self.runner(["git", "log", "-1", "--format=%ci", "--", str(path)], self.root, None)
            out = done.stdout.strip() if done.returncode == 0 else ""
            self.dates[path] = datetime.strptime(out, "%Y-%m-%d %H:%M:%S %z") if out else None
        return self.dates[path]

    def later(self, target: Path, doc: Path) -> bool:
        doc_date, target_date = self.date(doc), self.date(target)
        return doc_date is not None and target_date is not None and target_date > doc_date

    def changed(self) -> set[Path]:
        try:
            base = git.merge_base(self.root, "HEAD", BASE, self.runner)
            names = git.call(
                ["git", "-c", "core.quotePath=false", "diff", "--name-only", "--relative", f"{base}..HEAD"],
                self.root,
                self.runner,
            )
        except git.GitError:
            return set()
        return {(self.root / name).resolve() for name in names.splitlines() if name}

    def branch_refs(self, docs: list[Path]) -> dict[str, list[str]]:
        changed = self.changed()
        found = {}
        for doc in docs if changed else []:
            refs = [r for r, t in self.references(doc, self.text(doc)) if t and t.resolve() in changed]
            if refs:
                found[self.name(doc)] = refs
        return found


def facts(root: Path, directory: str, runner: git.Runner = git.run) -> dict:
    where = root / directory
    if not where.is_dir():
        return {"directory": directory, "exists": False, "findings": {}, "branch": {}}
    audit = Audit(root, runner)
    found = audit.findings(where)
    return {
        "directory": directory,
        "exists": True,
        "findings": {audit.name(f): items for f, items in found.items() if items},
        "branch": audit.branch_refs(list(found)),
    }


def report(root: Path, directory: str, runner: git.Runner = git.run) -> str:
    found = facts(root, directory, runner)
    if not found["exists"]:
        return f"No docs directory at {directory}.\n"
    lines = [] if found["findings"] else ["Nothing stale."]
    for name, items in found["findings"].items():
        lines += [f"{name}:", *(f"  {item}" for item in items)]
    branch = [f"  {name}: {', '.join(f'`{r}`' for r in refs)}" for name, refs in found["branch"].items()]
    lines += ["", BRANCH_HEADING, *branch] if branch else []
    return "\n".join(lines) + "\n"


@register("document")
class Document:
    def __init__(self, runner: git.Runner = git.run, cwd: Path | None = None) -> None:
        self._runner = runner
        self._cwd = cwd

    def context(self, args: list[str]) -> None:
        words = [arg for arg in args if arg != "--json"]
        if len(words) > 1:
            raise Refusal(f"document context takes at most one directory; {USAGE}")
        root, directory = self._cwd or git.working_directory(self._runner), words[0] if words else DEFAULT_DIR
        if "--json" in args:
            print(json.dumps(facts(root, directory, self._runner), indent=2))
            return
        print(report(root, directory, self._runner), end="")

    def apply(self, args: list[str]) -> None:
        raise Refusal(f"document has no apply; {USAGE}")
