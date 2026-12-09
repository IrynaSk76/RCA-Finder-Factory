"""This project's AI Maturity evidence, computed from what the repository already keeps.

    python script_evidence.py                          # writes docs/factory/EVIDENCE.md
    python script_evidence.py --otel a.jsonl b.jsonl   # + Copilot development tokens
    python script_evidence.py --stdout

Nothing is estimated by hand. Sources: git (who changed the factory, how many commits came
through @builder), data/traces.jsonl (cost and guard per answered incident), evals/runs.jsonl
(evaluation runs), .gate/hooks.jsonl (what the hooks stopped), gate-debt.txt history, and
docs/factory/maturity.yaml for what code cannot measure, shown as declared. What cannot be
measured says so. Read docs/factory/PIPELINE.md for what the pipeline is.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "docs" / "factory" / "EVIDENCE.md"
ASSETS = {  # the factory as code: what "codified and continuously improved" points at
    "agents": ".github/agents",
    "hooks": ".github/hooks",
    "gate": "script_gate.py",
    "evaluation": "evals",
    "factory docs": "docs/factory",
    "decisions": "docs/decisions.md",
}
TRAILER = "Built-by: builder"


@dataclass(frozen=True)
class Commit:
    sha: str
    day: str
    author: str
    built_by_pipeline: bool


# --- sources (each a pure parser over text, tested in tests/factory/test_evidence.py) --------


def parse_git_log(text: str) -> list[Commit]:
    """`git log --format=%H%x1f%as%x1f%an%x1f%B%x1e` output."""
    out = []
    for rec in text.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 4:
            continue
        sha, day, author, body = parts[0].strip(), parts[1], parts[2], parts[3]
        built = any(line.startswith(TRAILER) for line in body.splitlines())
        out.append(Commit(sha, day, author, built))
    return out


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def incident_stats(traces: list[dict]) -> dict:
    if not traces:
        return {}
    costs = [t.get("cost_usd", 0.0) for t in traces]
    tokens_in = sum(t.get("tokens_in", 0) for t in traces)
    actions = Counter(t.get("guard_action") or "ok" for t in traces)
    return {
        "answered": len(traces),
        "llm": sum(t.get("kind") == "llm" for t in traces),
        "median_cost": statistics.median(costs),
        "mean_cost": statistics.fmean(costs),
        "total_cost": sum(costs),
        "median_seconds": statistics.median(t.get("seconds", 0.0) for t in traces),
        "cached_share": sum(t.get("tokens_cached", 0) for t in traces) / tokens_in
        if tokens_in
        else None,
        "guard": dict(actions),
        "unpriced": sum(1 for t in traces if t.get("unpriced_calls")),
    }


def hook_stats(rows: list[dict]) -> dict:
    stops = [r for r in rows if r.get("event") == "stop"]
    return {
        "denied_tool_calls": sum(r.get("decision") == "deny" for r in rows),
        "stop_gate_runs": len(stops),
        "stop_blocked": sum(r.get("verdict") == "BLOCK" for r in stops),
        "overrides": sum(r.get("decision") == "override" for r in stops),
        "hook_errors": sum(r.get("decision") == "hook-error" for r in rows),
    }


def criteria(
    commits: list[Commit], assets: dict[str, dict], declared: dict, incidents: dict, evals: list
) -> list[tuple[str, str, str]]:
    """Level-3 criteria (AI Maturity, q17/q21/q12/q15/q5): (criterion, status, why)."""
    rows = []
    built = sum(c.built_by_pipeline for c in commits)
    share = built / len(commits) if commits else 0.0
    analyzer = declared.get("analyzer_users")
    rows.append(
        (
            "novel (+0.6): >50% of deliverables through a 3+ step agent pipeline",
            "met" if share > 0.5 else "partial" if built else "missing",
            f"{built} of {len(commits)} commits in the period carry `{TRAILER}` ({share:.0%});"
            f" analyzer used by {analyzer if analyzer is not None else '?'} of"
            f" {declared.get('team_size', '?')} people (declared)",
        )
    )
    cp = declared.get("copilot") or {}
    has_money = bool(cp.get("seats") and cp.get("price_per_seat_month_usd"))
    reviews = sorted((ROOT / "docs" / "factory").glob("cost-review-*.md"))
    rows.append(
        (
            "cost (+0.1): AI spend in money per tool, reviewed with a decision",
            "met" if has_money and incidents and reviews else "partial" if incidents else "missing",
            f"analyzer: {'cost per incident measured' if incidents else 'no traces yet'};"
            f" Copilot: {'seats x price declared' if has_money else 'seat price not given'};"
            f" reviews: {', '.join(p.name for p in reviews) or 'none yet'}",
        )
    )
    champs = declared.get("champions") or {}
    roles = declared.get("core_roles") or []
    missing = [r for r in roles if not champs.get(r)]
    rows.append(
        (
            "champions-all (+0.1): one champion per core role",
            "met"
            if roles and not missing
            else "partial"
            if len(missing) < len(roles)
            else "missing",
            f"declared for {len(roles) - len(missing)} of {len(roles)} roles"
            + (f"; missing: {', '.join(missing)}" if missing else ""),
        )
    )
    multi = [n for n, a in assets.items() if len(a["authors"]) > 1]
    rows.append(
        (
            "reuse-codified (+0.1): factory as code, >1 author, eval runs",
            "met" if len(multi) >= len(assets) // 2 and evals else "partial",
            f"assets with more than one author: {len(multi)} of {len(assets)}"
            f" (one author is 'Siloed'); evaluation runs recorded: {len(evals)}",
        )
    )
    du = declared.get("daily_use") or {}
    share_du = du.get("share")
    rows.append(
        (
            "dau80 (+0.1): >80% of core-role people use AI daily",
            "met" if share_du and share_du > 0.8 and du.get("source") else "missing",
            f"{share_du:.0%} for {du.get('period')} from {du.get('source')} (declared)"
            if share_du is not None
            else "no period, share or source declared",
        )
    )
    return rows


# --- collecting from the repository ----------------------------------------------------------


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8"
    ).stdout


def collect(days: int, otel: list[Path]) -> dict:
    since = (datetime.now(UTC) - timedelta(days=days)).date().isoformat()
    fmt = "--format=%H%x1f%as%x1f%an%x1f%B%x1e"
    commits = parse_git_log(_git("log", f"--since={since}", fmt))
    assets = {}
    for name, path in ASSETS.items():
        cs = parse_git_log(_git("log", fmt, "--", path))
        assets[name] = {
            "path": path,
            "commits": len(cs),
            "authors": sorted({c.author for c in cs}),
            "last": cs[0].day if cs else "",
        }
    debt = []
    for sha in _git("log", "--format=%H", "--reverse", "--", "gate-debt.txt").split():
        text = _git("show", f"{sha}:gate-debt.txt")
        n = sum(1 for ln in text.splitlines() if ln.strip() and not ln.startswith("#"))
        debt.append((_git("show", "-s", "--format=%as", sha).strip(), n))
    declared_path = ROOT / "docs" / "factory" / "maturity.yaml"
    declared = (
        yaml.safe_load(declared_path.read_text(encoding="utf-8")) if declared_path.exists() else {}
    )
    traces = [t for t in read_jsonl(ROOT / "data" / "traces.jsonl") if t.get("at", "") >= since]
    evals = read_jsonl(ROOT / "evals" / "runs.jsonl")
    dev = None
    if otel:
        import script_dev_usage as du

        calls = [c for f in otel for c in du.read_calls(f.read_text(encoding="utf-8").splitlines())]
        dev = du.summarize([c for c in calls if c.day >= since])
    return {
        "since": since,
        "days": days,
        "commits": commits,
        "assets": assets,
        "debt": debt,
        "declared": declared or {},
        "incidents": incident_stats(traces),
        "evals": evals,
        "hooks": hook_stats(read_jsonl(ROOT / ".gate" / "hooks.jsonl")),
        "dev": dev,
    }


def render(d: dict) -> str:
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    inc, hooks, ev = d["incidents"], d["hooks"], d["evals"]
    lines = [
        "# AI Maturity evidence: the incident analyzer project",
        "",
        f"*Generated {now} by `python script_evidence.py`. Do not edit by hand. Period: the"
        f" last {d['days']} days, since {d['since']}. Measured unless marked declared.*",
        "",
        "## Level-3 criteria",
        "",
        "| criterion | status | evidence |",
        "|---|---|---|",
    ]
    for crit, status, why in criteria(d["commits"], d["assets"], d["declared"], inc, ev):
        lines.append(f"| {crit} | **{status}** | {why} |")
    lines += [
        "",
        "## How changes are made",
        "",
        f"- Commits in the period: {len(d['commits'])}; through the agent pipeline"
        f" (`{TRAILER}`): {sum(c.built_by_pipeline for c in d['commits'])}."
        " The pipeline, step by step: [PIPELINE.md](PIPELINE.md).",
        f"- Hooks (this machine, .gate/hooks.jsonl): {hooks['stop_gate_runs']} stop-gate runs,"
        f" {hooks['stop_blocked']} blocked and sent back, {hooks['denied_tool_calls']} tool"
        f" calls refused, {hooks['overrides']} owner overrides,"
        f" {hooks['hook_errors']} hook errors.",
        "- Gate debt over time (findings accepted at adoption; only goes down): "
        + (", ".join(f"{day} {n}" for day, n in d["debt"]) or "no history"),
        "",
        "## The factory as code",
        "",
        "| asset | where | commits | authors | last change |",
        "|---|---|---|---|---|",
    ]
    for name, a in d["assets"].items():
        authors = ", ".join(a["authors"]) or "-"
        lines.append(f"| {name} | `{a['path']}` | {a['commits']} | {authors} | {a['last']} |")
    lines += ["", "## The analyzer in daily work", ""]
    if inc:
        cache = f"{inc['cached_share']:.0%}" if inc["cached_share"] is not None else "n/a"
        guard = ", ".join(f"{k} {v}" for k, v in sorted(inc["guard"].items()))
        lines += [
            f"- Incidents answered: {inc['answered']} ({inc['llm']} with an LLM answer).",
            f"- Cost per incident: median ${inc['median_cost']:.4f}, mean ${inc['mean_cost']:.4f},"
            f" total ${inc['total_cost']:.2f}; median time {inc['median_seconds']:.1f} s;"
            f" input tokens from cache {cache}.",
            f"- Answer guard (Q116): {guard}.",
        ]
        if inc["unpriced"]:
            lines.append(f"- {inc['unpriced']} incident(s) include calls on an unpriced model.")
    else:
        lines.append("- No answered incidents in data/traces.jsonl for the period yet.")
    lines += ["", "## Answer quality", ""]
    if ev:
        last = ev[-1]
        s = last["summary"]
        lines.append(
            f"- Evaluation runs recorded: {len(ev)}. Last: {last['at']} on `{last['set']}`:"
            f" {s['abstain_ok']}/{s['cases']} abstain right,"
            f" {s['found_all_expected']}/{s['cases_with_expected']} found the expected incidents,"
            f" {s['cause_terms_ok']}/{s['cases_with_terms']} name the cause"
            + (
                f", judge: {s['correct']} correct / {s['partial']} partial / {s['wrong']} wrong"
                if last.get("judged")
                else ""
            )
            + (f"; regressions: {'; '.join(last['regressions'])}" if last["regressions"] else "")
            + "."
        )
        if all(r["set"] == "sample" for r in ev):
            lines.append(
                "- Only the synthetic sample has been run: no measure of real quality yet."
            )
    else:
        lines.append("- No evaluation run recorded yet (`python script_eval.py`).")
    lines += ["", "## Development with Copilot", ""]
    dev = d["dev"]
    total = dev["all"].get("all") if dev else None
    if total:
        lines.append(
            f"- {total.calls} LLM calls in {len(total.conversations)} conversations,"
            f" {total.tokens_in + total.tokens_out:,} tokens; by branch: "
            + ", ".join(
                f"{b} {t.tokens_in + t.tokens_out:,}"
                for b, t in sorted(dev["branch"].items(), key=lambda kv: -kv[1].tokens_in)[:5]
            )
            + ". Money is seats x price (declared), tokens show where to optimise."
        )
    else:
        lines.append("- No Copilot telemetry given (`--otel <file>`; docs/factory/DEV-USAGE.md).")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--otel", nargs="*", type=Path, default=[])
    ap.add_argument("--stdout", action="store_true")
    args = ap.parse_args(argv)
    text = render(collect(args.days, args.otel))
    if args.stdout:
        print(text)
    else:
        OUT.write_text(text, encoding="utf-8")
        print(f"Written {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
