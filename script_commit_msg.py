"""The commit message claims only what exists (docs/commit-msg-impl-spec.md).

    python script_commit_msg.py <message file>    # run by .githooks/commit-msg

A `Built-by: builder <spec> ...` trailer names a spec that exists, with its `Version:` when it
has one; every decision `Q<n>` the message cites is recorded in docs/decisions.md or in a
spec's Relevant Decisions. Exit 1 with one line per finding on stderr, else 0.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TRAILER = "Built-by: builder"
# git's scissors under `commit -v`, whatever core.commentChar is, with LF or CRLF
SCISSORS = re.compile(r"^\S -+ >8 -+\r?$", re.M)
COMMENT_CHARS = "#;"
Q_REF = re.compile(r"(?<!\w)Q(\d+)(?!\d)(?:\s*[-–]\s*Q(\d+)(?!\d))?")
HEADING = re.compile(r"^## Q(\d+):", re.M)
TABLE_ROW = re.compile(r"^\|\s*Q(\d+)\s*\|", re.M)
VERSION = re.compile(r"^Version:\s*(v\d+)\s*$", re.M)


def message_text(raw: str) -> str:
    """What git keeps: up to the scissors line, without comment lines."""
    cut = SCISSORS.search(raw)
    kept = raw[: cut.start()] if cut else raw
    lines = (line.rstrip("\r") for line in kept.splitlines())
    return "\n".join(line for line in lines if not line.startswith(tuple(COMMENT_CHARS)))


def recorded(root: Path) -> set[int]:
    """Every decision number with a heading in decisions.md or a row in a spec's table."""
    numbers: set[int] = set()
    decisions = root / "docs" / "decisions.md"
    if decisions.is_file():
        text = decisions.read_text(encoding="utf-8", errors="replace")
        numbers |= {int(n) for n in HEADING.findall(text)}
    for spec in (root / "docs").glob("*-impl-spec.md"):
        text = spec.read_text(encoding="utf-8", errors="replace")
        numbers |= {int(n) for n in TABLE_ROW.findall(text)}
    return numbers


def cited(text: str) -> list[int]:
    """The decisions a message cites, in order; a range cites only its two ends."""
    out: list[int] = []
    for start, end in Q_REF.findall(text):
        out.append(int(start))
        if end:
            out.append(int(end))
    return list(dict.fromkeys(out))


def findings(raw: str, root: Path = ROOT) -> list[str]:
    text = message_text(raw)
    out: list[str] = []
    for line in text.splitlines():
        if not line.startswith(TRAILER):
            continue
        words = line[len(TRAILER) :].split()
        if words and not line[len(TRAILER)].isspace():
            continue  # "Built-by: builders" is another word
        if not words:
            out.append("Built-by names no spec")
            continue
        spec = words[0].strip("`")
        path = root / spec
        if not path.is_file():
            out.append(f"Built-by names {spec}, which does not exist")
            continue
        version = VERSION.search(path.read_text(encoding="utf-8", errors="replace"))
        built = re.fullmatch(r"v(\d+)", words[1]) if len(words) > 1 else None
        # an older version is history (an amend or rebase of an earlier build), never newer
        if version and (built is None or int(built.group(1)) > int(version.group(1)[1:])):
            out.append(f"Built-by names {spec} without its version {version.group(1)}")
    known = recorded(root)
    for n in cited(text):
        if n not in known:
            out.append(
                f"Q{n} is recorded nowhere (docs/decisions.md or a spec's Relevant Decisions)"
            )
    return out


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: script_commit_msg.py <message file>", file=sys.stderr)
        return 2
    raw = Path(args[0]).read_text(encoding="utf-8", errors="replace")
    found = findings(raw, root)
    for line in found:
        print(f"commit-msg: {line}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
