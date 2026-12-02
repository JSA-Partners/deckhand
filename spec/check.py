"""Check the lifecycle model with TLC, and that each broken copy breaks its invariant."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SPEC = Path(__file__).resolve().parent
MAIN = "Deckhand.cfg"
CLEAN, VIOLATED = 0, 12


def invariants(cfg: Path) -> set[str]:
    return set(re.findall(r"^INVARIANT\s+(\w+)", cfg.read_text(), re.MULTILINE))


def mutants() -> set[str]:
    return {path.stem for path in (SPEC / "mutants").glob("*.cfg")}


def tlc(java: str, jar: Path, config: str) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "spec"
        shutil.copytree(SPEC, work, ignore=shutil.ignore_patterns("states", "__pycache__"))
        command = [java, "-cp", str(jar), "tlc2.TLC", "-workers", "auto", "-config", config, "Deckhand.tla"]
        done = subprocess.run(command, cwd=work, capture_output=True, text=True)
    return done.returncode, done.stdout + done.stderr


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jar", required=True, type=Path, help="the TLA+ tools jar")
    parser.add_argument("--java", default="java", help="the java to run TLC with")
    parser.add_argument("--config", help="another clean config in spec/ to check in place of the mutant runs")
    args = parser.parse_args(argv)
    if not args.jar.is_file():
        print(f"no TLA+ tools jar at {args.jar}", file=sys.stderr)
        return 1
    named = invariants(SPEC / MAIN)
    if args.config:
        other = SPEC / args.config
        if not other.is_file():
            print(f"no config at {other}", file=sys.stderr)
            return 1
        if invariants(other) != named:
            print(f"{args.config} names {sorted(invariants(other))} but {MAIN} names {sorted(named)}", file=sys.stderr)
            return 1
        runs = [(args.config, args.config, CLEAN)]
    else:
        broken = mutants()
        if named != broken:
            print(f"{MAIN} names {sorted(named)} but spec/mutants holds {sorted(broken)}", file=sys.stderr)
            return 1
        for name in sorted(broken):
            if invariants(SPEC / "mutants" / f"{name}.cfg") != {name}:
                print(f"mutants/{name}.cfg must check {name} alone", file=sys.stderr)
                return 1
        runs = [(MAIN, MAIN, CLEAN)] + [(name, f"mutants/{name}.cfg", VIOLATED) for name in sorted(broken)]
    for name, config, expected in runs:
        code, output = tlc(args.java, args.jar.resolve(), config)
        if code != expected:
            print(f"miss {name} {code}, expected {expected}")
            print("\n".join(output.splitlines()[-20:]))
            return 1
        print(f"ok {name} {code}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
