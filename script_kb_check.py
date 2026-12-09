"""Knowledge-base integrity: the KB and the feedback store do not contradict themselves.

    python script_kb_check.py                       # the files the app uses (Settings)
    python script_kb_check.py --kb x.sqlite3 --feedback f.db --outbox <INC_Outbox> --json

Read only: every database is opened read-only, never created or migrated, and only ids are
printed, never row text. Each rule is what the code guarantees today, so a FAIL is a real
defect, never data written correctly (docs/kb-integrity-impl-spec.md). Exit 1 on a FAIL, 78
when something could not be checked, 0 when all passed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SHOWN = 5


@dataclass(frozen=True)
class Check:
    name: str
    verdict: str  # PASS | FAIL | UNMEASURED
    detail: str
    ids: list[str] = field(default_factory=list)

    def line(self) -> str:
        if self.verdict == "FAIL":
            return f"FAIL {self.name}: {len(self.ids)} rows: {', '.join(self.ids[:SHOWN])}"
        return f"{self.verdict} {self.name}: {self.detail}"


class _Missing(Exception):
    """A file or a table this check needs is not there."""


def _open(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise _Missing(f"{path} does not exist")
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _ids(conn: sqlite3.Connection, sql: str, path: Path) -> list[str]:
    try:
        return [str(r[0]) for r in conn.execute(sql).fetchall()]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise _Missing(f"no table {str(exc).split(':')[-1].strip()} in {path}") from exc
        raise


def _verdict(name: str, failing: list[str], counted: str) -> Check:
    return Check(name, "FAIL" if failing else "PASS", counted, failing)


def _fix_pattern(conn: sqlite3.Connection, kb: Path) -> Check:
    bad = _ids(conn, "SELECT f.fix_id FROM fix f LEFT JOIN pattern p USING (pattern_id) "
               "WHERE p.pattern_id IS NULL ORDER BY f.fix_id", kb)  # fmt: skip
    return _verdict("fix pattern", bad, f"{len(_ids(conn, 'SELECT fix_id FROM fix', kb))} fixes")


def _fix_message(conn: sqlite3.Connection, kb: Path) -> Check:
    bad = _ids(conn, "SELECT f.fix_id FROM fix f LEFT JOIN message m "
               "ON m.message_id = f.source_message_id WHERE m.message_id IS NULL "
               "ORDER BY f.fix_id", kb)  # fmt: skip
    return _verdict("fix message", bad, f"{len(_ids(conn, 'SELECT fix_id FROM fix', kb))} fixes")


def _pattern_episode(conn: sqlite3.Connection, kb: Path) -> Check:
    orphan = "NOT EXISTS (SELECT 1 FROM episode_pattern e WHERE e.pattern_id = p.pattern_id)"
    has_fix = "EXISTS (SELECT 1 FROM fix f WHERE f.pattern_id = p.pattern_id)"
    bad = _ids(conn, f"SELECT pattern_id FROM pattern p WHERE {orphan} AND {has_fix} "
               "ORDER BY pattern_id", kb)  # fmt: skip
    left = _ids(conn, f"SELECT pattern_id FROM pattern p WHERE {orphan} AND NOT {has_fix}", kb)
    total = len(_ids(conn, "SELECT pattern_id FROM pattern", kb))
    detail = f"{total} patterns, {len(left)} without episode and fix (left by re-extraction)"
    return _verdict("pattern episode", bad, detail)


def _statement_map(conn: sqlite3.Connection, kb: Path) -> Check:
    no_map = _ids(conn, "SELECT s.statement_id FROM statement s LEFT JOIN statement_vec_map m "
                  "USING (statement_id) WHERE m.statement_id IS NULL ORDER BY 1", kb)  # fmt: skip
    no_statement = _ids(conn, "SELECT m.statement_id FROM statement_vec_map m LEFT JOIN "
                        "statement s USING (statement_id) WHERE s.statement_id IS NULL "
                        "ORDER BY 1", kb)  # fmt: skip
    total = len(_ids(conn, "SELECT statement_id FROM statement", kb))
    return _verdict("statement map", no_map + no_statement, f"{total} statements")


def _statement_vector(conn: sqlite3.Connection, kb: Path) -> Check:
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
    except (ImportError, AttributeError, sqlite3.OperationalError) as exc:
        return Check(
            "statement vector", "UNMEASURED", f"sqlite_vec not available: {type(exc).__name__}"
        )
    mapped = set(_ids(conn, "SELECT statement_rowid FROM statement_vec_map", kb))
    vectors = set(_ids(conn, "SELECT statement_rowid FROM vec_statement", kb))
    bad = sorted(mapped ^ vectors, key=int)
    return _verdict("statement vector", bad, f"{len(mapped)} map rows, {len(vectors)} vectors")


def _fact_quote(conn: sqlite3.Connection, kb: Path) -> Check:
    """The import's own rule: the quote is in the fact's section, or in a section of the same
    document with the same breadcrumb (two sections can share one; the store keeps the last)."""
    sys.path.insert(0, str(ROOT / "src"))
    from incident_analyzer.index.documentation import quote_in_section

    try:
        rows = conn.execute(
            "SELECT f.fact_id, f.quote, s.text, f.document, f.section FROM doc_fact f "
            "LEFT JOIN doc_section s USING (section_id) WHERE f.origin = 'extracted' "
            "ORDER BY f.fact_id"
        ).fetchall()
        same: dict[tuple[str, str], list[str]] = {}
        for document, breadcrumb, text in conn.execute(
            "SELECT document, breadcrumb, text FROM doc_section"
        ):
            same.setdefault((document, breadcrumb), []).append(text)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            raise _Missing(f"no table {str(exc).split(':')[-1].strip()} in {kb}") from exc
        raise
    bad = []
    for fid, quote, text, document, breadcrumb in rows:
        texts = ([text] if text is not None else []) + same.get((document, breadcrumb), [])
        if not any(quote_in_section(quote, t) for t in texts):
            bad.append(fid)
    return _verdict("fact quote", bad, f"{len(rows)} extracted facts")


def _answer_outbox(conn: sqlite3.Connection, feedback: Path, outbox: Path) -> Check:
    answers = _ids(conn, "SELECT answer_id FROM answer ORDER BY answer_id", feedback)
    bad = [a for a in answers if not (outbox / f"{a}.html").is_file()]
    return _verdict("answer outbox", bad, f"{len(answers)} answers")


KB_CHECKS: list[tuple[str, Callable[[sqlite3.Connection, Path], Check]]] = [
    ("fix pattern", _fix_pattern),
    ("fix message", _fix_message),
    ("pattern episode", _pattern_episode),
    ("statement map", _statement_map),
    ("statement vector", _statement_vector),
    ("fact quote", _fact_quote),
]


def check(kb: Path, feedback: Path, outbox: Path | None) -> list[Check]:
    """Every check, in order; a missing file or table is UNMEASURED with its reason."""
    out: list[Check] = []
    for name, run in KB_CHECKS:
        try:
            with closing(_open(kb)) as conn:
                out.append(run(conn, kb))
        except _Missing as why:
            out.append(Check(name, "UNMEASURED", str(why)))
        except sqlite3.DatabaseError as exc:  # a locked or older file: the class, never its text
            out.append(Check(name, "UNMEASURED", f"database error: {type(exc).__name__}"))
    if outbox is None:
        reason = (
            "no --outbox given (pass it only if your Power Automate flow leaves the files "
            "in INC_Outbox)"
        )
        out.append(Check("answer outbox", "UNMEASURED", reason))
    else:
        try:
            with closing(_open(feedback)) as conn:
                out.append(_answer_outbox(conn, feedback, outbox))
        except _Missing as why:
            out.append(Check("answer outbox", "UNMEASURED", str(why)))
        except sqlite3.DatabaseError as exc:
            out.append(
                Check("answer outbox", "UNMEASURED", f"database error: {type(exc).__name__}")
            )
    return out


def exit_code(checks: list[Check]) -> int:
    verdicts = {c.verdict for c in checks}
    return 1 if "FAIL" in verdicts else 78 if "UNMEASURED" in verdicts else 0


def _defaults() -> tuple[Path, Path]:
    sys.path.insert(0, str(ROOT / "src"))
    from incident_analyzer.config import Settings

    s = Settings()
    return Path(s.kb_db_path), Path(s.feedback_db)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--kb", type=Path)
    ap.add_argument("--feedback", type=Path)
    ap.add_argument("--outbox", type=Path)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.kb is None or args.feedback is None:
        kb, feedback = _defaults()
        args.kb, args.feedback = args.kb or kb, args.feedback or feedback
    checks = check(args.kb, args.feedback, args.outbox)
    code = exit_code(checks)
    if args.json:
        print(json.dumps({"exit": code, "checks": [c.__dict__ for c in checks]}))
    else:
        print("\n".join(c.line() for c in checks))
    return code


if __name__ == "__main__":
    sys.exit(main())
