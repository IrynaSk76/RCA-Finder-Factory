"""Lessons: what the factory learned from its runs, kept until each one is encoded (Q120).

    python script_lessons.py harvest                       # new lessons from docs/factory/runs.md
    python script_lessons.py list [--open]
    python script_lessons.py close L001 --kind rule --in tests/x.py::test_y
    python script_lessons.py close L002 --kind agent --in .github/agents/verifier.agent.md
    python script_lessons.py close L003 --kind habit --in docs/factory/PIPELINE.md
    python script_lessons.py reject L004 --why "already covered by the gate"

A lesson comes from a bullet under "What the factory learned from this run" in runs.md. It is
open until a person closes it as a rule (a named test that must exist), a line in an agent's
file, or a habit written into a doc, or rejects it with a reason. One open longer than
MAX_OPEN_DAYS days fails the self-check (script_selfcheck.py).
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
STORE = ROOT / "docs" / "factory" / "lessons.yaml"
RUNS = ROOT / "docs" / "factory" / "runs.md"
MAX_OPEN_DAYS = 3
KINDS = ("rule", "agent", "habit")

LEARNED = "**What the factory learned from this run**"
RULE_TARGET = re.compile(r"^(?P<path>[^\s:][^:]*)::(?P<test>[A-Za-z_]\w*)$")


def key(text: str) -> str:
    """Identity of a lesson: the same words, whatever the wrapping and case."""
    norm = " ".join(text.split()).lower()
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]


def load(path: Path = STORE) -> list[dict]:
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return list(data or [])


def save(items: list[dict], path: Path = STORE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(items, allow_unicode=True, sort_keys=False, width=100)
    path.write_text(text, encoding="utf-8")


def learned_bullets(runs_md: str) -> list[tuple[str, str]]:
    """(source, text) for every bullet under a run's "What the factory learned" line."""
    found: list[tuple[str, str]] = []
    title, inside, bullet = "", False, ""

    def flush() -> None:
        nonlocal bullet
        if bullet:
            found.append((f"runs.md: {title}", " ".join(bullet.split())))
        bullet = ""

    for line in runs_md.splitlines():
        if line.startswith("## "):
            flush()
            title, inside = line[3:].strip(), False
            continue
        if line.strip() == LEARNED:
            flush()
            inside = True
            continue
        if not inside:
            continue
        if line.startswith("- "):
            flush()
            bullet = line[2:]
        elif bullet and line.strip() and line[:1].isspace():
            bullet += " " + line.strip()
        else:
            flush()
    flush()
    return found


def _number(lesson_id: str) -> int:
    m = re.fullmatch(r"L(\d+)", str(lesson_id))
    return int(m.group(1)) if m else 0


def harvest(items: list[dict], runs_md: str, today: date) -> list[dict]:
    """Append an open lesson for every learned bullet not yet known; return the new ones."""
    known = {i.get("key") for i in items}
    nxt = max((_number(i.get("id", "")) for i in items), default=0) + 1
    new: list[dict] = []
    for source, text in learned_bullets(runs_md):
        k = key(text)
        if k in known:
            continue
        known.add(k)
        new.append(
            {
                "id": f"L{nxt:03d}",
                "key": k,
                "date": today.isoformat(),
                "source": source,
                "lesson": text,
                "status": "open",
                "kind": None,
                "encoded_in": None,
                "why": None,
            }
        )
        nxt += 1
    items.extend(new)
    return new


def _find(items: list[dict], lesson_id: str) -> dict:
    for item in items:
        if item.get("id") == lesson_id:
            return item
    raise KeyError(f"no lesson {lesson_id}")


def close(items: list[dict], lesson_id: str, kind: str, where: str) -> dict:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}, not {kind!r}")
    if kind == "rule" and not RULE_TARGET.match(where):
        raise ValueError(f"a rule names the test that holds it as path::test_name, not {where!r}")
    if not where.strip():
        raise ValueError("say where the lesson is encoded")
    item = _find(items, lesson_id)
    item.update(status="encoded", kind=kind, encoded_in=where, why=None)
    return item


def reject(items: list[dict], lesson_id: str, why: str) -> dict:
    if not why.strip():
        raise ValueError("a rejected lesson needs the reason")
    item = _find(items, lesson_id)
    item.update(status="rejected", why=why.strip())
    return item


def _harvested(item: dict) -> date:
    return date.fromisoformat(str(item.get("date")))


def overdue(items: list[dict], today: date) -> list[dict]:
    return [
        i
        for i in items
        if i.get("status") == "open" and (today - _harvested(i)).days > MAX_OPEN_DAYS
    ]


def missing_rule_tests(items: list[dict], root: Path) -> list[dict]:
    """Rule lessons whose named test is gone: the rule is no longer held by anything."""
    missing: list[dict] = []
    for item in items:
        if item.get("status") != "encoded" or item.get("kind") != "rule":
            continue
        m = RULE_TARGET.match(str(item.get("encoded_in") or ""))
        path = root / m.group("path") if m else None
        if not m or path is None or not path.is_file():
            missing.append(item)
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not re.search(rf"\bdef {re.escape(m.group('test'))}\(", text):
            missing.append(item)
    return missing


def _line(item: dict) -> str:
    where = item.get("encoded_in") or item.get("why") or ""
    extra = f" [{item.get('kind') or ''}{': ' if where else ''}{where}]" if where else ""
    return f"{item['id']} {item['status']} {item['date']} {item['lesson']}{extra}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", type=Path, default=None, help="lessons file (default: the repo's)")
    ap.add_argument("--runs", type=Path, default=None, help="runs.md (default: the repo's)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("harvest", help="add the new learned bullets of runs.md as open lessons")
    p_list = sub.add_parser("list", help="every lesson, one line each")
    p_list.add_argument("--open", action="store_true", help="only the open ones")
    p_close = sub.add_parser("close", help="the lesson is encoded")
    p_close.add_argument("id")
    p_close.add_argument("--kind", required=True, help="rule | agent | habit")
    p_close.add_argument("--in", dest="where", required=True, help="where it is encoded")
    p_reject = sub.add_parser("reject", help="the lesson is not one, with the reason")
    p_reject.add_argument("id")
    p_reject.add_argument("--why", required=True)
    args = ap.parse_args(argv)

    store: Path = args.store or STORE
    runs: Path = args.runs or RUNS
    items = load(store)
    try:
        if args.cmd == "harvest":
            new = harvest(items, runs.read_text(encoding="utf-8"), datetime.now(UTC).date())
            if new:
                save(items, store)
            for item in new:
                print(item["id"])
        elif args.cmd == "list":
            for item in items:
                if not args.open or item.get("status") == "open":
                    print(_line(item))
        elif args.cmd == "close":
            print(_line(close(items, args.id, args.kind, args.where)))
            save(items, store)
        elif args.cmd == "reject":
            print(_line(reject(items, args.id, args.why)))
            save(items, store)
    except (ValueError, KeyError) as exc:
        print(f"refused: {exc.args[0] if exc.args else exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
