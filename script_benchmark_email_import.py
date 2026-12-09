"""Compare chat deployments on the same email threads without touching the live KB.

Usage:
    python script_benchmark_email_import.py --runs 3
    python script_benchmark_email_import.py --export data/export_emails/example.json
"""

import argparse
import logging
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from statistics import median

from incident_analyzer.config import Settings
from incident_analyzer.index.sqlite_store import SqliteVecStore
from incident_analyzer.ingestion.email import ingest
from incident_analyzer.models import Message


@dataclass
class Result:
    model: str
    seconds: float
    episodes: int
    patterns: int
    fixes: int
    calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: float
    unpriced_calls: int


def select_threads(export: Path, count: int) -> list[Message]:
    seen: set[str] = set()
    selected: list[Message] = []
    for message in ingest(export):
        if message.content_hash in seen:
            continue
        seen.add(message.content_hash)
        selected.append(message)
        if len(selected) == count:
            break
    if len(selected) != count:
        raise ValueError(f"Expected {count} distinct threads in {export}; found {len(selected)}")
    return selected


def run_once(settings: Settings, messages: list[Message], model: str, work_dir: Path) -> Result:
    db_path = work_dir / "kb.sqlite3"
    usage_path = work_dir / "usage.sqlite3"
    run_settings = settings.model_copy(
        update={
            "azure_openai_chat_deployment": model,
            "kb_db_path": str(db_path),
            "usage_db": str(usage_path),
        }
    )
    store = SqliteVecStore(run_settings)
    try:
        start = time.perf_counter()
        episode_ids = store.add_messages(messages)
        elapsed = time.perf_counter() - start
    finally:
        store.close()

    with closing(sqlite3.connect(db_path)) as conn:
        patterns = conn.execute("SELECT COUNT(*) FROM pattern").fetchone()[0]
        fixes = conn.execute("SELECT COUNT(*) FROM fix").fetchone()[0]
    with closing(sqlite3.connect(usage_path)) as conn:
        calls, tokens_in, tokens_out, cost, unpriced = conn.execute(
            "SELECT COALESCE(SUM(calls), 0), COALESCE(SUM(tokens_in), 0), "
            "COALESCE(SUM(tokens_out), 0), COALESCE(SUM(cost_usd), 0), "
            "COALESCE(SUM(CASE WHEN cost_usd IS NULL THEN calls ELSE 0 END), 0) "
            "FROM usage_log"
        ).fetchone()
    return Result(
        model, elapsed, len(episode_ids), patterns, fixes, calls, tokens_in, tokens_out,
        cost, unpriced,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--export", type=Path, help="Email JSON export (default: newest in data_dir)"
    )
    parser.add_argument("--count", type=int, default=10, help="Distinct threads to import")
    parser.add_argument(
        "--runs", type=int, default=1, help="Runs per model, with alternating order"
    )
    parser.add_argument(
        "--models", nargs=2, default=["gpt-5.4-mini", "gpt-5.6-luna"],
        metavar=("FIRST", "SECOND"), help="Azure chat deployment names",
    )
    args = parser.parse_args()
    if args.count < 1 or args.runs < 1:
        parser.error("--count and --runs must be positive")
    if args.models[0] == args.models[1]:
        parser.error("--models must name two different deployments")

    settings = Settings()
    exports = sorted((Path(settings.data_dir) / "export_emails").glob("*.json"))
    export = args.export or (
        max(exports, key=lambda path: path.stat().st_mtime) if exports else None
    )
    if export is None or not export.is_file():
        parser.error("No email export found; provide --export PATH")
    messages = select_threads(export, args.count)
    print(f"Export: {export} | distinct threads: {len(messages)}", flush=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    results: list[Result] = []
    for round_number in range(args.runs):
        order = args.models if round_number % 2 == 0 else args.models[::-1]
        for model in order:
            print(f"\nRun {round_number + 1}/{args.runs}: {model}", flush=True)
            with tempfile.TemporaryDirectory(prefix="email-benchmark-") as directory:
                result = run_once(settings, messages, model, Path(directory))
            results.append(result)
            print(
                f"{model}: {result.seconds:.1f}s | episodes={result.episodes} "
                f"patterns={result.patterns} fixes={result.fixes} | calls={result.calls} "
                f"tokens={result.tokens_in}+{result.tokens_out} | "
                f"cost=${result.cost_usd:.4f}"
                + (f" ({result.unpriced_calls} unpriced calls)" if result.unpriced_calls else ""),
                flush=True,
            )

    print("\nMedian elapsed by deployment:")
    for model in args.models:
        times = [result.seconds for result in results if result.model == model]
        print(f"  {model}: {median(times):.1f}s ({len(times)} runs)")


if __name__ == "__main__":
    main()