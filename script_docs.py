"""Living documents name only what exists (Q123).

The documents people and agents read to work here (README, CONTEXT, the Copilot instructions,
the agent files, the spec template, docs/factory/) must not send anyone to a file, function,
class, module or setting that is not in the code. Inline code spans are checked; fenced blocks,
decisions, ADRs, specs and runs.md are history or plans and are left alone.

    python script_docs.py           one finding per line; exit 1 when there is any
    python script_docs.py --json    [{"key", "text"}] for the gate step `docs`
"""

from __future__ import annotations

import ast
import hashlib
import html
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Names a living document may cite before they exist, each with why. An entry that exists
# now is a finding: take it out.
NOT_YET: dict[str, str] = {
    "evals/golden.yaml": "the team's real evaluation set, created in HANDOVER H3",
    "evals/baseline.txt": "written by script_eval.py --save-baseline on the real set",
    "gate-override.txt": "written by a person only when a stop must pass without the gate",
    "mutation-survivors.txt": "written by a person only, to declare an equivalent survivor",
    "docs/factory/cost-review-YYYY-MM.md": "one per month, from the template",
    "INC_Feedback": "the Power Automate folder on the VDI, not in the repository",
}

# Words the documents use as vocabulary, not as code names, each with why.
TERMS: dict[str, str] = {
    "NEEDS_DECISION": "the builder's status word for a run that needs a person",
    "archive/": "the Inbox folder files move to after processing (under INBOX_BASE_DIR)",
    "error/": "the Inbox folder for files that cannot be processed (under INBOX_BASE_DIR)",
}

EXTENSIONS = (
    ".py .md .yaml .yml .json .jsonl .txt .toml .cfg .ini .html .ps1 .cmd .sql .db .sqlite3"
).split()
RUNTIME = ("data/", ".gate/", ".venv/", "~", "C:\\", "/")
RUNTIME_EXT = (".db", ".sqlite3", ".jsonl")  # databases and journals are written at run time
SRC_PACKAGE = "src/incident_analyzer"
LINE_SUFFIX = re.compile(r":\d+$")
SPAN = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
FENCE = re.compile(r"^\s*```")
HTML_CODE = re.compile(r"<code>([^<]+)</code>")
CALL = re.compile(r"^(?:(?:[A-Za-z_]\w*\.)*?([A-Za-z_]\w*)\.)?([A-Za-z_]\w*)\(\)$")
MODULE = re.compile(r"^incident_analyzer(?:\.\w+)+$")
CAMEL = re.compile(r"^[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+$")
UPPER = re.compile(r"^[A-Z][A-Z0-9]*_[A-Z0-9_]+$")


@dataclass(frozen=True)
class Finding:
    key: str
    text: str


def living_docs(root: Path) -> list[Path]:
    docs = [root / "README.md", root / "CONTEXT.md", root / "AGENTS.md"]
    docs += [root / ".github" / "copilot-instructions.md"]
    docs += sorted((root / ".github" / "agents").glob("*.agent.md"))
    docs += sorted((root / ".github" / "instructions").glob("*.md"))
    docs += [root / "docs" / "spec-template.md"]
    factory = root / "docs" / "factory"
    docs += [p for p in sorted(factory.glob("*.md")) if p.name != "runs.md"]
    docs += sorted(factory.glob("*.html"))
    return [p for p in docs if p.is_file()]


@dataclass
class Known:
    names: set[str]  # functions, methods, classes, module-level names
    upper: set[str]  # module-level constants and Settings fields, upper-cased
    modules: set[str]
    basenames: set[str]  # file names of tracked files, for a bare `config.py`
    members: dict[str, set[str]]  # class -> names defined in its body (methods, attributes)


def known_names(root: Path) -> Known:
    names: set[str] = set()
    upper: set[str] = set()
    modules: set[str] = set()
    members: dict[str, set[str]] = {}
    files = sorted((root / "src").rglob("*.py")) + sorted(root.glob("*.py"))
    files += sorted((root / ".github" / "hooks").glob("*.py"))
    for path in files:
        if path.is_relative_to(root / "src"):
            parts = path.relative_to(root / "src").with_suffix("").parts
            parts = parts[:-1] if parts[-1] == "__init__" else parts
            modules.add(".".join(parts))
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                names.add(node.name)
            if isinstance(node, ast.ClassDef):
                own = members.setdefault(node.name, set())
                for item in node.body:
                    if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                        own.add(item.name)
                    elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        own.add(item.target.id)
                    elif isinstance(item, ast.Assign):
                        own |= {t.id for t in item.targets if isinstance(t, ast.Name)}
            if isinstance(node, ast.ClassDef) and node.name == "Settings":
                for item in node.body:
                    if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        upper.add(item.target.id.upper())
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else []
            if isinstance(node, ast.AnnAssign):
                targets = [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    names.add(t.id)
                    upper.add(t.id)
    return Known(names, upper, modules, _basenames(root), members)


def _basenames(root: Path) -> set[str]:
    """Names of tracked files; every file's name when git is missing or this is no checkout."""
    try:
        p = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True)
        tracked = [f for f in p.stdout.split("\0") if f] if p.returncode == 0 else None
    except OSError:
        tracked = None
    if tracked is None:
        tracked = [f.relative_to(root).as_posix() for f in root.rglob("*") if f.is_file()]
    return {f.rsplit("/", 1)[-1] for f in tracked}


def _is_path(span: str) -> bool:
    if " " in span or "://" in span:
        return False
    return "/" in span or span.endswith(tuple(EXTENSIONS))


def _placeholder(span: str) -> bool:
    return any(c in span for c in "<>{}*$") or "YYYY" in span or "..." in span or "…" in span


def clean(span: str) -> str:
    """The span as checked and keyed: HTML-unescaped, trailing `.,:;` stripped."""
    return html.unescape(span).strip().rstrip(".,:;")


def check_span(span: str, doc: Path, root: Path, known: Known) -> str | None:
    """What is missing for one code span, or None when it exists or is not checked."""
    span = clean(span)
    if not span or _placeholder(span) or span in NOT_YET or span in TERMS:
        return None
    if " " in span and "://" not in span:  # a command: check the files it names
        for token in span.split():
            if token.endswith(tuple(EXTENSIONS)) and not token.startswith("-"):
                missing = check_span(token, doc, root, known)
                if missing:
                    return f"names {token}, which {missing}"
        return None
    first = LINE_SUFFIX.sub("", span.split("::")[0].split("#")[0])  # cut before classifying
    if _is_path(first):
        if first.startswith(RUNTIME) or first.startswith("-"):
            return None
        if first.endswith(RUNTIME_EXT) and "/" not in first:
            return None  # a bare database or journal name: written at run time
        bases = (root, doc.parent, root / SRC_PACKAGE)
        if any((b / first).exists() for b in bases):
            return None
        if "/" not in first and first in known.basenames:
            return None
        return "does not exist"
    m = CALL.match(span)
    if m:
        owner, name = m.groups()
        if owner and owner[0].isupper() and owner in known.members:
            return None if name in known.members[owner] else f"is not defined in {owner}"
        if owner and owner[0].isupper():
            return f"{owner} is not defined in the code"
        return None if name in known.names else "is not defined in the code"
    if MODULE.match(span):
        return None if span in known.modules else "is not a module"
    if CAMEL.match(span):
        return None if span in known.names else "is not defined in the code"
    if UPPER.match(span):
        return None if span in known.upper else "is not a setting or a constant"
    return None


def spans(text: str, html: bool) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    fenced = False
    for n, line in enumerate(text.splitlines(), start=1):
        if FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            continue
        pattern = HTML_CODE if html else SPAN
        out.extend((n, s) for s in pattern.findall(line))
    return out


def check(root: Path | None = None) -> list[Finding]:
    root = root or ROOT
    known = known_names(root)
    out: list[Finding] = []
    for name, why in TERMS.items():
        if name in known.names or name in known.upper:
            out.append(
                Finding(
                    hashlib.sha1(f"term|{name}".encode()).hexdigest()[:12],
                    f"script_docs.py TERMS lists {name} ({why}), which is a code name now: "
                    "take it out",
                )
            )
    for name, why in NOT_YET.items():
        if (root / name).exists() or name in known.names or name in known.basenames:
            out.append(
                Finding(
                    hashlib.sha1(f"not-yet|{name}".encode()).hexdigest()[:12],
                    f"script_docs.py NOT_YET lists {name} ({why}), which exists now: take it out",
                )
            )
    for doc in living_docs(root):
        rel = doc.relative_to(root).as_posix()
        seen: set[str] = set()
        for line, raw in spans(doc.read_text(encoding="utf-8"), doc.suffix == ".html"):
            span = clean(raw)
            missing = check_span(span, doc, root, known)
            if missing and span not in seen:
                seen.add(span)
                key = hashlib.sha1(f"{rel}|{span}".encode()).hexdigest()[:12]
                out.append(Finding(key, f"{rel}:{line} `{span}` {missing}"))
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
