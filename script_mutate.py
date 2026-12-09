"""Mutation testing (Q121): typical mistakes made one at a time; one no test catches survives.

    python script_mutate.py src/incident_analyzer/feedback/parser.py [more.py ...] [--tests T]
    python script_mutate.py --changed   # the .py files under src/ and the root scripts that
                                        # changed vs HEAD (untracked ones too)
    python script_mutate.py ... --json  # one JSON object instead of lines

Operators (AST, one change per mutant): `cmp` flips a comparison, `bool` swaps and/or and
drops a `not`, `const` flips True/False, adds 1 to an int and empties a string, `return`
returns None instead, `call` replaces a call statement by `pass`. Docstrings, `__all__`,
type annotations and logging calls are never mutated. At most MAX_MUTANTS per module, every
k-th in source order.

Each mutant runs in a throwaway copy of the repository (tracked files plus untracked ones
that are not ignored; never data/ or .env*), without the caller's GIT_* variables, with the
tests that import the module (or --tests, or the whole fast suite). The unmutated copy must
pass first, else the module is UNMEASURED. A mutant is killed when pytest fails or times out.

The result is stored at .gate/mutation/<hash>.json, hash = sha256 of the module, the tests
used, the conftest.py files on their paths, this script and the timeout, and reused until one
of them changes. A mutant that times out is run again alone; only a second timeout kills it.
One run ends by MAX_SECONDS: a module it did not finish is UNMEASURED "deadline", unless the
survivors it already found put it below MIN_SCORE whatever the rest would do (then FAIL, never
stored); so is one whose run broke (a copy or a write that failed); the others still
report. Exit 0 when every module scores at least MIN_SCORE, 1 when one is below or
mutation-survivors.txt has a bad line, 78 when none is below but one is unmeasured.

Declared survivors: mutation-survivors.txt at the repository root, one line per mutant no
reasonable test can kill (a help text, a temp-folder name), never a behaviour. Only a person
writes it (Q121): it is read from HEAD, so an uncommitted line silences nothing, and the
self-check fails on a line HEAD does not have. Two identical lines are a finding.

    <module>  <qualname>  <op>  <from> -> <to>  # <why, at least 40 characters>

<qualname> is the enclosing function (`Class.method`, `outer.inner`) or `<module>`. One line
covers one mutant: more survivors that match than lines FAIL. A declared survivor leaves the
score and the FAIL. A line FAILs when its mutant was run and killed (stale: delete it, so the
list only shrinks), when its reason is short, when its module is gone, or when it is not in
this format. A declaration whose mutant this run did not sample is neither stale nor counted.
When the file differs from HEAD, --changed also measures every module it names.
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import script_selfcheck as sc

ROOT = Path(__file__).resolve().parent
SELF = Path(__file__).resolve()
MIN_SCORE = 0.8
MAX_MUTANTS = 60
TIMEOUT_SECONDS = 60.0
MAX_SECONDS = 600.0  # one whole run; what is not finished by then is UNMEASURED "deadline"
MAX_SURVIVORS_SHOWN = 10
RESULTS = Path(".gate") / "mutation"
FAST_ONLY = "not selfcheck_slow"
SHOWN_CHARS = 60
DECLARED = "mutation-survivors.txt"
MIN_REASON = 40
OPS = ("cmp", "bool", "const", "return", "call")
TOP_SCOPE = "<module>"
DECLARATION_FORMAT = "<module>  <qualname>  <op>  <from> -> <to>  # <why>"
_DECLARATION = re.compile(rf"^(\S+\.py)\s+(\S+)\s+({'|'.join(OPS)})\s+(\S.*?) -> (.*?)\s+#\s*(.*)$")

CMP_SWAP: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.GtE,
    ast.GtE: ast.Lt,
    ast.Gt: ast.LtE,
    ast.LtE: ast.Gt,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}
LOG_METHODS = frozenset({"debug", "info", "warning", "error", "exception", "critical", "log"})
LOGGER_NAMES = frozenset({"logging", "logger", "log", "_log", "_logger"})


@dataclass(frozen=True)
class Mutant:
    line: int
    scope: str  # the enclosing function's qualname, or TOP_SCOPE
    op: str
    from_: str
    to: str
    source: str  # the whole mutated module


@dataclass(frozen=True)
class Declared:
    """One line of mutation-survivors.txt: a survivor no reasonable test can kill."""

    module: str
    scope: str
    op: str
    from_: str
    to: str
    reason: str

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.scope, self.op, self.from_, self.to)

    @property
    def shown(self) -> str:
        return f"{self.scope} {self.op} {self.from_} -> {self.to}"


class _Deadline(Exception):
    """MAX_SECONDS ran out before this module was measured."""


# --- making mutants -------------------------------------------------------------------------


def _shown(node: ast.AST) -> str:
    text = ast.unparse(node)  # an expression or a simple statement: always one line
    return text if len(text) <= SHOWN_CHARS else text[: SHOWN_CHARS - 3] + "..."


def _is_log_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    owner = node.func.value
    return (
        node.func.attr in LOG_METHODS and isinstance(owner, ast.Name) and owner.id in LOGGER_NAMES
    )


def _untouchable(tree: ast.Module) -> set[int]:
    """ids of the nodes never mutated: docstrings, __all__, annotations, logging calls."""
    roots: list[ast.AST] = []
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    roots.append(body[0])
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.returns:
            roots.append(node.returns)
        if isinstance(node, ast.arg) and node.annotation:
            roots.append(node.annotation)
        if isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
        if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                roots.append(node)
        if isinstance(node, ast.JoinedStr) or _is_log_call(node):
            roots.append(node)
        if isinstance(node, ast.Expr) and _is_log_call(node.value):
            roots.append(node)
    return {id(sub) for r in roots for sub in ast.walk(r)}


def _changes(node: ast.AST) -> Iterator[tuple[str, Callable[[ast.AST], ast.AST]]]:
    """(op, how to change a copy of node) for every mutant this node gives."""
    if isinstance(node, ast.Compare):
        for i, cmp in enumerate(node.ops):
            swap = CMP_SWAP.get(type(cmp))
            if swap is not None:

                def flip(n: ast.AST, i: int = i, swap: type[ast.cmpop] = swap) -> ast.AST:
                    assert isinstance(n, ast.Compare)
                    n.ops[i] = swap()
                    return n

                yield "cmp", flip
    elif isinstance(node, ast.BoolOp):

        def swap_bool(n: ast.AST) -> ast.AST:
            assert isinstance(n, ast.BoolOp)
            n.op = ast.Or() if isinstance(n.op, ast.And) else ast.And()
            return n

        yield "bool", swap_bool
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):

        def drop_not(n: ast.AST) -> ast.AST:
            assert isinstance(n, ast.UnaryOp)
            return n.operand

        yield "bool", drop_not
    elif isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool):
            yield "const", lambda n: ast.Constant(not value)
        elif isinstance(value, int):
            yield "const", lambda n: ast.Constant(value + 1)
        elif isinstance(value, str) and value:
            yield "const", lambda n: ast.Constant("")
    elif isinstance(node, ast.Return) and node.value is not None:
        if not (isinstance(node.value, ast.Constant) and node.value.value is None):
            yield "return", lambda n: ast.Return(ast.Constant(None))
    elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        yield "call", lambda n: ast.Pass()


class _Replace(ast.NodeTransformer):
    def __init__(self, target: ast.AST, change: Callable[[ast.AST], ast.AST]) -> None:
        self.target, self.change, self.after = target, change, target

    def visit(self, node: ast.AST) -> ast.AST:
        if node is self.target:
            self.after = self.change(node)
            return self.after
        return self.generic_visit(node)


def _scopes(tree: ast.Module) -> dict[int, str]:
    """id(node) -> qualname of the function or class whose body holds it, or TOP_SCOPE.
    Decorators, defaults and bases belong to the scope the definition is in."""
    found: dict[int, str] = {}

    def walk(node: ast.AST, chain: tuple[str, ...]) -> None:
        found[id(node)] = ".".join(chain) or TOP_SCOPE
        inner: set[int] = set()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            inner = {id(n) for n in node.body}
        for child in ast.iter_child_nodes(node):
            walk(child, (*chain, getattr(node, "name", "")) if id(child) in inner else chain)

    walk(tree, ())
    return found


def mutants(source: str) -> list[Mutant]:
    """Every mutant of source, in source order, each differing from it in one node."""
    tree = ast.parse(source)
    original = ast.unparse(tree)
    skip = _untouchable(tree)
    scopes = _scopes(tree)
    nodes = list(ast.walk(tree))
    found: list[Mutant] = []
    for index, node in enumerate(nodes):
        if id(node) in skip:
            continue
        for op, change in _changes(node):
            twin = copy.deepcopy(tree)
            target = list(ast.walk(twin))[index]
            before = _shown(target)
            replace = _Replace(target, change)
            changed = ast.fix_missing_locations(replace.visit(twin))
            text = ast.unparse(changed)
            if text != original:
                line = getattr(node, "lineno", 0)
                after = _shown(replace.after)
                found.append(Mutant(line, scopes[id(node)], op, before, after, text))
    found.sort(key=lambda m: m.line)  # stable: walk order within a line
    return found


def select(found: list[Mutant], limit: int = MAX_MUTANTS) -> list[Mutant]:
    """All when there are at most `limit`, else every k-th in source order."""
    if len(found) <= limit:
        return list(found)
    return found[:: math.ceil(len(found) / limit)]


# --- which tests, and the stored result -----------------------------------------------------


def module_name(rel: str) -> str:
    parts = Path(rel).with_suffix("").parts
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(tree: ast.Module) -> set[str]:
    """Every module a file imports, and for `from a.b import c` also `a.b.c`."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names |= {f"{node.module}.{alias.name}" for alias in node.names}
    return names


def tests_for(root: Path, rel: str) -> list[str]:
    """The test files under tests/ whose `ast` imports name the module (any import form; for a
    package, any of its submodules too). Text is never matched: a test that only mentions the
    dotted name as data does not test the module."""
    name = module_name(rel)
    found = []
    for path in sorted((root / "tests").rglob("*.py")):
        try:
            imported = _imports(ast.parse(path.read_text(encoding="utf-8", errors="replace")))
        except SyntaxError:
            continue
        if any(n == name or n.startswith(name + ".") for n in imported):
            found.append(path.relative_to(root).as_posix())
    return found


def conftests(root: Path, tests: list[str]) -> list[str]:
    """Every conftest.py pytest loads for these tests: in each one's folder and above it."""
    found: set[str] = set()
    for name in tests:
        folder = root / name
        folder = folder if folder.is_dir() else folder.parent
        while True:
            if (folder / "conftest.py").is_file():
                found.add((folder / "conftest.py").relative_to(root).as_posix())
            if folder == root or root not in folder.parents:
                break
            folder = folder.parent
    return sorted(found)


def result_hash(root: Path, rel: str, tests: list[str], timeout: float = TIMEOUT_SECONDS) -> str:
    """sha256 of this script, the timeout, the module, the tests and their conftest.py files."""
    h = hashlib.sha256()
    h.update(hashlib.sha256(SELF.read_bytes()).hexdigest().encode() + b"\0")
    h.update(f"timeout={float(timeout)!r}".encode() + b"\0")
    for name in [rel, *sorted(tests), *conftests(root, tests)]:
        h.update(name.encode() + b"\0")
        path = root / name
        files = sorted(path.rglob("*.py")) if path.is_dir() else [path] if path.exists() else []
        for f in files:
            h.update(f.read_bytes() + b"\0")
    return h.hexdigest()


def _stored(root: Path, digest: str) -> dict | None:
    path = root / RESULTS / f"{digest}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _store(root: Path, result: dict) -> None:
    folder = root / RESULTS
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{result['hash']}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")


# --- running --------------------------------------------------------------------------------


def _copy(root: Path, dest: Path) -> int:
    """Tracked files plus untracked ones git does not ignore (a new module and its tests)."""
    n = sc.copy_tracked(root, dest)
    listed = sc._git(root, "ls-files", "-z", "--others", "--exclude-standard")
    untracked = (p for p in listed.stdout.split("\0") if p and not p.startswith("data/"))
    for rel in filter(sc._copied, untracked):  # data/: only what git tracks, never an export
        if (root / rel).is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / rel, dest / rel)
            n += 1
    return n


def _workdir(tmp: str, worker: int) -> Path:
    """Worker n's copy; its pytest basetemp is the copy's sibling, so no two workers share one."""
    return Path(tmp) / f"w{worker}" / "repo"


def _pytest(copy_root: Path, tests: list[str], timeout: float) -> tuple[bool, str, bool]:
    """(passed, last line, timed out); a timeout is a failure."""
    basetemp = copy_root.parent / "basetemp"
    cmd = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"]
    cmd += ["-m", FAST_ONLY, f"--basetemp={basetemp}", *tests]
    # the copy's src/ before the editable install's, which points at the real repository
    env = {
        **sc._nested_env(),
        "PYTHONPATH": os.pathsep.join([str(copy_root / "src"), str(copy_root)]),
        # a mutant can have the original's size and mtime second: a cached .pyc would hide it
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    try:
        code, stdout, stderr = sc._run_tree(cmd, copy_root, env, timeout)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout:g} s", True
    last = ((stdout + stderr).strip().splitlines() or [f"exit {code}"])[-1]
    return code == 0, last, False


def _limit(timeout: float, deadline: float | None) -> tuple[float, bool]:
    """(seconds this pytest gets, whether the run's deadline cut them); _Deadline when past."""
    if deadline is None:
        return timeout, False
    left = deadline - time.monotonic()
    if left <= 0:
        raise _Deadline
    return min(timeout, left), left < timeout


def _key(m: Mutant) -> list[str]:
    return [m.scope, m.op, m.from_, m.to]


def _result(
    rel: str, digest: str, chosen: list[Mutant], survived: list[Mutant], timed_out: int
) -> dict:
    total = len(chosen)
    killed = total - len(survived)
    score = round(killed / total, 3) if total else 1.0
    return {
        "module": rel,
        "hash": digest,
        "status": "PASS" if score >= MIN_SCORE else "FAIL",
        "mutants": total,
        "killed": killed,
        "timed_out": timed_out,  # counted as killed: an endless loop is caught behaviour
        "score": score,
        "survivors": [
            {"line": m.line, "scope": m.scope, "op": m.op, "from": m.from_, "to": m.to}
            for m in survived
        ],
        "run": [_key(m) for m in chosen],  # every mutant run: a declaration is stale only here
    }


def _partial(rel: str, digest: str, chosen: list[Mutant], outcomes: list[str]) -> dict:
    """What a deadline left: the finished mutants, for `judged` to decide FAIL or UNMEASURED."""
    finished = [(m, o) for m, o in zip(chosen, outcomes) if o not in ("deadline", "skipped")]
    return {
        "module": rel,
        "hash": digest,
        "status": "PARTIAL",
        "mutants": len(chosen),
        "finished": len(finished),
        "timed_out": sum(1 for _, o in finished if o == "timed out"),
        "survivors": [
            {"line": m.line, "scope": m.scope, "op": m.op, "from": m.from_, "to": m.to}
            for m, o in finished
            if o == "survived"
        ],
        "run": [_key(m) for m, _ in finished],
    }


def _unmeasured(rel: str, digest: str, why: str) -> dict:
    return {"module": rel, "hash": digest, "status": "UNMEASURED", "why": why}


def _run(
    root: Path,
    rel: str,
    used: list[str],
    source: str,
    chosen: list[Mutant],
    timeout: float,
    deadline: float | None,
    tmp: str,
) -> tuple[list[str], str]:
    """Each mutant's outcome ("killed", "survived", "timed out", or "deadline" when the run's
    deadline came first) in order, or ([], why). A timeout in the pool is run again alone."""
    first = _workdir(tmp, 0)
    first.mkdir(parents=True)
    if not sc._is_checkout(root) or _copy(root, first) == 0:
        return [], "not a git checkout: nothing to copy"
    seconds, cut = _limit(timeout, deadline)
    passed, last, timed = _pytest(first, used, seconds)
    if timed and cut:
        raise _Deadline
    if not passed:
        return [], f"the unmutated tests do not pass: {last}"
    workers = max(1, min(4, os.cpu_count() or 1, len(chosen)))
    copies: queue.Queue[Path] = queue.Queue()
    copies.put(first)
    for w in range(1, workers):
        other = _workdir(tmp, w)
        shutil.copytree(first, other, symlinks=True)
        copies.put(other)
    broken = threading.Event()  # one mutant's run raised: the others stop instead of running

    def one(m: Mutant, where: Path) -> str:
        target = where / rel
        try:
            seconds, cut = _limit(timeout, deadline)
        except _Deadline:
            return "deadline"
        try:
            target.write_text(m.source, encoding="utf-8")
            passed, _, timed = _pytest(where, used, seconds)
        finally:
            target.write_text(source, encoding="utf-8")
        if timed and cut:
            return "deadline"
        return "survived" if passed else "timed out" if timed else "killed"

    def outcome(m: Mutant) -> str:
        if broken.is_set():
            return "skipped"
        where = copies.get()
        try:
            return one(m, where)
        except BaseException:
            broken.set()
            raise
        finally:
            copies.put(where)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(outcome, chosen))
    # under contention a slow test can time out: only a second, lone timeout kills a mutant
    for i, (m, o) in enumerate(zip(chosen, outcomes)):
        if o == "timed out":
            again = one(m, first)
            outcomes[i] = "killed" if again == "killed" else again
    return outcomes, ""


def measure(
    root: Path,
    rel: str,
    tests: list[str] | None = None,
    timeout: float = TIMEOUT_SECONDS,
    deadline: float | None = None,
) -> dict:
    """The module's result: stored if its hash is known, else measured (and then stored).
    `deadline` is a time.monotonic() moment: not finished by then, the module is UNMEASURED."""
    used = (tests if tests is not None else tests_for(root, rel)) or ["tests"]
    digest = result_hash(root, rel, used, timeout)
    stored = _stored(root, digest)
    if stored is not None:
        return stored
    try:
        source = (root / rel).read_text(encoding="utf-8")
        chosen = select(mutants(source))
    except (OSError, SyntaxError, ValueError) as exc:
        return _unmeasured(rel, digest, f"cannot read the module: {exc}")
    try:
        with tempfile.TemporaryDirectory(prefix="mutate-") as tmp:
            outcomes, why = _run(root, rel, used, source, chosen, timeout, deadline, tmp)
    except _Deadline:
        return _unmeasured(rel, digest, f"deadline: the run's {MAX_SECONDS:g} s ran out first")
    except (OSError, subprocess.SubprocessError) as exc:  # shutil.Error is an OSError
        return _unmeasured(rel, digest, f"the run broke: {type(exc).__name__}: {exc}")
    if why:
        return _unmeasured(rel, digest, why)
    if "deadline" in outcomes or "skipped" in outcomes:
        return _partial(rel, digest, chosen, outcomes)  # judged against MIN_SCORE, never stored
    survived = [m for m, o in zip(chosen, outcomes) if o == "survived"]
    result = _result(rel, digest, chosen, survived, outcomes.count("timed out"))
    _store(root, result)
    return result


def survivors_changed(root: Path) -> bool:
    """mutation-survivors.txt differs from HEAD's (or HEAD has none and the file is here)."""
    if not (root / DECLARED).is_file():
        return False
    differs = sc._git(root, "diff", "--quiet", "HEAD", "--", DECLARED).returncode != 0
    return differs or sc._git(root, "cat-file", "-e", f"HEAD:{DECLARED}").returncode != 0


def changed(root: Path) -> list[str]:
    """The .py files under src/ and at the root changed vs HEAD or untracked, that exist; and,
    when mutation-survivors.txt differs from HEAD, every module it names."""
    diff = sc._git(root, "diff", "--name-only", "HEAD").stdout.splitlines()
    new = sc._git(root, "ls-files", "--others", "--exclude-standard").stdout.splitlines()
    picked = {
        p
        for p in diff + new
        if p.endswith(".py") and (p.startswith("src/") or "/" not in p) and (root / p).is_file()
    }
    if survivors_changed(root):
        picked |= {m for m in named(root) if (root / m).is_file()}
    return sorted(picked)


# --- declared survivors --------------------------------------------------------------------


def _declared_lines(root: Path) -> Iterator[tuple[int, str]]:
    """The committed file's lines (`git show HEAD:...`): the working tree's file never silences
    a survivor, so only what a person committed counts (Q121). No checkout or no file: none."""
    if not sc._is_checkout(root):  # inside another checkout, HEAD would be that one's
        return
    try:
        p = sc._git(root, "show", f"HEAD:{DECLARED}")
    except OSError:
        return
    if p.returncode != 0:
        return
    for n, raw in enumerate(p.stdout.splitlines(), 1):
        line = raw.strip()
        if line and not line.startswith("#"):
            yield n, line


def _working_lines(root: Path) -> Iterator[str]:
    try:
        text = (root / DECLARED).read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    stripped = (ln.strip() for ln in text.splitlines())
    yield from (s for s in stripped if s and not s.startswith("#"))  # an indented comment too


def named(root: Path) -> list[str]:
    """The module each line of the working tree's file names (its first word): what --changed
    measures when that file differs from HEAD, well-formed or not."""
    return sorted({line.split()[0] for line in _working_lines(root)})


def declarations(root: Path) -> tuple[list[Declared], list[str]]:
    """The lines of mutation-survivors.txt (none when it is missing), and one problem for each
    line not in DECLARATION_FORMAT or naming a module that does not exist."""
    found, problems = [], []
    first_seen: dict[str, int] = {}
    for n, line in _declared_lines(root):
        if line in first_seen:
            problems.append(
                f"{DECLARED}:{n}: duplicates line {first_seen[line]}: a person must delete one"
            )
            continue
        first_seen[line] = n
        match = _DECLARATION.match(line)
        if match is None:
            problems.append(
                f"{DECLARED}:{n}: malformed, a person must rewrite it as `{DECLARATION_FORMAT}`"
            )
            continue
        declared = Declared(*(part.strip() for part in match.groups()))
        if not (root / declared.module).is_file():
            problems.append(
                f"{DECLARED}:{n}: {declared.module} does not exist: a person must delete the line"
            )
            continue
        found.append(declared)
    return found, problems


def _survivor_key(s: dict) -> tuple[str, str, str, str]:
    return (s.get("scope", TOP_SCOPE), s["op"], s["from"], s["to"])


def judged(result: dict, declared: list[Declared]) -> dict:
    """The result with the module's declared survivors left out of the score and the FAIL:
    one declaration for one survivor; a declaration is stale only when its mutant ran here
    and was killed, and one this run did not sample is neither stale nor counted."""
    if result["status"] == "UNMEASURED":
        return result
    mine = [d for d in declared if d.module == result["module"]]
    wanted = Counter(d.key for d in mine)
    alive = Counter(_survivor_key(s) for s in result["survivors"])
    ran = Counter(tuple(k) for k in result.get("run", []))
    covered: Counter[tuple[str, str, str, str]] = Counter()
    left = []
    for s in result["survivors"]:
        key = _survivor_key(s)
        if covered[key] < wanted[key]:
            covered[key] += 1
        else:
            left.append(s)
    if result["status"] == "PARTIAL":
        n, k = result["mutants"], result["finished"]
        best = round((n - len(left)) / n, 3) if n else 1.0  # every unfinished mutant killed
        if best >= MIN_SCORE:
            return _unmeasured(
                result["module"],
                result["hash"],
                f"deadline: the run's {MAX_SECONDS:g} s ran out after {k} of {n} mutants",
            )
        return {
            **result,
            "status": "FAIL",
            "killed": n - len(left),
            "score": best,
            "declared": sum(covered.values()),
            "survivors": left,
            "why": f"deadline: {k} of {n} run, already below {MIN_SCORE}",
        }
    shown = {d.key: d.shown for d in mine}
    over = [
        f"{shown[k]}: {alive[k]} survivors, {n} declared" for k, n in wanted.items() if alive[k] > n
    ]
    stale = [shown[k] for k, n in wanted.items() if min(n - alive[k], ran[k] - alive[k]) > 0]
    short = [d.shown for d in mine if len(d.reason) < MIN_REASON]
    declared_n = sum(covered.values())
    counted = result["mutants"] - declared_n
    score = round(result["killed"] / counted, 3) if counted else 1.0
    bad = score < MIN_SCORE or over or stale or short
    return {
        **result,
        "status": "FAIL" if bad else "PASS",
        "score": score,
        "declared": declared_n,
        "survivors": left,
        "over": over,
        "stale": stale,
        "short": short,
    }


# --- output ---------------------------------------------------------------------------------


def lines(results: list[dict]) -> list[str]:
    out = []
    for r in results:
        if r["status"] == "UNMEASURED":
            out.append(f"UNMEASURED {r['module']}: {r['why']}")
            continue
        partial = bool(r.get("why"))  # a deadline FAIL: over every chosen mutant
        counted = r["mutants"] - (0 if partial else r.get("declared", 0))
        head = f"{r['status']} {r['module']}: {r['killed']}/{counted} ({r['score']:.2f})"
        head += f", {r['declared']} declared" if r.get("declared") else ""
        head += f", {r['timed_out']} timed out" if r.get("timed_out") else ""
        out.append(head)
        if r.get("why"):
            out.append(f"  {r['why']}")
        for s in r.get("over", []):
            out.append(f"  over {r['module']}: {s}: one line in {DECLARED} covers one mutant")
        for s in r.get("stale", []):
            out.append(f"  stale {r['module']}: {s} is killed now: delete it from {DECLARED}")
        for s in r.get("short", []):
            out.append(f"  short {r['module']}: {s}: the reason needs {MIN_REASON}+ characters")
        for s in r["survivors"][:MAX_SURVIVORS_SHOWN]:
            scope = s.get("scope", TOP_SCOPE)
            out.append(
                f"  survivor {r['module']}:{s['line']} {scope} {s['op']} {s['from']} -> {s['to']}"
            )
    return out


def exit_code(results: list[dict], problems: list[str] | None = None) -> int:
    statuses = {r["status"] for r in results}
    if "FAIL" in statuses or problems:
        return 1
    return 78 if "UNMEASURED" in statuses else 0


def _measured(root: Path, rel: str, args: argparse.Namespace, deadline: float) -> dict:
    """One module, judged; whatever breaks in it is its UNMEASURED line, not the run's end."""
    try:
        return measure(root, rel, args.tests, args.timeout, deadline)
    except Exception as exc:  # one module's crash must not hide the others' results
        return _unmeasured(rel, "", f"the run broke: {type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("modules", nargs="*", help="module paths relative to the repository")
    ap.add_argument("--changed", action="store_true", help="the .py files changed vs HEAD")
    ap.add_argument("--tests", action="append", default=None, help="test paths (repeatable)")
    ap.add_argument("--json", action="store_true", help="one JSON object instead of lines")
    ap.add_argument("--timeout", type=float, default=TIMEOUT_SECONDS, help="seconds per mutant")
    args = ap.parse_args(argv)
    deadline = time.monotonic() + MAX_SECONDS
    declared, problems = declarations(root)
    modules = list(args.modules) + (changed(root) if args.changed else [])
    if not modules and not args.changed:
        ap.error("name a module or pass --changed")
    results = [
        judged(_measured(root, rel, args, deadline), declared) for rel in dict.fromkeys(modules)
    ]
    code = exit_code(results, problems)
    if args.json:
        print(json.dumps({"exit": code, "declarations": problems, "modules": results}))
    else:
        shown = [f"FAIL {p}" for p in problems] + lines(results)
        print("\n".join(shown or ["nothing changed vs HEAD"]))
    return code


if __name__ == "__main__":
    sys.exit(main())
