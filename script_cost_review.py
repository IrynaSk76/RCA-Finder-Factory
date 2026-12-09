"""The month's AI cost review with every number filled in; only the decision is left to a person.

    python script_cost_review.py --month 2026-10 --otel yurii.jsonl iryna.jsonl
    python script_cost_review.py --month 2026-10 --write    # docs/factory/cost-review-2026-10.md

Numbers come from data/usage.db (cost per incident, evaluation), Copilot's telemetry files
(development tokens), docs/factory/maturity.yaml (seats x price) and git (the share of commits
made through @builder). What is missing is named, never guessed (docs/cost-report-impl-spec.md).
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import statistics
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import script_dev_usage as dev
import script_evidence as evidence

ROOT = Path(__file__).resolve().parent
FACTORY = ROOT / "docs" / "factory"
TEMPLATE = FACTORY / "template-cost-review.md"
USAGE_DB = ROOT / "data" / "usage.db"
NO_OTEL = "no Copilot telemetry given: --otel"
SAY_WHY = "(from the numbers; say why)"
MONTH = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def month_window(month: str) -> tuple[datetime, datetime]:
    """[first day 00:00 UTC, first day of the next month); ValueError when not YYYY-MM."""
    m = MONTH.match(month)
    if not m:
        raise ValueError(month)
    year, mon = int(m.group(1)), int(m.group(2))
    start = datetime(year, mon, 1, tzinfo=UTC)
    end = datetime(year + mon // 12, mon % 12 + 1, 1, tzinfo=UTC)
    return start, end


def previous_month(month: str) -> str:
    start, _ = month_window(month)
    return f"{start.year - 1}-12" if start.month == 1 else f"{start.year}-{start.month - 1:02d}"


def _section(text: str, heading: str) -> str:
    """The body under `## <heading>` up to the next `## `, stripped."""
    m = re.search(rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def template_parts(text: str) -> dict[str, str]:
    intro = next((ln for ln in text.splitlines() if ln.startswith("*")), "")
    # the intro may wrap over two lines, both in one italic span
    lines = text.splitlines()
    if intro and not intro.rstrip().endswith("*"):
        i = lines.index(intro)
        intro = intro + "\n" + lines[i + 1]
    return {
        "intro": intro,
        "decision": _section(text, "Decision"),
        "last": _section(text, "Last month's decision: did it work?"),
    }


# --- the four numbers ---------------------------------------------------------------------


UNREADABLE = "usage database unreadable or older than Q117: open it once with the app"


def _read_only(db: Path) -> sqlite3.Connection:
    """The usage database, never created and never migrated (UsageTracker() would do both)."""
    return sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)


def _share(part: int, whole: int) -> str:
    return f"{part / whole:.0%}" if whole else "n/a"


def analyzer_line(db: Path, start: datetime, end: datetime) -> str:
    if not db.is_file():
        return "no analyzer usage recorded"
    sys.path.insert(0, str(ROOT / "src"))
    from incident_analyzer.usage.tracker import read_tasks

    try:
        with closing(_read_only(db)) as conn:
            tasks = read_tasks(conn, start, end)
    except sqlite3.DatabaseError:
        return UNREADABLE
    if not tasks:
        return "no analyzer usage recorded"
    costs = [t.cost_usd for t in tasks]
    share = _share(sum(t.tokens_cached for t in tasks), sum(t.tokens_in for t in tasks))
    return (
        f"{len(tasks)} answered incidents, cost per incident median "
        f"${statistics.median(costs):.4f}, mean ${statistics.mean(costs):.4f}, max "
        f"${max(costs):.4f}, total ${sum(costs):.4f}, {share} of input from cache"
    )


def evaluation_line(db: Path, start: datetime, end: datetime) -> str:
    if not db.is_file():
        return "no analyzer usage recorded"
    try:
        with closing(_read_only(db)) as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0), COUNT(*) FROM usage_log "
                "WHERE purpose IN ('eval_answer', 'eval_judge') AND at >= ? AND at < ?",
                (start.isoformat(), end.isoformat()),
            ).fetchone()
    except sqlite3.DatabaseError:
        return UNREADABLE
    return f"evaluation runs cost ${row[0]:.2f}" if row[1] else "no evaluation runs this month"


def development_line(
    calls: list[dev.Call] | None, start: datetime, end: datetime, maturity: Path
) -> str:
    money = dev.money_line(maturity)
    if calls is None:
        return f"{money}; {NO_OTEL}"
    month = [c for c in calls if c.at is not None and start <= c.at < end]
    timeless = sum(1 for c in calls if c.at is None)
    t = dev.summarize(month)["all"].get("all", dev.Totals())
    share = _share(t.tokens_cached, t.tokens_in)
    left_out = f" ({timeless} calls without a time left out)" if timeless else ""
    if not month:
        return f"{money}; 0 LLM calls in the month{left_out}"
    return (
        f"{money}; {t.calls} LLM calls, {t.tokens_in:,} in / {t.tokens_out:,} out tokens, "
        f"{share} of input from cache, API equivalent ${t.api_equivalent_usd:.2f} "
        f"(comparison only){left_out}"
    )


def pipeline_line(root: Path, start: datetime, end: datetime) -> str:
    """Commits of the first-parent history whose committer time is in the UTC month, counted
    the way script_evidence counts the trailer. No date options: git reads those as local."""
    fmt = "%ct%x1f%H%x1f%cs%x1f%an%x1f%B%x1e"
    try:
        p = subprocess.run(
            ["git", "log", "--first-parent", f"--format={fmt}"],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except OSError:
        return "no commits this month"
    kept = []
    for rec in (p.stdout if p.returncode == 0 else "").split("\x1e"):
        ct, _, rest = rec.strip("\n").partition("\x1f")
        if ct.isdigit() and start <= datetime.fromtimestamp(int(ct), UTC) < end:
            kept.append(rest)
    commits = evidence.parse_git_log("\x1e".join(kept))
    if not commits:
        return "no commits this month"
    built = sum(1 for c in commits if c.built_by_pipeline)
    return f"{built} of {len(commits)} commits through @builder ({built / len(commits):.0%})"


def drove_lines(
    calls: list[dev.Call] | None, commits: list[dev.Commit], start: datetime, end: datetime
) -> list[str]:
    """Top spec, model and branch by tokens among the month's calls (telemetry only)."""
    if calls is None:
        return [NO_OTEL] * 3
    month = [c for c in calls if c.at is not None and start <= c.at < end]
    if not month:
        return ["no Copilot calls this month"] * 3
    totals = dev.summarize(month, specs=dev.by_spec(month, commits))

    def top(dim: str) -> str | None:
        rows = [(k, t) for k, t in totals[dim].items() if k != dev.OUTSIDE and t.calls]
        if not rows:
            return None
        key, t = min(rows, key=lambda kv: (-(kv[1].tokens_in + kv[1].tokens_out), kv[0]))
        return f"{key} ({t.tokens_in + t.tokens_out:,} tokens)"

    spec = top("spec")
    return [
        f"Top spec: {spec} {SAY_WHY}" if spec else f"no pipeline run this month {SAY_WHY}",
        f"Top model: {top('model')} {SAY_WHY}",
        f"Top branch: {top('branch')} {SAY_WHY}",
    ]


def last_month(month: str, placeholder: str, factory: Path) -> str:
    prev = factory / f"cost-review-{previous_month(month)}.md"
    if not prev.is_file():
        return "no review last month"
    decision = _section(prev.read_text(encoding="utf-8"), "Decision")
    if not decision or decision == placeholder:
        return "no decision written last month"
    return "\n".join(f"> {line}" if line else ">" for line in decision.splitlines())


def review(
    month: str,
    calls: list[dev.Call] | None,
    db: Path = USAGE_DB,
    maturity: Path = dev.MATURITY,
    root: Path = ROOT,
) -> str:
    start, end = month_window(month)
    parts = template_parts(TEMPLATE.read_text(encoding="utf-8"))
    commits = dev.git_commits(root, start, None)  # a call on the 31st may be built on the 1st
    lines = [
        f"# AI cost review, {start.strftime('%B %Y')}",
        "",
        parts["intro"],
        "",
        "## The numbers",
        "",
        f"- **Analyzer**: {analyzer_line(db, start, end)}.",
        f"- **Development**: {development_line(calls, start, end, maturity)}.",
        f"- **Evaluation**: {evaluation_line(db, start, end)}.",
        f"- **Pipeline**: {pipeline_line(root, start, end)}.",
        "",
        "## What drove it",
        "",
        *(f"- {line}" for line in drove_lines(calls, commits, start, end)),
        "",
        "## Decision",
        "",
        parts["decision"],
        "",
        "## Last month's decision: did it work?",
        "",
        last_month(month, parts["decision"], root / "docs" / "factory"),
    ]
    if lines[-1].startswith(">"):
        lines += ["", parts["last"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--otel", nargs="*", type=Path, default=None, help="Copilot telemetry files")
    ap.add_argument("--usage-db", type=Path, default=USAGE_DB)
    ap.add_argument("--maturity", type=Path, default=dev.MATURITY)
    ap.add_argument(
        "--write", action="store_true", help="write docs/factory/cost-review-<month>.md"
    )
    args = ap.parse_args(argv)
    try:
        month_window(args.month)
    except ValueError:
        print("expected --month YYYY-MM, e.g. 2026-10", file=sys.stderr)
        return 2
    calls = None
    if args.otel:
        calls = []
        for f in args.otel:
            if not f.is_file():
                print(f"{f}: not found. See docs/factory/DEV-USAGE.md.", file=sys.stderr)
                return 1
            calls += dev.read_calls(f.read_text(encoding="utf-8", errors="replace").splitlines())
    text = review(args.month, calls, args.usage_db, args.maturity)
    if not args.write:
        print(text, end="")
        return 0
    out = FACTORY / f"cost-review-{args.month}.md"
    if out.exists():
        print(f"{out} exists: it may hold a person's decision; nothing written.", file=sys.stderr)
        return 1
    out.write_text(text, encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
