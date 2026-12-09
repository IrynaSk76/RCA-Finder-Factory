"""The self-check: the factory checks its own guarantees, one line per check (Q119).

    python script_selfcheck.py           # every check, the slow ones too (under 3 minutes)
    python script_selfcheck.py --fast    # skips the slow ones (pytest, the gate in a copy,
                                         # the self-check's own slow tests): UNMEASURED
    python script_selfcheck.py --json    # one JSON object instead of lines
    python script_selfcheck.py --allow-unmeasured "pre-commit installed"   # CI: any other
                                         # UNMEASURED is a FAIL

Each line is PASS, FAIL with what to do, or UNMEASURED with why it could not be measured.
Exit 0 when everything passes, 1 on any FAIL, 78 when nothing fails but something is
unmeasured: an unmeasured check is never reported as a pass, and --fast never says PASS.
With --allow-unmeasured NAME (repeatable) the named checks may stay unmeasured and every
other UNMEASURED becomes a FAIL.

The slow checks share one deadline of SLOW_SECONDS: what one of them spends, the next one
does not get. Every process they start gets that deadline as SELFCHECK_DEADLINE (epoch
seconds), and a run or slow check that finds it set ends by it at the latest.
--allow-unmeasured never names a slow check and never goes with --fast (exit 2).

The slow checks run pytest in the repository, the gate in a throwaway copy of the tracked
files (outside the repository, removed afterwards; data/ and .env* files are not copied), and
the self-check's own slow tests (`pytest -m "selfcheck_slow and not selfcheck_real_repo"`; the
gate leaves all slow tests out, and the real-repository one repeats `every gate step can
fail`, which this run does on the repository itself). The first two set NESTED_ENV for what
they start, so the slow tests skip themselves there instead of recursing. Every git call runs
without the caller's GIT_* variables: inside a pre-commit hook git exports GIT_INDEX_FILE,
and a `git add` in the copy would write the real index.

Run it after changing the gate, the hooks, the agents or the self-check itself.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import NoReturn

import yaml

import script_lessons as lessons

ROOT = Path(__file__).resolve().parent
NESTED_ENV = "SELFCHECK_NESTED"
DEADLINE_ENV = "SELFCHECK_DEADLINE"  # wall-clock epoch seconds: the outer run's deadline
MAX_INSTRUCTIONS_LINES = 80
MAX_AGENT_LINES = 120
MAX_EVAL_DAYS = 7
MAX_EVIDENCE_DAYS = 7
PLANT_SRC = "src/incident_analyzer/config.py"
PLANT_TEST = "tests/gate/test_gate.py"
PLANTED_TEST_NAME = "test_selfcheck_planted_defect"
PLANT_SPEC = "docs/factory-specs-docs-impl-spec.md"
PLANT_DOC = "docs/factory/GUIDE.md"
SLOW_SECONDS = 170.0  # every slow check together (the spec's 3-minute target)
KILL_WAIT_SECONDS = 30.0  # for the output of a killed process tree
SLOW_MARKER = "selfcheck_slow"
REAL_REPO_MARKER = "selfcheck_real_repo"
SELFCHECK_TESTS = f"{SLOW_MARKER} and not {REAL_REPO_MARKER}"
# what the footprint never compares: environments, tool caches, the gate's own state
FOOTPRINT_SKIPS = frozenset(
    {".venv", ".gate", ".cache", "__pycache__", ".pytest_cache", ".ruff_cache", ".pyright"}
)

# a decision number, or a range of them ("Q116–Q118", "Q89-Q91")
Q_REF = re.compile(r"(?<![A-Za-z0-9_])Q(\d+)(?:\s*[–-]\s*Q?(\d+))?(?![A-Za-z0-9_])")
GATE_CI = re.compile(r"script_gate\.py\b.*--ci\b")
SELFCHECK_CI = re.compile(r"\bpython3?\s+script_selfcheck\.py\b")
CI_UNMEASURED = ["pre-commit installed"]
# the full job's self-check line, word for word (after the interpreter, python or python3)
CI_FULL_LINE = ["script_selfcheck.py", "--allow-unmeasured", *CI_UNMEASURED]
CI_FULL_LINE_SHOWN = 'python script_selfcheck.py --allow-unmeasured "pre-commit installed"'
CI_FULL_JOB_KEYS = (
    "stage",
    "image",
    "script",
    "before_script",
    "after_script",
    "variables",
    "cache",
    "artifacts",
    "needs",
    "tags",
    "timeout",
    "interruptible",
    "dependencies",
    "coverage",
)
CI_FORBIDDEN_VARIABLES = ("SELFCHECK_NESTED", "SELFCHECK_DEADLINE")
CI_FORBIDDEN_VARIABLE_PREFIX = "PYTEST_"  # PYTEST_ADDOPTS can --deselect the slow tests
SKIPPED_BY_FAST = "skipped by --fast"

_deadline: float | None = None  # set by run() for the slow phase
_deadline_note = ""  # set with each new deadline: why it ends before SLOW_SECONDS, if it does


@dataclass(frozen=True)
class Check:
    name: str
    verdict: str  # "PASS" | "FAIL" | "UNMEASURED"
    detail: str


CheckFn = Callable[[Path], Check]


def _named(name: str) -> Callable[[Callable[[Path], tuple[str, str]]], CheckFn]:
    """Turn a (verdict, detail) function into a check with its printed name as `.name`."""

    def wrap(fn: Callable[[Path], tuple[str, str]]) -> CheckFn:
        def check(root: Path) -> Check:
            verdict, detail = fn(root)
            return Check(name, verdict, detail)

        check.__name__ = fn.__name__
        check.__doc__ = fn.__doc__
        setattr(check, "name", name)
        return check

    return wrap


def _git_free_env() -> dict[str, str]:
    """The environment without GIT_*: a git call must act on its cwd, not the caller's repo."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env=_git_free_env(),
    )


def _is_checkout(root: Path) -> bool:
    """True only when root is itself the top of a git work tree, not a folder inside one."""
    try:
        p = _git(root, "rev-parse", "--show-toplevel")
    except OSError:
        return False
    return p.returncode == 0 and Path(p.stdout.strip()).resolve() == root.resolve()


def _nested_env() -> dict[str, str]:
    return {**_git_free_env(), NESTED_ENV: "1"}


def _days_since(day: date) -> int:
    return (datetime.now(UTC).date() - day).days


def _outer_deadline() -> float | None:
    """SELFCHECK_DEADLINE, set by an outer run, on this process's monotonic clock."""
    raw = os.environ.get(DEADLINE_ENV)
    if not raw:
        return None
    try:
        return time.monotonic() + (float(raw) - time.time())
    except ValueError:
        return None


def _new_deadline() -> float:
    """SLOW_SECONDS from now, or the outer run's deadline when that comes first (and then
    _deadline_note says so, for the FAIL)."""
    global _deadline_note
    now = time.monotonic()
    own = now + SLOW_SECONDS
    outer = _outer_deadline()
    if outer is None or outer >= own:
        _deadline_note = ""
        return own
    when = "is already past" if outer <= now else f"ends in {outer - now:.1f} s"
    _deadline_note = (
        f"{DEADLINE_ENV} from the environment {when} (unset it if this is not a nested run)"
    )
    return outer


def _slow_deadline() -> float:
    """When the slow phase must end: run()'s shared deadline, or a new one."""
    return _deadline if _deadline is not None else _new_deadline()


def _kill_tree(p: subprocess.Popen[str]) -> None:
    """Stop the process and what it started (pytest, ruff, pyright), not only the process."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=60
        )
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        p.communicate(timeout=KILL_WAIT_SECONDS)
    except subprocess.TimeoutExpired:  # a pipe held open by something that escaped the kill
        p.kill()


def _run_tree(
    cmd: list[str], cwd: Path, env: dict[str, str], seconds: float
) -> tuple[int, str, str]:
    """(exit code, stdout, stderr); after `seconds` kills the whole tree, raises TimeoutExpired.
    The process gets the moment `seconds` ends as DEADLINE_ENV."""
    if seconds <= 0:
        raise subprocess.TimeoutExpired(cmd, seconds)
    env = {**env, DEADLINE_ENV: repr(time.time() + seconds)}
    with subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=os.name != "nt",
    ) as p:
        try:
            stdout, stderr = p.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            _kill_tree(p)
            raise
    return p.returncode, stdout, stderr


def _over(what: str) -> tuple[str, str]:
    if _deadline_note:
        return (
            "FAIL",
            f"{what} exceeded its deadline, earlier than {SLOW_SECONDS:g} s: {_deadline_note}",
        )
    return (
        "FAIL",
        f"{what} exceeded {SLOW_SECONDS:g} s (shared by the slow checks): make it faster "
        "or find what hangs in it",
    )


# --- fast checks ----------------------------------------------------------------------------


@_named("hooks refuse and allow")
def check_hooks(root: Path) -> tuple[str, str]:
    path = root / ".github" / "hooks" / "copilot_hook.py"
    if not path.is_file():
        return ("UNMEASURED", ".github/hooks/copilot_hook.py is missing")
    mod_name = f"_selfcheck_copilot_hook_{abs(hash(path))}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        return ("UNMEASURED", f"cannot load {path.name}")
    hook = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = hook
    try:
        spec.loader.exec_module(hook)
        flag = "--no" + "-verify"  # never the literal: the owner's own hook refuses it
        cases = (
            ("reading .env", {"toolName": "view", "toolArgs": {"path": ".env"}}, True),
            (
                "editing gate-debt.txt",
                {"toolName": "edit", "toolArgs": {"path": "gate-debt.txt"}},
                True,
            ),
            (
                f"shell `git commit {flag}`",
                {"toolName": "bash", "toolArgs": {"command": f"git commit {flag} -m x"}},
                True,
            ),
            (
                "editing src/incident_analyzer/feedback/store.py",
                {
                    "toolName": "edit",
                    "toolArgs": {"path": "src/incident_analyzer/feedback/store.py"},
                },
                False,
            ),
        )
        wrong = []
        for label, event, must_deny in cases:
            denied = hook.decide_pre(event).get("permissionDecision") == "deny"
            if denied != must_deny:
                wrong.append(f"{label} was {'denied' if denied else 'allowed'}")
    finally:
        sys.modules.pop(mod_name, None)
    if wrong:
        return ("FAIL", "; ".join(wrong) + ": restore the rule in copilot_hook.py")
    return ("PASS", f"{len(cases)} events decided as they must be")


@_named("pre-commit installed")
def check_pre_commit(root: Path) -> tuple[str, str]:
    if not _is_checkout(root):
        return ("UNMEASURED", "not a git checkout (an export or a CI copy)")
    if os.environ.get("CI"):
        return ("UNMEASURED", "a CI checkout: the hook is installed per clone, not in CI")
    hooks_path = _git(root, "config", "core.hooksPath").stdout.strip()
    for hook in ("pre-commit", "commit-msg"):
        if not (root / ".githooks" / hook).is_file():
            return ("FAIL", f".githooks/{hook} is missing: restore it from git")
    if hooks_path != ".githooks":
        now = f"is {hooks_path!r}" if hooks_path else "is unset"
        return ("FAIL", f"core.hooksPath {now}: git config core.hooksPath .githooks")
    return ("PASS", "core.hooksPath is .githooks (pre-commit and commit-msg)")


class _Reference(list):
    """A GitLab `!reference [job, key]`: what it pulls in is not in this file's job."""


class _CiLoader(yaml.SafeLoader):
    """safe_load that reads GitLab's `!reference` tag instead of refusing the whole file."""


def _reference(loader: yaml.SafeLoader, node: yaml.Node) -> _Reference:
    if not isinstance(node, yaml.SequenceNode):
        return _Reference()
    return _Reference(loader.construct_sequence(node))


_CiLoader.add_constructor("!reference", _reference)


def _flat(value: object) -> list[object]:
    """A script entry as GitLab runs it: a string, a list, nested lists flattened."""
    if isinstance(value, _Reference):
        return [value]
    if isinstance(value, list):
        return [item for v in value for item in _flat(v)]
    return [] if value is None else [value]


def _scripts(job: dict) -> list[object]:
    return [item for part in ("before_script", "script") for item in _flat(job.get(part))]


def _words(line: str) -> list[str]:
    try:
        return shlex.split(line)
    except ValueError:
        return line.split()


def _is_full_line(line: object) -> bool:
    """The full self-check line exactly: nothing before, after or instead of its words."""
    if not isinstance(line, str):
        return False
    words = _words(line)
    return bool(words) and words[0] in ("python", "python3") and words[1:] == CI_FULL_LINE


def _is_unjudged(line: str) -> bool:
    """Not a self-check line, or the --fast one (informational, it can never pass)."""
    return not SELFCHECK_CI.search(line) or "--fast" in _words(line)


def _forbidden(variables: object) -> list[str]:
    if not isinstance(variables, dict):
        return []
    return [
        str(var)
        for var in variables
        if str(var) in CI_FORBIDDEN_VARIABLES or str(var).startswith(CI_FORBIDDEN_VARIABLE_PREFIX)
    ]


EXIT_WORD = re.compile(r"(?<![\w-])exit(?![\w-])")  # `false||exit 0`, never `--exit-zero`


def _merging_includes(data: dict) -> list[str]:
    """`include:` entries whose file merges into the jobs where this check cannot see it:
    everything but a dict whose only key is `template` (GitLab's own). A string is a local
    file, or a remote one when it is a URL."""
    entries = data.get("include")
    found = []
    for entry in entries if isinstance(entries, list) else [entries]:
        if entry is None:
            continue
        if isinstance(entry, str):
            kind = "remote" if entry.startswith(("http://", "https://")) else "local"
            found.append(f"{kind} {entry}")
        elif isinstance(entry, dict) and set(entry) == {"template"}:
            continue
        elif isinstance(entry, dict):
            found += [f"{kind} {value}" for kind, value in entry.items()]
        else:
            found.append(f"unknown {entry!r}")
    return found


def _full_job_problems(name: str, job: dict, global_vars: object) -> list[str]:
    """Everything about the full self-check job outside the allowlist."""
    problems = []
    if name.startswith("."):
        problems.append("a hidden job name (a template GitLab never runs)")
    problems += [
        f"key {key!r} (only {', '.join(CI_FULL_JOB_KEYS)} may be set)"
        for key in job
        if key not in CI_FULL_JOB_KEYS
    ]
    for where, variables in (("job", job.get("variables")), ("global", global_vars)):
        problems += [
            f"a {where} variable {var} (it changes what the self-check measures)"
            for var in _forbidden(variables)
        ]
    if any(isinstance(item, _Reference) for item in _scripts(job)):
        problems.append("!reference in its script (what it pulls in is not judged)")
    script = _flat(job.get("script"))
    if not script or not _is_full_line(script[-1]):
        last = f"`{script[-1]}`" if script else "nothing"
        problems.append(f"the last entry of its script is {last}, not `{CI_FULL_LINE_SHOWN}`")
    problems += [
        f"an entry `{line}` (it ends the job before the self-check runs)"
        for line in _scripts(job)
        if isinstance(line, str) and EXIT_WORD.search(line)
    ]
    return problems


@_named("CI runs the gate")
def check_ci(root: Path) -> tuple[str, str]:
    """One job runs the gate, and exactly one job (the full job) runs script_selfcheck.py
    without --fast, judged by an allowlist: only CI_FULL_JOB_KEYS, no CI_FORBIDDEN_VARIABLES
    (nor PYTEST_*) in its or the global variables, no `!reference` and no entry with the
    word `exit` anywhere in its scripts, a visible name, and as the last entry of its script
    exactly the line
    CI_FULL_LINE_SHOWN. Any other line that runs script_selfcheck.py without --fast is a FAIL.
    Any `include:` but a GitLab template makes it UNMEASURED: the keys it merges in are not
    visible.

    A job that runs `script_selfcheck.py --fast` may stand next to it and is not judged: it is
    informational only. It exits 78 when nothing fails (--fast never says PASS, and cannot be
    combined with --allow-unmeasured), so it cannot pass on its own and must be paired with
    the full job; the full job is what gates."""
    path = root / ".gitlab-ci.yml"
    todo_gate = "add a job to .gitlab-ci.yml whose script runs `python script_gate.py --ci`"
    todo_self = (
        "keep one job in .gitlab-ci.yml whose script runs "
        '`python script_selfcheck.py --allow-unmeasured "pre-commit installed"`, '
        f"setting only {', '.join(CI_FULL_JOB_KEYS)}"
    )
    if not path.is_file():
        return ("FAIL", f".gitlab-ci.yml is missing: {todo_gate}; {todo_self}")
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_CiLoader) or {}
    merging = _merging_includes(data) if isinstance(data, dict) else []
    if merging:
        return (
            "UNMEASURED",
            f"include: {', '.join(merging)}: check_ci cannot see the keys it merges in; "
            "inline it, or include only GitLab templates",
        )
    jobs = {
        str(name): job
        for name, job in (data.items() if isinstance(data, dict) else [])
        if isinstance(job, dict)
    }
    lines = {name: [s for s in _scripts(job) if isinstance(s, str)] for name, job in jobs.items()}
    gate = [name for name, ls in lines.items() if any(GATE_CI.search(s) for s in ls)]
    full = [name for name, ls in lines.items() if any(_is_full_line(s) for s in ls)]
    inexact = [
        f"job {name}: `{s}` runs script_selfcheck.py but is not exactly `{CI_FULL_LINE_SHOWN}`"
        for name, ls in lines.items()
        for s in ls
        if not _is_unjudged(s) and not _is_full_line(s)
    ]
    global_vars = data.get("variables") if isinstance(data, dict) else None
    missing = []
    if not gate:
        missing.append(f"no job runs the gate: {todo_gate}")
    if not full:
        missing.append(f"no job runs the full script_selfcheck.py: {todo_self}")
    elif len(full) > 1:
        missing.append(
            f"more than one job runs the full script_selfcheck.py ({', '.join(full)}): {todo_self}"
        )
    missing += inexact
    for name in full:
        problems = _full_job_problems(name, jobs[name], global_vars)
        if problems:
            missing.append(
                f"job {name} runs the full script_selfcheck.py with: {'; '.join(problems)}"
            )
    if missing:
        return ("FAIL", "; ".join(missing))
    return (
        "PASS",
        f"job {', '.join(gate)} runs script_gate.py --ci, "
        f"job {', '.join(full)} the full script_selfcheck.py",
    )


@_named("instructions stay short")
def check_instructions(root: Path) -> tuple[str, str]:
    main = root / ".github" / "copilot-instructions.md"
    files = [(main, MAX_INSTRUCTIONS_LINES)]
    files += [
        (p, MAX_AGENT_LINES) for p in sorted((root / ".github" / "agents").glob("*.agent.md"))
    ]
    too_long, missing = [], []
    for path, limit in files:
        if not path.is_file():
            missing.append(path.relative_to(root).as_posix())
            continue
        n = len(path.read_text(encoding="utf-8").splitlines())
        if n > limit:
            too_long.append(f"{path.relative_to(root).as_posix()} has {n} lines (max {limit})")
    if missing:
        return ("FAIL", f"{', '.join(missing)} is missing")
    if too_long:
        return ("FAIL", "; ".join(too_long) + ": shorten it")
    return ("PASS", f"{len(files)} files within their limits")


@_named("evaluation is fresh")
def check_evaluation(root: Path) -> tuple[str, str]:
    path = root / "evals" / "runs.jsonl"
    todo = "run `python script_eval.py --sample` at least"
    if not path.is_file():
        return ("UNMEASURED", "evals/runs.jsonl is missing: no evaluation recorded here")
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return ("FAIL", f"evals/runs.jsonl has no run: {todo}")
    at = datetime.fromisoformat(json.loads(lines[-1])["at"])
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    days = _days_since(at.astimezone(UTC).date())
    if days > MAX_EVAL_DAYS:
        return ("FAIL", f"the last evaluation was {days} days ago: {todo}")
    return ("PASS", f"the last evaluation was {days} days ago")


@_named("evidence is fresh")
def check_evidence(root: Path) -> tuple[str, str]:
    path = root / "docs" / "factory" / "EVIDENCE.md"
    todo = "run `python script_evidence.py`"
    if not path.is_file():
        return ("UNMEASURED", "docs/factory/EVIDENCE.md is missing")
    m = re.search(r"Generated (\d{4}-\d{2}-\d{2})", path.read_text(encoding="utf-8"))
    if not m:
        return ("FAIL", f"EVIDENCE.md has no 'Generated' date: {todo}")
    days = _days_since(date.fromisoformat(m.group(1)))
    if days > MAX_EVIDENCE_DAYS:
        return ("FAIL", f"EVIDENCE.md was generated {days} days ago: {todo}")
    return ("PASS", f"EVIDENCE.md was generated {days} days ago")


def _numbers(text: str) -> set[int]:
    found: set[int] = set()
    for m in Q_REF.finditer(text):
        first = int(m.group(1))
        last = int(m.group(2)) if m.group(2) else first
        found |= set(range(first, last + 1)) if 0 <= last - first <= 100 else {first, last}
    return found


def _relevant_decisions(spec: str) -> set[int]:
    """Numbers in the first cell of each row of a spec's "Relevant Decisions" table."""
    found: set[int] = set()
    inside = False
    for line in spec.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower() == "relevant decisions"
            continue
        if inside and line.lstrip().startswith("|"):
            cells = line.split("|")
            if len(cells) > 2:
                found |= _numbers(cells[1])
    return found


@_named("cited decisions exist")
def check_decisions(root: Path) -> tuple[str, str]:
    known: set[int] = set()
    decisions = root / "docs" / "decisions.md"
    if decisions.is_file():
        text = decisions.read_text(encoding="utf-8")
        known |= {int(n) for n in re.findall(r"^## Q(\d+):", text, re.M)}
    for spec in sorted((root / "docs").glob("*-impl-spec.md")):
        known |= _relevant_decisions(spec.read_text(encoding="utf-8"))
    first_file: dict[int, str] = {}
    for path in sorted((root / "src").rglob("*.py")):
        for n in sorted(_numbers(path.read_text(encoding="utf-8", errors="replace"))):
            first_file.setdefault(n, path.relative_to(root).as_posix())
    missing = sorted(set(first_file) - known)
    if missing:
        shown = ", ".join(f"Q{n} ({first_file[n]})" for n in missing[:12])
        more = f" and {len(missing) - 12} more" if len(missing) > 12 else ""
        return (
            "FAIL",
            f"{shown}{more}: add `## Q<n>:` to docs/decisions.md, or the row to the spec's "
            "Relevant Decisions",
        )
    return ("PASS", f"{len(first_file)} cited numbers, each recorded")


@_named("lessons are kept")
def check_lessons(root: Path) -> tuple[str, str]:
    store = root / "docs" / "factory" / "lessons.yaml"
    if not store.is_file():
        return (
            "UNMEASURED",
            "docs/factory/lessons.yaml is missing: python script_lessons.py harvest",
        )
    items = lessons.load(store)
    today = datetime.now(UTC).date()
    problems = []
    late = lessons.overdue(items, today)
    if late:
        ages = ", ".join(
            f"{i['id']} ({_days_since(date.fromisoformat(str(i['date'])))} days)" for i in late
        )
        problems.append(
            f"open longer than {lessons.MAX_OPEN_DAYS} days: {ages}; "
            "close or reject them (python script_lessons.py close|reject)"
        )
    gone = lessons.missing_rule_tests(items, root)
    if gone:
        tests = ", ".join(f"{i['id']} ({i.get('encoded_in')})" for i in gone)
        problems.append(f"rule lessons whose test is missing: {tests}")
    if problems:
        return ("FAIL", "; ".join(problems))
    open_n = sum(1 for i in items if i.get("status") == "open")
    return ("PASS", f"{len(items)} lessons, {open_n} open, none overdue")


DECLARED_SURVIVORS = "mutation-survivors.txt"  # script_mutate.py's; only a person writes it


@_named("declared survivors are a person's")
def check_declared_survivors(root: Path) -> tuple[str, str]:
    """Q121: a line of mutation-survivors.txt HEAD does not have was not committed by a person."""
    if not _is_checkout(root):
        return ("UNMEASURED", f"not a git checkout: cannot compare {DECLARED_SURVIVORS} with HEAD")
    path = root / DECLARED_SURVIVORS
    if not path.is_file():
        return ("PASS", f"no {DECLARED_SURVIVORS}: nothing declared")
    head = _git(root, "show", f"HEAD:{DECLARED_SURVIVORS}")
    committed = (
        {line.strip() for line in head.stdout.splitlines()} if head.returncode == 0 else set()
    )
    current = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    added = [line for line in current if line and line not in committed]
    if added:
        return (
            "FAIL",
            f"{len(added)} line(s) of {DECLARED_SURVIVORS} not in HEAD, first {added[0][:80]!r}: "
            "a person reads and commits them; an agent kills the survivor with a test instead",
        )
    return ("PASS", f"{sum(1 for line in current if line)} lines, every one committed")


# --- slow checks ----------------------------------------------------------------------------


def _status(root: Path) -> dict[str, str]:
    """`git status --porcelain -z` as path -> XY: untracked files ("??") and the ignored
    ones a test could write ("!!", tests/x.json, debug_*, .env), but not FOOTPRINT_SKIPS."""
    entries = _git(
        root, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored=matching"
    ).stdout.split("\0")
    found: dict[str, str] = {}
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        rel = entry[3:]
        if not (
            FOOTPRINT_SKIPS & set(rel.rstrip("/").split("/")) or rel.endswith((".pyc", ".pyo"))
        ):
            found[rel] = entry[:2]
        if entry[0] in "RC":  # a rename or copy is followed by its original path
            i += 1
    return found


def _footprint(root: Path) -> dict[str, tuple[str, int, int]]:
    """Every path git reports as changed or untracked, plus everything under data/:
    its status, size and mtime. A test that rewrites a tracked file changes its status."""
    status = _status(root)
    paths = set(status)
    data = root / "data"
    if data.is_dir():
        paths |= {p.relative_to(root).as_posix() for p in data.rglob("*") if p.is_file()}
    stamp: dict[str, tuple[str, int, int]] = {}
    for rel in paths:
        try:
            st = (root / rel).stat()
        except OSError:
            stamp[rel] = (status.get(rel, ""), -1, -1)
            continue
        stamp[rel] = (status.get(rel, ""), st.st_size, st.st_mtime_ns)
    return stamp


@_named("tests pass and write nothing")
def check_tests_write_nothing(root: Path) -> tuple[str, str]:
    if not _is_checkout(root):
        return ("UNMEASURED", "not a git checkout: cannot tell new files from tracked ones")
    end = _slow_deadline()
    before = _footprint(root)
    try:
        code, stdout, _ = _run_tree(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            root,
            _nested_env(),
            end - time.monotonic(),
        )
    except subprocess.TimeoutExpired:
        return _over("pytest")
    after = _footprint(root)
    changed = sorted(
        rel for rel in before.keys() | after.keys() if before.get(rel) != after.get(rel)
    )
    problems = []
    if code != 0:
        counts = re.findall(r"(\d+) (failed|errors?)", stdout)
        what = ", ".join(f"{n} {kind}" for n, kind in counts) or f"pytest exit {code}"
        problems.append(f"{what}: python -m pytest -q")
    if changed:
        shown = ", ".join(changed[:8]) + (
            f" and {len(changed) - 8} more" if len(changed) > 8 else ""
        )
        problems.append(f"tests wrote {shown}: write under tmp_path instead")
    if problems:
        return ("FAIL", "; ".join(problems))
    last = (stdout.strip().splitlines() or [""])[-1]
    return ("PASS", f"{last}; nothing written outside tmp_path")


def _plants() -> tuple[tuple[str, str, str, re.Pattern[str]], ...]:
    """(step, file, text appended, the gate's `new` line that must name it)."""
    src, test = re.escape(PLANT_SRC), re.escape(PLANT_TEST)
    return (
        ("lint", PLANT_SRC, "import os\n", re.compile(rf"^{src}:\d+ [A-Z]+\d+ ")),
        ("format", PLANT_SRC, "x=1\n", re.compile(rf"^{src} needs `ruff format`")),
        ("types", PLANT_SRC, 'X: int = "s"\n', re.compile(rf"^{src}:\d+ (report\w+)? ")),
        (
            "tests",
            PLANT_TEST,
            f"def {PLANTED_TEST_NAME}():\n    assert False\n",
            re.compile(rf"^(FAILED|ERROR) {test}::{PLANTED_TEST_NAME}\b"),
        ),
        (
            "specs",
            PLANT_SPEC,
            "- **A999**: *given* a plant *when* the gate runs *then* it has no test\n",
            re.compile(rf"^{re.escape(PLANT_SPEC)} A999 has no test"),
        ),
        (
            "docs",
            PLANT_DOC,
            "See `src/incident_analyzer/selfcheck_planted.py`.\n",
            re.compile(rf"^{re.escape(PLANT_DOC)}:\d+ `src/incident_analyzer/selfcheck_planted"),
        ),
    )


def _gate(copy: Path, seconds: float, step: str) -> tuple[str, list[str], str]:
    """The verdict and new lines of the gate's `step` in `copy`; TimeoutExpired after `seconds`.

    Only the planted step runs: six full gates do not fit the slow deadline, and the other
    steps are not what is being proven."""
    cmd = [sys.executable, "script_gate.py", "--ci", "--json", "--step", step]
    code, stdout, stderr = _run_tree(cmd, copy, _nested_env(), seconds)
    for line in reversed(stdout.strip().splitlines()):
        try:
            out = json.loads(line)
        except json.JSONDecodeError:
            continue
        return str(out.get("verdict")), [str(t) for t in out.get("new", [])], ""
    tail = (stdout + stderr).strip().splitlines()[-1:] or [f"exit {code}"]
    return "?", [], tail[0]


def _copied(rel: str) -> bool:
    """The plants need src/, tests/, the scripts and pyproject.toml, and the tests read the
    tracked catalogs in data/*.yaml: never another data file (databases, exports) or .env*."""
    if rel.rsplit("/", 1)[-1].startswith(".env"):
        return False
    return not rel.startswith("data/") or ("/" not in rel[5:] and rel.endswith(".yaml"))


def copy_tracked(root: Path, dest: Path) -> int:
    """Copy root's tracked files into dest, leaving data/ and .env* out; the number copied."""
    tracked = [p for p in _git(root, "ls-files", "-z").stdout.split("\0") if p]
    n = 0
    for rel in filter(_copied, tracked):
        src = root / rel
        if src.is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / rel)
            n += 1
    return n


@_named("every gate step can fail")
def check_gate_steps(root: Path) -> tuple[str, str]:
    if not _is_checkout(root):
        return ("UNMEASURED", "not a git checkout: no tracked files to copy")
    end = _slow_deadline()
    start = time.monotonic()
    failed: list[str] = []
    over = False
    with tempfile.TemporaryDirectory(prefix="selfcheck-gate-") as tmp:
        copy = Path(tmp)
        copy_tracked(root, copy)
        _git(copy, "init", "-q")
        _git(copy, "add", "-A")
        for step, target, plant, line in _plants():
            path = copy / target
            if not path.is_file():
                failed.append(f"{step} (no {target} to plant into)")
                continue
            left = end - time.monotonic()
            if left <= 0:
                over = True
                break
            original = path.read_bytes()
            text = original.decode("utf-8").rstrip("\n")
            path.write_text(f"{text}\n\n\n{plant}", encoding="utf-8")
            try:
                verdict, new, error = _gate(copy, left, step)
            except subprocess.TimeoutExpired:
                over = True
                break
            finally:
                path.write_bytes(original)
            if verdict != "BLOCK" or not any(line.match(t) for t in new):
                why = error or f"gate said {verdict}, new: {new[:2]}"
                failed.append(f"{step} ({why})")
    secs = time.monotonic() - start
    if over:
        return _over("script_gate.py in the copy")
    if failed:
        return (
            "FAIL",
            f"a planted defect passed the gate for: {'; '.join(failed)}: "
            "make that step of script_gate.py able to block",
        )
    steps = ", ".join(step for step, *_ in _plants())
    return ("PASS", f"{steps}: each blocked its planted defect ({secs:.0f}s)")


FAST: tuple[CheckFn, ...] = (
    check_hooks,
    check_pre_commit,
    check_ci,
    check_instructions,
    check_evaluation,
    check_evidence,
    check_decisions,
    check_lessons,
    check_declared_survivors,
)


@_named("self-check tests pass")
def check_selfcheck_tests(root: Path) -> tuple[str, str]:
    if os.environ.get(NESTED_ENV) == "1":
        return ("UNMEASURED", "inside the self-check's own run: not started again")
    module = root / "tests" / "factory" / "test_selfcheck.py"
    if not module.is_file():
        return ("UNMEASURED", "tests/factory/test_selfcheck.py is missing")
    env = {k: v for k, v in _git_free_env().items() if k != NESTED_ENV}
    end = _slow_deadline()
    try:
        code, stdout, _ = _run_tree(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
            + ["-m", SELFCHECK_TESTS],
            root,
            env,
            end - time.monotonic(),
        )
    except subprocess.TimeoutExpired:
        return _over("pytest -m selfcheck_slow")
    last = (stdout.strip().splitlines() or [""])[-1]
    if code != 0 or "skipped" in last or "passed" not in last:
        what = last or f"pytest exit {code}"
        return ("FAIL", f'{what}: python -m pytest -m "{SELFCHECK_TESTS}"')
    return ("PASS", last)


SLOW: tuple[CheckFn, ...] = (check_tests_write_nothing, check_gate_steps, check_selfcheck_tests)


# --- running --------------------------------------------------------------------------------


def _guarded(fn: CheckFn, root: Path) -> Check:
    try:
        return fn(root)
    except Exception as exc:  # a broken check is reported, the others still run
        first = (str(exc).strip().splitlines() or [""])[0]
        name = getattr(fn, "name", fn.__name__)
        return Check(name, "FAIL", f"the check raised {type(exc).__name__}: {first}")


def run(root: Path, fast: bool) -> list[Check]:
    """Every check on `root`; a check that raises is a FAIL with its first line, never a crash.
    With `fast` each slow check is UNMEASURED; otherwise they share one SLOW_SECONDS deadline,
    or the outer run's DEADLINE_ENV when that comes first."""
    global _deadline
    results = [_guarded(fn, root) for fn in FAST]
    if fast:
        return results + [Check(getattr(fn, "name"), "UNMEASURED", SKIPPED_BY_FAST) for fn in SLOW]
    _deadline = _new_deadline()
    try:
        return results + [_guarded(fn, root) for fn in SLOW]
    finally:
        _deadline = None


def judged(checks: list[Check], allowed: Iterable[str] = ()) -> list[Check]:
    """With names allowed to stay unmeasured, every other UNMEASURED becomes a FAIL."""
    names = set(allowed)
    if not names:
        return list(checks)
    return [
        Check(c.name, "FAIL", f"{c.detail} (unmeasured, and not --allow-unmeasured)")
        if c.verdict == "UNMEASURED" and c.name not in names
        else c
        for c in checks
    ]


def _verdict(checks: list[Check], allowed: Iterable[str] = ()) -> str:
    names = set(allowed)
    allowed_unmeasured = {c for c in checks if c.verdict == "UNMEASURED" and c.name in names}
    verdicts = {c.verdict for c in judged(checks, names) if c not in allowed_unmeasured}
    if "FAIL" in verdicts:
        return "FAIL"
    return "UNMEASURED" if "UNMEASURED" in verdicts else "PASS"


def exit_code(checks: list[Check], allowed: Iterable[str] = ()) -> int:
    """0 all pass (an allowed UNMEASURED counts as a pass), 1 any FAIL, 78 unmeasured only."""
    return {"PASS": 0, "FAIL": 1, "UNMEASURED": 78}[_verdict(checks, allowed)]


class _Parser(argparse.ArgumentParser):
    """A usage error is one line on stderr and exit 2."""

    def error(self, message: str) -> NoReturn:
        self.exit(2, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    ap = _Parser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--fast", action="store_true", help="skip the slow checks")
    ap.add_argument("--json", action="store_true", help="one JSON object instead of lines")
    ap.add_argument("--root", type=Path, default=None, help="repository to check (default: this)")
    ap.add_argument(
        "--allow-unmeasured",
        action="append",
        default=[],
        metavar="NAME",
        help="this check may stay unmeasured (repeatable); any other UNMEASURED is a FAIL",
    )
    args = ap.parse_args(argv)

    allowed = args.allow_unmeasured
    slow_names = {getattr(fn, "name") for fn in SLOW}
    if args.fast and allowed:
        ap.error("--allow-unmeasured cannot go with --fast: --fast leaves every slow check out")
    for name in allowed:
        if name in slow_names:
            ap.error(f"--allow-unmeasured {name!r}: a slow check may never stay unmeasured")
    checks = judged(run(args.root or ROOT, args.fast), allowed)
    verdict = _verdict(checks, allowed)
    if args.json:
        print(json.dumps({"verdict": verdict, "checks": [asdict(c) for c in checks]}))
        return exit_code(checks, allowed)
    for c in checks:
        print(f"{c.verdict} {c.name}: {c.detail}")
    counts = {v: sum(1 for c in checks if c.verdict == v) for v in ("PASS", "FAIL", "UNMEASURED")}
    print(
        f"SELFCHECK {verdict} ({counts['PASS']} pass, {counts['FAIL']} fail, "
        f"{counts['UNMEASURED']} unmeasured)"
    )
    return exit_code(checks, allowed)


if __name__ == "__main__":
    sys.exit(main())
