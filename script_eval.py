"""Re-answer closed incidents with the knowledge base as it was before each one, and score.

    python script_eval.py evals/golden.yaml                    # deterministic scores, no judge
    python script_eval.py evals/golden.yaml --judge            # + correct/partial/wrong vs L3
    python script_eval.py evals/golden.yaml --save-baseline    # after an intended change
    python script_eval.py --sample                             # synthetic, offline, no Azure

Compares with evals/baseline.txt when it exists and exits 1 if a metric lost a case, so a
prompt, threshold or model change shows what it did before it reaches Teams. Calls are
recorded as purposes `eval_answer` and `eval_judge`, never as incident cost.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import yaml

from incident_analyzer.config import Settings
from incident_analyzer.eval.harness import (
    load_cases,
    read_baseline,
    regressions,
    run_case,
    summarize,
    write_baseline,
)
from incident_analyzer.index.llm import ChatClient
from incident_analyzer.models import (
    Citation,
    Fix,
    Message,
    Pattern,
    PatternMatch,
    PatternStatus,
    RankedFix,
)
from incident_analyzer.usage.tracker import UsageTracker

ROOT = Path(__file__).resolve().parent
BASELINE = ROOT / "evals" / "baseline.txt"


class SampleStore:
    """evals/sample_kb.yaml as a store; similarity = share of a pattern's words in the query."""

    def __init__(self, path: Path) -> None:
        self._rows = yaml.safe_load(path.read_text(encoding="utf-8"))

    def add_messages(self, messages: list[Message]) -> list[str]:
        return []

    def search(self, query: str, top_k: int = 5) -> list[PatternMatch]:
        words = set(re.findall(r"[a-z]{4,}", query.lower()))
        out = []
        for i, r in enumerate(self._rows):
            own = set(re.findall(r"[a-z]{4,}", r["pattern"].lower()))
            sim = len(own & words) / len(own) if own else 0.0
            pid = f"p{i}"
            fix = Fix(f"f{i}", pid, r["steps"], r["quote"], f"m{i}", "")
            cite = Citation(pid, f"f{i}", f"e{i}", r["inc"], r["quote"], r["source_date"])
            out.append(
                PatternMatch(
                    Pattern(pid, "DSP", "sample", r["pattern"], PatternStatus.DRAFT),
                    [RankedFix(fix, sim, cite)],
                    sim,
                )
            )
        return sorted(out, key=lambda m: -m.top_statement_similarity)[:top_k]


class ExtractiveChat:
    """Offline stand-in for the model in --sample: repeats the first fix it is given (Q122 JSON)."""

    def complete_json(self, system: str, user: str) -> dict:
        fix = re.search(r"- \[(F\d+)\] Fix \((INC\d+)", user)
        steps = re.search(r"Resolution steps: (.+)", user)
        if not (fix and steps):
            return {"summary": "No similar past incidents were found."}
        label, inc = fix.groups()
        return {
            "summary": f"Likely cause per {inc}: {steps.group(1)}.",
            "root_causes": [{"text": steps.group(1), "cites": [label]}],
        }


def _client(settings: Settings, purpose: str) -> ChatClient:
    return ChatClient(
        endpoint=settings.azure_openai_endpoint,
        api_key=settings.azure_openai_api_key,
        deployment=settings.azure_openai_chat_deployment,
        api_version=settings.azure_openai_api_version,
        tracker=UsageTracker(Path(settings.usage_db)),
        purpose=purpose,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cases", nargs="?", type=Path)
    ap.add_argument("--sample", action="store_true", help="synthetic cases and KB, no Azure")
    ap.add_argument("--judge", action="store_true", help="one LLM call per case vs L3's reply")
    ap.add_argument("--save-baseline", action="store_true")
    ap.add_argument("--tolerance", type=int, default=0, help="cases a metric may lose")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-record", action="store_true", help="do not append to evals/runs.jsonl")
    args = ap.parse_args(argv)

    settings = Settings()
    if args.sample:
        cases = load_cases(ROOT / "evals" / "sample.yaml")
        store, chat, judge_chat = (
            SampleStore(ROOT / "evals" / "sample_kb.yaml"),
            ExtractiveChat(),
            None,
        )
        baseline_path = ROOT / "evals" / "sample-baseline.txt"
    elif args.cases:
        from incident_analyzer.index.sqlite_store import SqliteVecStore

        cases = load_cases(args.cases)
        store = SqliteVecStore(settings)
        chat = _client(settings, "eval_answer")
        judge_chat = _client(settings, "eval_judge") if args.judge else None
        baseline_path = BASELINE
    else:
        ap.error("give a cases file, or --sample")

    results = [run_case(c, store, settings, chat, judge_chat) for c in cases]
    summary = summarize(results)
    baseline = read_baseline(baseline_path)
    lost = regressions(summary, baseline, args.tolerance) if baseline else []
    if not args.no_record:  # one line per run, counts only: the evidence of evaluation
        record = {
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "set": "sample" if args.sample else str(args.cases),
            "judged": bool(judge_chat),
            "summary": summary,
            "regressions": lost,
        }
        with (ROOT / "evals" / "runs.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    if args.json:
        print(json.dumps({"summary": summary, "regressions": lost}))
    else:
        for r in results:
            marks = [
                "abstain ok" if r.abstain_ok else f"abstain WRONG (abstained={r.abstained})",
                f"missed {', '.join(r.missed)}" if r.missed else "",
                {True: "terms ok", False: "terms MISSING", None: ""}[r.terms_ok],
                "" if r.guard_ok else "guard FAILED",
                r.verdict,
            ]
            print(f"{r.case:<24} " + " · ".join(m for m in marks if m))
        print(
            f"\n{summary['abstain_ok']}/{summary['cases']} abstain right · "
            f"{summary['found_all_expected']}/{summary['cases_with_expected']} found the expected "
            f"incidents · {summary['cause_terms_ok']}/{summary['cases_with_terms']} name the cause"
            f" · guard ok {summary['guard_ok']}/{summary['cases']}"
        )
        if summary["undated_evidence_kept"]:
            print(
                f"{summary['undated_evidence_kept']} evidence item(s) had no readable date and "
                "were kept: leakage possible until source dates are filled (Q96)."
            )
        if lost:
            print("REGRESSION against " + baseline_path.name + ": " + "; ".join(lost))
        elif baseline:
            print(f"No regression against {baseline_path.name}.")
    if args.save_baseline:
        write_baseline(baseline_path, summary)
        print(f"Baseline saved: {baseline_path.relative_to(ROOT)}")
    return 1 if lost else 0


if __name__ == "__main__":
    sys.exit(main())
