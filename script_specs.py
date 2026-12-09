"""Specs held to their tests (Q123): every acceptance ID of a new-format spec has a test.

A new-format spec is a docs/*-impl-spec.md with a `Spec key: <key>` line. Its acceptance lines
are `- **A1**: *given* ... *when* ... *then* ...`. A test proves A1 when it is named
`test_A1_<words>` and marked `@pytest.mark.spec("<key>")` (or its module has
`pytestmark = pytest.mark.spec("<key>")`). Old specs, with no key, are history and ignored.

    python script_specs.py           one finding per line; exit 1 when there is any
    python script_specs.py --json    the findings as [{"key", "text"}] (the gate reads this)

The gate step `specs` runs it; whether those tests PASS is the gate's `tests` step.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
KEY_LINE = re.compile(r"^Spec key:\s*(\S+)\s*$", re.M)
KEY_SHAPE = re.compile(r"^[a-z0-9-]+$")
VERSION_LINE = re.compile(r"^Version:\s*(v\d+)\s*$", re.M)
A_LINE = re.compile(r"^- \*\*A(\d+)\*\*:(.*)$", re.M)
GWT = re.compile(r"^\s*\*given\*\s+\S.*\*when\*\s+\S.*\*then\*\s+\S")
OUT_OF_SCOPE = re.compile(r"^## Out of scope\s*$", re.M)
TEST_NAME = re.compile(r"^test_A(\d+)_\w+$")
RUN_HEADING = re.compile(r"^## ", re.M)
SPEC_LINE = re.compile(r"^- \*\*Spec\*\*:(.*)$", re.M)
SECTION = re.compile(r"^## ", re.M)
SKIP_MARKS = frozenset({"skip", "skipif", "xfail"})


@dataclass(frozen=True)
class Finding:
    key: str
    text: str


def _key(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


@dataclass
class Spec:
    path: str  # repo-relative
    key: str
    version: str
    ids: dict[int, int]  # id -> how many times declared
    malformed: list[int]
    has_out_of_scope: bool
    stray: list[str]  # lines under ## Acceptance that are not A-lines


def read_specs(root: Path) -> list[Spec]:
    specs = []
    for path in sorted((root / "docs").glob("*-impl-spec.md")):
        text = path.read_text(encoding="utf-8")
        m = KEY_LINE.search(text)
        if not m:
            continue
        ids: dict[int, int] = {}
        malformed = []
        for a in A_LINE.finditer(text):
            n = int(a.group(1))
            ids[n] = ids.get(n, 0) + 1
            if not GWT.match(a.group(2)):
                malformed.append(n)
        v = VERSION_LINE.search(text)
        specs.append(
            Spec(
                path.relative_to(root).as_posix(),
                m.group(1),
                v.group(1) if v else "",
                ids,
                malformed,
                bool(OUT_OF_SCOPE.search(text)),
                _stray(text),
            )
        )
    return specs


def _stray(text: str) -> list[str]:
    """Lines under `## Acceptance` that start `- ` but are not `- **A<n>**:` lines."""
    start = re.search(r"^## Acceptance\s*$", text, re.M)
    if not start:
        return []
    rest = text[start.end() :]
    end = SECTION.search(rest)
    body = rest[: end.start()] if end else rest
    return [
        line.strip()[:60]
        for line in body.splitlines()
        if line.startswith("- ") and not A_LINE.match(line)
    ]


def _is_mark(node: ast.expr) -> bool:
    """`pytest.mark` or a bare `mark` (from pytest import mark)."""
    if isinstance(node, ast.Attribute):
        return node.attr == "mark"
    return isinstance(node, ast.Name) and node.id == "mark"


def _mark_name(node: ast.expr) -> str:
    """'skip' for `pytest.mark.skip`, `mark.skip(...)` and the like, '' for anything else."""
    f = node.func if isinstance(node, ast.Call) else node
    if isinstance(f, ast.Attribute) and _is_mark(f.value):
        return f.attr
    return ""


def _own_nodes(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Every node of the function's own body, not inside a nested def, class or lambda."""
    out: list[ast.AST] = []
    nested = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
    todo: list[ast.AST] = [n for n in fn.body if not isinstance(n, nested)]
    while todo:
        node = todo.pop()
        out.append(node)
        todo += [c for c in ast.iter_child_nodes(node) if not isinstance(c, nested)]
    return out


def _pytest_call(node: ast.AST, names: tuple[str, ...]) -> bool:
    """`pytest.<name>(...)` for a name in names."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    owner = node.func.value
    return node.func.attr in names and isinstance(owner, ast.Name) and owner.id == "pytest"


def _asserts(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """The test's own body has an `assert`, or calls `pytest.raises` / `pytest.warns`."""
    return any(
        isinstance(n, ast.Assert) or _pytest_call(n, ("raises", "warns")) for n in _own_nodes(fn)
    )


def _skips_itself(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Its own body calls `pytest.skip(...)` or `pytest.xfail(...)`."""
    return any(_pytest_call(n, ("skip", "xfail")) for n in _own_nodes(fn))


def _marks_of(body: list[ast.stmt]) -> list[ast.expr]:
    """The marks of a `pytestmark = ...` assignment in a module or class body."""
    marks: list[ast.expr] = []
    for node in body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            value = node.value
            marks += value.elts if isinstance(value, ast.List | ast.Tuple) else [value]
    return marks


def _spec_mark(node: ast.expr) -> str | None:
    """'k' for `pytest.mark.spec("k")`, else None."""
    if not (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)):
        return None
    f = node.func
    if isinstance(f, ast.Attribute) and f.attr == "spec" and _is_mark(f.value):
        value = node.args[0].value
        return value if isinstance(value, str) else None
    return None


@dataclass(frozen=True)
class AcceptanceTest:
    where: str  # tests/x.py::test_A1_name
    number: int
    spec: str | None  # the marked key, None when unmarked
    skipped: bool = False  # skip, skipif or xfail on it or its module
    asserts: bool = True


def read_tests(root: Path) -> list[AcceptanceTest]:
    """Acceptance tests pytest collects: top-level functions and methods of top-level Test*
    classes, in tests/**/test_*.py and *_test.py. A nested or helper function never counts."""
    found = []
    paths = sorted((root / "tests").rglob("test_*.py")) + sorted(
        (root / "tests").rglob("*_test.py")
    )
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue  # the gate's tests step reports it
        module = _marks_of(tree.body)
        groups: list[tuple[list[ast.expr], list[ast.stmt]]] = [(module, list(tree.body))]
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name.startswith("Test"):
                groups.append((module + cls.decorator_list + _marks_of(cls.body), cls.body))
        rel = path.relative_to(root).as_posix()
        for marks, body in groups:
            outer_key = next((k for k in map(_spec_mark, reversed(marks)) if k), None)
            outer_skip = any(_mark_name(m) in SKIP_MARKS for m in marks)
            for fn in body:
                if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                m = TEST_NAME.match(fn.name)
                if not m:
                    continue
                own = next((k for k in map(_spec_mark, fn.decorator_list) if k), None)
                skipped = (
                    outer_skip
                    or any(_mark_name(d) in SKIP_MARKS for d in fn.decorator_list)
                    or _skips_itself(fn)
                )
                found.append(
                    AcceptanceTest(
                        f"{rel}::{fn.name}",
                        int(m.group(1)),
                        own or outer_key,
                        skipped,
                        _asserts(fn),
                    )
                )
    return found


def last_built_version(runs_text: str, spec_path: str) -> str | None:
    """The version on the `- **Spec**:` line of the latest runs.md entry that builds the spec.

    None when no entry builds it, or when that line carries no version (an entry written
    before versions were recorded): only a recorded version can disagree."""
    for entry in reversed(RUN_HEADING.split(runs_text)[1:]):  # text before the first ## is not one
        for line in SPEC_LINE.findall(entry):
            if spec_path in line:
                m = re.search(rf"{re.escape(spec_path)}`?\s+(v\d+)\b", line)
                return m.group(1) if m else None
    return None


def check(root: Path | None = None) -> list[Finding]:
    root = root or ROOT
    specs = read_specs(root)
    tests = read_tests(root)
    runs = root / "docs" / "factory" / "runs.md"
    runs_text = runs.read_text(encoding="utf-8") if runs.is_file() else ""
    out: list[Finding] = []

    def add(kind: str, where: str, text: str) -> None:
        out.append(Finding(_key(kind, where), text))

    by_key: dict[str, list[Spec]] = {}
    for s in specs:
        by_key.setdefault(s.key, []).append(s)
    for key, same in by_key.items():
        if len(same) > 1:
            add("dup-key", key, f"spec key {key} is used by {', '.join(s.path for s in same)}")
        if not KEY_SHAPE.match(key):
            add("key-shape", same[0].path, f"{same[0].path} spec key {key!r} is not [a-z0-9-]+")
    proven = {(t.spec, t.number) for t in tests if t.spec}
    for s in specs:
        if not s.ids:
            add("no-acceptance", s.path, f"{s.path} has a Spec key but no **A<n>** lines")
        if not s.version:
            add("no-version", s.path, f"{s.path} has a Spec key but no 'Version: v<n>' line")
        for line in s.stray:
            add(
                "stray",
                f"{s.path}#{line}",
                f"{s.path} '{line}' under ## Acceptance is not an A-line",
            )
        if not s.has_out_of_scope:
            add("no-scope", s.path, f"{s.path} has no '## Out of scope' section")
        for n in s.malformed:
            add("gwt", f"{s.path}#A{n}", f"{s.path} A{n} is not *given* … *when* … *then* …")
        for n, count in sorted(s.ids.items()):
            if count > 1:
                add("dup-id", f"{s.path}#A{n}", f"{s.path} A{n} is declared {count} times")
            if (s.key, n) not in proven:
                add(
                    "no-test",
                    f"{s.path}#A{n}",
                    f"{s.path} A{n} has no test: name one test_A{n}_… and mark it "
                    f'@pytest.mark.spec("{s.key}")',
                )
        built = last_built_version(runs_text, s.path) if s.version else None
        if built is not None and built != s.version:
            add(
                "version",
                s.path,
                f"{s.path} is at {s.version}, the last run in runs.md built {built}: "
                "build it again, or record the run with its version",
            )
    keys = {s.key: s for s in specs}
    for t in tests:
        if t.skipped:
            add("skipped", t.where, f"{t.where} is skipped or xfail: an acceptance test must run")
        if not t.asserts:
            add("no-assert", t.where, f"{t.where} asserts nothing: assert, or use pytest.raises")
        if t.spec is None:
            add("unmarked", t.where, f'{t.where} has no @pytest.mark.spec("<key>") marker')
        elif t.spec not in keys:
            add(
                "unknown-key",
                t.where,
                f"{t.where} is marked for spec {t.spec!r}, which does not exist",
            )
        elif t.number not in keys[t.spec].ids:
            add(
                "unknown-id",
                t.where,
                f"{t.where} proves A{t.number}, which {keys[t.spec].path} does not declare",
            )
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    found = check()
    if "--json" in args:
        print(json.dumps([{"key": f.key, "text": f.text} for f in found]))
    else:
        for f in found:
            print(f.text)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
