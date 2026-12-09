"""The gate: what "done" means for a change, checked by a program instead of by eye.

Runs the same steps on a laptop (pre-commit), for an agent (Copilot hook) and in GitLab CI:

    python script_gate.py            # every step on the whole repository
    python script_gate.py --accept   # record today's findings as debt (the owner's decision)
    python script_gate.py --ci       # same as the default, never rewrites the debt file
    python script_gate.py --json     # one JSON line for an agent instead of text

Debt ratchet: findings that existed when the gate was adopted are listed in gate-debt.txt
and do not block. Only a NEW finding blocks. A finding that disappears is struck off the debt
list on the next passing local run, so the list can only get shorter. Tests have no debt:
every test passes or the gate blocks.

A step that cannot run (tool missing) blocks too: a skipped check is never a pass.

Output is short on purpose: only new findings, at most MAX_LINES lines, so an agent spends
few tokens reading the result.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEBT_FILE = ROOT / "gate-debt.txt"
MAX_LINES = 20


@dataclass(frozen=True)
class Step:
    id: str
    why: str
    cmd: tuple[str, ...]
    parse: str  # name of the parser in PARSERS
    debt: bool  # may findings of this step be accepted as debt?


STEPS: tuple[Step, ...] = (
    Step(
        id="tests",
        why="Behaviour the team already pinned down still holds (pytest, 170 tests at adoption).",
        cmd=("-m", "pytest", "-q", "-p", "no:cacheprovider", "-rf", "-m", "not selfcheck_slow"),
        parse="pytest",
        debt=False,
    ),
    Step(
        id="lint",
        why="ruff rules from pyproject.toml (E, F, I, UP): unused names, imports, old syntax.",
        cmd=("-m", "ruff", "check", ".", "--output-format", "json", "--no-cache"),
        parse="ruff",
        debt=True,
    ),
    Step(
        id="format",
        why="One code style, so diffs show changes and not reformatting.",
        cmd=("-m", "ruff", "format", "--check", ".", "--no-cache", "--output-format", "json"),
        parse="ruff_format",
        debt=True,
    ),
    Step(
        id="types",
        why="pyright on src/: wrong types and None access caught before they run.",
        cmd=("-m", "pyright", "--outputjson", "--pythonpath", sys.executable),
        parse="pyright",
        debt=True,
    ),
    Step(
        id="specs",
        why="Every acceptance item A<n> of a new-format spec has a marked test (Q123).",
        cmd=("script_specs.py", "--json"),
        parse="json_findings",
        debt=False,
    ),
    Step(
        id="docs",
        why="Living documents name only files, functions, classes and settings that exist (Q123).",
        cmd=("script_docs.py", "--json"),
        parse="json_findings",
        debt=True,
    ),
)


@dataclass
class Finding:
    """One problem. `key` is stable across unrelated edits (no line numbers in it)."""

    step: str
    key: str
    text: str  # one line, with the line number, for a person or an agent


@dataclass
class StepResult:
    step: str
    ok: bool
    seconds: float
    findings: list[Finding] = field(default_factory=list)
    error: str = ""  # the step could not run, or failed in a way that has no findings


def _rel(path: str) -> str:
    p = Path(path)
    try:
        p = p.resolve().relative_to(ROOT)
    except ValueError:
        pass
    return p.as_posix()


def _key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


# --- parsers: tool output -> findings (pure, tested in tests/gate/) -------------------------


def parse_ruff(out: str, step: str = "lint") -> list[Finding]:
    items = json.loads(out or "[]")
    found = []
    for it in items:
        f, code, msg = _rel(it["filename"]), it.get("code") or "syntax", it["message"]
        row = it.get("location", {}).get("row", 0)
        found.append(Finding(step, _key(step, f, code, msg), f"{f}:{row} {code} {msg}"))
    return found


def parse_ruff_format(out: str, step: str = "format") -> list[Finding]:
    """ruff >= 0.9 prints JSON with --output-format json; older ruff prints "Would reformat: f"."""
    files: list[str] = []
    text = out.strip()
    if text.startswith("["):
        files = [it["filename"] for it in json.loads(text[: text.rindex("]") + 1])]
    else:
        for line in out.splitlines():
            m = re.match(r"Would reformat: (.+)$", line.strip())
            if m:
                files.append(m.group(1))
    found = []
    for f in dict.fromkeys(_rel(f) for f in files):  # one finding per file, in order
        found.append(Finding(step, _key(step, f), f"{f} needs `ruff format`"))
    return found


def parse_pyright(out: str, step: str = "types") -> list[Finding]:
    data = json.loads(out or "{}")
    found = []
    for d in data.get("generalDiagnostics", []):
        if d.get("severity") != "error":
            continue
        f, rule = _rel(d["file"]), d.get("rule", "")
        msg = d["message"].splitlines()[0]
        row = d.get("range", {}).get("start", {}).get("line", -1) + 1
        found.append(Finding(step, _key(step, f, rule, msg), f"{f}:{row} {rule} {msg}"))
    return found


def parse_pytest(out: str, step: str = "tests") -> list[Finding]:
    found = []
    for line in out.splitlines():
        m = re.match(r"(FAILED|ERROR) (\S+)(?: - (.*))?$", line.strip())
        if m:
            test, why = m.group(2), (m.group(3) or "").strip()
            found.append(Finding(step, _key(step, test), f"{m.group(1)} {test} {why}".strip()))
    return found


def parse_json_findings(out: str, step: str) -> list[Finding]:
    """script_specs.py / script_docs.py --json: a list of {"key", "text"} on the last line."""
    lines = out.strip().splitlines()
    items = json.loads(lines[-1] if lines else "[]")
    return [Finding(step, _key(step, it["key"]), it["text"]) for it in items]


PARSERS = {
    "ruff": parse_ruff,
    "ruff_format": parse_ruff_format,
    "pyright": parse_pyright,
    "pytest": parse_pytest,
    "json_findings": parse_json_findings,
}


# --- debt -----------------------------------------------------------------------------------


def read_debt(path: Path = DEBT_FILE) -> set[str]:
    if not path.exists():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keys.add(line.split()[0])
    return keys


def write_debt(findings: list[Finding], path: Path = DEBT_FILE) -> None:
    lines = [
        "# Findings accepted as debt when the gate was adopted (python script_gate.py --accept).",
        "# Only new findings block. Fixed ones are struck off by the next passing local run.",
        "# key  step  what (line numbers are informative only)",
    ]
    for f in sorted(findings, key=lambda f: (f.step, f.text)):
        lines.append(f"{f.key}  {f.step}  {f.text}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def judge(results: list[StepResult], debt: set[str]) -> tuple[list[Finding], list[Finding]]:
    """Split findings into (new, accepted). A step without debt never has accepted findings."""
    new, accepted = [], []
    debt_steps = {s.id for s in STEPS if s.debt}
    for r in results:
        for f in r.findings:
            (accepted if f.step in debt_steps and f.key in debt else new).append(f)
    return new, accepted


# --- running --------------------------------------------------------------------------------


def run_step(step: Step) -> StepResult:
    start = time.monotonic()
    try:
        p = subprocess.run(
            [sys.executable, *step.cmd],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=900,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return StepResult(step.id, False, time.monotonic() - start, error=str(exc))
    secs = time.monotonic() - start
    out = p.stdout + ("\n" + p.stderr if step.parse in ("pytest", "ruff_format") else "")
    if "No module named" in p.stderr:
        missing = p.stderr.strip().splitlines()[-1]
        return StepResult(step.id, False, secs, error=f"cannot run: {missing}")
    try:
        findings = PARSERS[step.parse](out, step.id)
    except (json.JSONDecodeError, KeyError) as exc:
        return StepResult(
            step.id, False, secs, error=f"unreadable output ({exc}): {p.stderr[:300]}"
        )
    # a non-zero exit with nothing parsed is a failure we cannot explain: never a pass
    if p.returncode != 0 and not findings:
        tail = (p.stdout + p.stderr).strip().splitlines()[-3:]
        return StepResult(step.id, False, secs, error=f"exit {p.returncode}: {' | '.join(tail)}")
    return StepResult(step.id, True, secs, findings)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--accept", action="store_true", help="record current findings as debt")
    ap.add_argument("--ci", action="store_true", help="never rewrite the debt file")
    ap.add_argument("--json", action="store_true", help="one JSON line instead of text")
    ap.add_argument(
        "--step",
        action="append",
        choices=[s.id for s in STEPS],
        help="run only this step (the self-check's planted defects); never touches the debt",
    )
    args = ap.parse_args(argv)
    if args.accept and args.step:
        print("Refused: debt is accepted only from a run of every step.")
        return 1

    steps = [s for s in STEPS if not args.step or s.id in args.step]
    results = [run_step(s) for s in steps]
    broken = [r for r in results if r.error]
    debt = read_debt()
    new, accepted = judge(results, debt)

    if args.accept:
        if broken or any(f.step == "tests" for f in new):
            print("Refused: debt is accepted only when every step runs and every test passes.")
            return 1
        write_debt([f for r in results for f in r.findings])
        print(
            f"Debt recorded: {sum(len(r.findings) for r in results)} findings in {DEBT_FILE.name}."
        )
        return 0

    passed = not broken and not new
    fixed = debt - {f.key for f in accepted}
    if args.step:  # a partial run cannot tell what the other steps fixed
        fixed = set()
    if passed and fixed and not args.ci:
        write_debt(accepted)  # the ratchet: debt only goes down

    if args.json:
        print(
            json.dumps(
                {
                    # a partial run is never a gate PASS: only a BLOCK means something
                    "verdict": ("PARTIAL" if args.step else "PASS") if passed else "BLOCK",
                    "only": args.step or [],
                    "steps": {
                        r.step: {"ok": not r.error, "s": round(r.seconds, 1)} for r in results
                    },
                    "broken": {r.step: r.error for r in broken},
                    # a partial run lists every finding: a planted one must never hide
                    "new": [f.text for f in (new if args.step else new[:MAX_LINES])],
                    "new_count": len(new),
                    "debt": len(accepted),
                    "debt_fixed": len(fixed),
                }
            )
        )
        return 0 if passed else 1

    for r in broken:
        print(f"BROKEN {r.step}: {r.error}")
    for f in new[:MAX_LINES]:
        print(f"NEW {f.step}: {f.text}")
    if len(new) > MAX_LINES:
        print(f"... and {len(new) - MAX_LINES} more new findings")
    timing = " ".join(f"{r.step} {r.seconds:.0f}s" for r in results)
    verdict = "PASS" if passed else "BLOCK"
    if args.step and passed:
        verdict = f"PARTIAL (only {', '.join(args.step)}; not a gate verdict)"
    extra = f", {len(fixed)} fixed and struck off" if fixed and passed and not args.ci else ""
    print(f"{verdict}: {len(new)} new, {len(accepted)} accepted debt{extra} ({timing})")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
