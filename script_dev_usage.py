"""Tokens spent on DEVELOPMENT with GitHub Copilot, from Copilot Chat's OpenTelemetry file.

Copilot Chat can write its telemetry as JSON lines (docs/factory/DEV-USAGE.md says how).
Prompts and answers are NOT in it by default, only counts. This script sums the LLM calls
(`chat` spans) by conversation, git branch (one branch = one feature), model and day:

    python script_dev_usage.py                         # .gate/copilot-otel.jsonl
    python script_dev_usage.py path/to/otel.jsonl --days 30
    python script_dev_usage.py a.jsonl b.jsonl --json  # several people's files, one report
    python script_dev_usage.py a.jsonl --by-spec       # + tokens per spec built by @builder

Copilot is paid per seat, not per token, so the money for development is seats x price
(docs/factory/QUESTIONS.md). Tokens show where effort goes and what to optimise; the "API
equivalent" column prices them with usage/pricing.py for comparison only, never as a bill.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_FILE = ROOT / ".gate" / "copilot-otel.jsonl"
MATURITY = ROOT / "docs" / "factory" / "maturity.yaml"
OUTSIDE = "outside the pipeline"
TRAILER = "Built-by: builder"
SEAT_NOT_GIVEN = "seat price not given: fill copilot in docs/factory/maturity.yaml"

IN, OUT = "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"
CACHED = "gen_ai.usage.cache_read.input_tokens"
CONVERSATION, MODEL = "gen_ai.conversation.id", ("gen_ai.response.model", "gen_ai.request.model")
BRANCH = ("github.copilot.git.branch", "copilot_chat.repo.head_branch_name")


@dataclass(frozen=True)
class Call:
    """One LLM call made by Copilot (a `chat` span)."""

    day: str
    conversation: str
    branch: str
    model: str
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    at: datetime | None = None  # UTC start of the span; None when the span has no time


@dataclass(frozen=True)
class Commit:
    """A commit made through @builder: its spec, and the window its tokens fall in."""

    previous: datetime | None  # committer time of its first parent; None for a root commit
    at: datetime  # committer time
    spec: str
    steps: str


@dataclass
class Totals:
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cached: int = 0
    api_equivalent_usd: float = 0.0
    unpriced_calls: int = 0
    conversations: set[str] = field(default_factory=set)

    def add(self, c: Call, usd: float | None) -> None:
        self.calls += 1
        self.tokens_in += c.tokens_in
        self.tokens_out += c.tokens_out
        self.tokens_cached += c.tokens_cached
        self.conversations.add(c.conversation)
        if usd is None:
            self.unpriced_calls += 1
        else:
            self.api_equivalent_usd += usd


# --- reading the file (pure, tested in tests/factory/test_dev_usage.py) ----------------------


def _value(v: object) -> object:
    """An OTLP attribute value ({"intValue": "12"}, {"stringValue": "x"}) or a plain one."""
    if isinstance(v, dict):
        for k in ("stringValue", "intValue", "doubleValue", "boolValue"):
            if k in v:
                return int(v[k]) if k == "intValue" else v[k]
    return v


def _attrs(raw: object) -> dict[str, object]:
    if isinstance(raw, dict):
        return {k: _value(v) for k, v in raw.items()}
    if isinstance(raw, list):  # OTLP: [{"key": "...", "value": {...}}]
        return {a["key"]: _value(a.get("value")) for a in raw if isinstance(a, dict) and "key" in a}
    return {}


def _spans(o: object, inherited: dict[str, object]) -> Iterator[tuple[dict, dict[str, object]]]:
    """Every span-like object at any depth, with resource attributes carried down."""
    if isinstance(o, list):
        for x in o:
            yield from _spans(x, inherited)
    elif isinstance(o, dict):
        if "resource" in o and isinstance(o["resource"], dict):
            inherited = {**inherited, **_attrs(o["resource"].get("attributes"))}
        if "name" in o and "attributes" in o:
            yield o, {**inherited, **_attrs(o["attributes"])}
        for v in o.values():
            if isinstance(v, (list, dict)):
                yield from _spans(v, inherited)


def _int(v: object) -> int:
    try:
        return int(v)  # type: ignore[arg-type]  # a token count arrives as int or str
    except (TypeError, ValueError):
        return 0


def _at(span: dict) -> datetime | None:
    """The span's start as a UTC datetime, or None."""
    ns = span.get("startTimeUnixNano") or span.get("start_time_unix_nano")
    try:
        if ns:
            return datetime.fromtimestamp(int(ns) / 1e9, UTC)
        t = span.get("startTime") or span.get("start_time") or span.get("timestamp")
        if isinstance(t, (int, float)):
            return datetime.fromtimestamp(t / 1000 if t > 1e11 else t, UTC)
        if isinstance(t, str) and t:
            parsed = datetime.fromisoformat(t.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _day(span: dict) -> str:
    ns = span.get("startTimeUnixNano") or span.get("start_time_unix_nano")
    if ns:
        return datetime.fromtimestamp(int(ns) / 1e9, UTC).date().isoformat()
    t = span.get("startTime") or span.get("start_time") or span.get("timestamp")
    if isinstance(t, (int, float)):
        return datetime.fromtimestamp(t / 1000 if t > 1e11 else t, UTC).date().isoformat()
    return str(t)[:10] if t else "unknown"


def _first(attrs: dict[str, object], keys: Iterable[str]) -> str:
    for k in keys:
        if attrs.get(k):
            return str(attrs[k])
    return ""


def read_calls(lines: Iterable[str]) -> list[Call]:
    """`chat` spans with token counts. Lines that are not JSON, metrics and logs are skipped."""
    calls = []
    for line in lines:
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        for span, attrs in _spans(doc, {}):
            name = str(span.get("name", ""))
            if not (name == "chat" or name.startswith("chat ")) or IN not in attrs:
                continue
            calls.append(
                Call(
                    day=_day(span),
                    conversation=str(attrs.get(CONVERSATION, "")) or "unknown",
                    branch=_first(attrs, BRANCH) or "unknown",
                    model=_first(attrs, MODEL) or "unknown",
                    tokens_in=_int(attrs.get(IN)),
                    tokens_out=_int(attrs.get(OUT)),
                    tokens_cached=_int(attrs.get(CACHED)),
                    at=_at(span),
                )
            )
    return calls


# --- money and specs (pure, tested in tests/factory/test_cost_report.py) ----------------------


def _count(v: object) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v > 0 else None


def money(path: Path = MATURITY) -> float | None:
    """Copilot seats x price per seat per month from maturity.yaml; None when not given."""
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("copilot"), dict):
        return None
    seats = _count(data["copilot"].get("seats"))
    price = _count(data["copilot"].get("price_per_seat_month_usd"))
    return seats * price if seats is not None and price is not None else None


def money_line(path: Path = MATURITY) -> str:
    total = money(path)
    if total is None:
        return f"Copilot seats: {SEAT_NOT_GIVEN}"
    import yaml

    cp = yaml.safe_load(path.read_text(encoding="utf-8"))["copilot"]
    seats, price = cp["seats"], cp["price_per_seat_month_usd"]
    return f"Copilot seats: ${total:.2f}/month ({seats:g} seats x ${price:.2f}), not prorated"


def _utc(seconds: str) -> datetime:
    return datetime.fromtimestamp(int(seconds), UTC)


def git_commits(
    root: Path, since: datetime | None = None, until: datetime | None = None
) -> list[Commit]:
    """Commits of `git log --first-parent` carrying `Built-by: builder <spec> ...`, oldest first.

    Committer times; `previous` is the first parent's time even when it is older than `since`."""
    fmt = "%H%x1f%ct%x1f%P%x1f%B%x1e"
    try:
        p = subprocess.run(
            ["git", "log", "--first-parent", f"--format={fmt}"],
            cwd=root,
            capture_output=True,
            text=True,
        )
    except OSError:
        return []
    if p.returncode != 0:
        return []
    times: dict[str, datetime] = {}
    records = []
    for rec in p.stdout.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 4:
            continue
        sha, ct, parents, body = parts
        times[sha] = _utc(ct)
        records.append((sha, parents.split(), body))
    out = []
    for sha, parents, body in reversed(records):
        line = next((ln for ln in body.splitlines() if ln.startswith(TRAILER)), None)
        at = times[sha]
        if line is None or (since and at < since) or (until and at >= until):
            continue
        words = line[len(TRAILER) :].strip().split(maxsplit=1)
        if not words:
            continue
        # the first parent of a first-parent commit is the next record: always listed
        previous = times.get(parents[0]) if parents else None
        out.append(Commit(previous, at, words[0], words[1].strip() if len(words) > 1 else ""))
    return out


def by_spec(calls: list[Call], commits: list[Commit]) -> dict[str, list[Call]]:
    """The calls made while each spec was being built: (previous commit, its commit]."""
    out: dict[str, list[Call]] = {OUTSIDE: []}
    for c in calls:
        owner = None
        if c.at is not None:
            owner = next(
                (
                    k.spec
                    for k in commits
                    if (k.previous is None or k.previous < c.at) and c.at <= k.at
                ),
                None,
            )
        out.setdefault(owner or OUTSIDE, []).append(c)
    return out


def summarize(
    calls: list[Call], price=None, specs: dict[str, list[Call]] | None = None
) -> dict[str, dict[str, Totals]]:
    """Totals by branch, model, day and conversation, plus the overall total; with `specs`
    (from by_spec), also by spec."""
    if price is None:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
        from incident_analyzer.usage.pricing import estimate_cost as price
    out: dict[str, dict[str, Totals]] = {
        k: defaultdict(Totals) for k in ("all", "branch", "model", "day", "conversation")
    }
    for c in calls:
        usd = price(c.model, c.tokens_in, c.tokens_out)
        for k, key in (
            ("all", "all"),
            ("branch", c.branch),
            ("model", c.model),
            ("day", c.day),
            ("conversation", c.conversation),
        ):
            out[k][key].add(c, usd)
    if specs is not None:
        out["spec"] = defaultdict(Totals)
        for spec, spec_calls in specs.items():
            out["spec"][spec]  # the outside row exists even when empty
            for c in spec_calls:
                out["spec"][spec].add(c, price(c.model, c.tokens_in, c.tokens_out))
    return out


def render(
    summary: dict[str, dict[str, Totals]], top: int = 10, money: str = "", by_spec: str = ""
) -> str:
    total = summary["all"].get("all")
    if total is None:
        return (
            "No Copilot LLM calls found. Is the OTel file exporter on? "
            "See docs/factory/DEV-USAGE.md."
        )
    share = f"{total.tokens_cached / total.tokens_in:.0%}" if total.tokens_in else "n/a"
    unpriced = f"; {total.unpriced_calls} calls on unpriced models" if total.unpriced_calls else ""
    lines = [
        f"Copilot development usage: {total.calls} LLM calls in {len(total.conversations)}"
        f" conversations, {total.tokens_in:,} in / {total.tokens_out:,} out tokens,"
        f" {share} of input from cache.",
        f"API equivalent ${total.api_equivalent_usd:.2f} (comparison only: Copilot is paid"
        f" per seat){unpriced}.",
    ]
    if money:
        lines.append(money)
    for dim, title in (("branch", "By branch (feature)"), ("model", "By model"), ("day", "By day")):
        rows = sorted(summary[dim].items(), key=lambda kv: -(kv[1].tokens_in + kv[1].tokens_out))
        if dim == "day":  # the last `top` days, oldest first
            rows = sorted(summary[dim].items())[-top:]
        lines += ["", f"{title}:", f"  {'':<34} {'calls':>6} {'tokens':>12} {'conv':>5}"]
        for key, t in rows[:top]:
            tokens = t.tokens_in + t.tokens_out
            lines.append(f"  {key[:34]:<34} {t.calls:>6} {tokens:>12,} {len(t.conversations):>5}")
    if by_spec:
        lines += ["", by_spec]
    elif "spec" in summary:
        lines += [
            "",
            "By spec (pipeline runs):",
            f"  {'':<44} {'calls':>6} {'tokens':>12} {'API USD':>8}",
        ]
        for key, t in spec_rows(summary["spec"], top):
            tokens = t.tokens_in + t.tokens_out
            lines.append(
                f"  {key[:44]:<44} {t.calls:>6} {tokens:>12,} {t.api_equivalent_usd:>8.2f}"
            )
    return "\n".join(lines)


def spec_rows(rows: dict[str, Totals], top: int = 10) -> list[tuple[str, Totals]]:
    """Specs by tokens, most first, ties by name, at most `top`; the outside row always last."""
    specs = sorted(
        ((k, t) for k, t in rows.items() if k != OUTSIDE),
        key=lambda kv: (-(kv[1].tokens_in + kv[1].tokens_out), kv[0]),
    )[:top]
    return specs + [(OUTSIDE, rows.get(OUTSIDE, Totals()))]


def _is_checkout(root: Path) -> bool:
    try:
        p = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=root, capture_output=True)
    except OSError:
        return False
    return p.returncode == 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("files", nargs="*", type=Path, default=[DEFAULT_FILE])
    ap.add_argument("--days", type=int, help="only the last N days")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--maturity", type=Path, default=MATURITY, help="seats and price per seat")
    ap.add_argument("--by-spec", action="store_true", help="tokens per spec built by @builder")
    args = ap.parse_args(argv)
    calls: list[Call] = []
    for f in args.files:
        if not f.exists():
            print(f"{f}: not found. See docs/factory/DEV-USAGE.md to switch the export on.")
            return 1
        calls += read_calls(f.read_text(encoding="utf-8", errors="replace").splitlines())
    since_at = None
    if args.days:
        since_at = datetime.now(UTC) - timedelta(days=args.days)
        since = since_at.date().isoformat()
        calls = [c for c in calls if c.day >= since]
    specs, no_git = None, ""
    if args.by_spec:
        commits = git_commits(ROOT, since_at, None)
        specs = by_spec(calls, commits)
        if not commits and not _is_checkout(ROOT):
            no_git = "no git history: by-spec unavailable"
    summary = summarize(calls, specs=specs)
    if args.json:
        print(
            json.dumps(
                {
                    dim: {
                        k: {
                            **{
                                f: getattr(t, f)
                                for f in (
                                    "calls",
                                    "tokens_in",
                                    "tokens_out",
                                    "tokens_cached",
                                    "unpriced_calls",
                                )
                            },
                            "api_equivalent_usd": round(t.api_equivalent_usd, 4),
                            "conversations": len(t.conversations),
                        }
                        for k, t in rows.items()
                    }
                    for dim, rows in summary.items()
                }
                | {"money_usd": money(args.maturity)}
            )
        )
    else:
        print(render(summary, money=money_line(args.maturity), by_spec=no_git))
    return 0


if __name__ == "__main__":
    sys.exit(main())
