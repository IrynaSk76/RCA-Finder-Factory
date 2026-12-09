"""Rebuild the episodic KB from its stored Messages (catalog v2 / schema v2).

Usage:
    python script_rebuild_kb.py

L1 Messages are read from the existing DB (Q85: L2/L3 are re-derivable from L1) and
merged with the current exports. A fresh DB is built next to the old one; only on
success is the old file renamed to a timestamped backup (never deleted).
"""

import logging
import sqlite3
from datetime import datetime
from pathlib import Path

from incident_analyzer.config import Settings
from incident_analyzer.index.sqlite_store import SqliteVecStore
from incident_analyzer.models import Message
from script_build_kb import collect_messages, setup_logging


def read_l1_messages(db_path: Path) -> list[Message]:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT message_id, source_type, source_ref, content, content_hash, inc_number, "
            "stated_system, created_at FROM message ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()
    return [
        Message(
            message_id=r[0],
            source_type=r[1],
            source_ref=r[2],
            content=r[3],
            content_hash=r[4],
            inc_number=r[5],
            stated_system=r[6],
            created_at=datetime.fromisoformat(r[7]) if r[7] else None,
        )
        for r in rows
    ]


def merge_messages(old: list[Message], new: list[Message]) -> list[Message]:
    merged: dict[str, Message] = {}
    for m in [*old, *new]:
        merged.setdefault(m.content_hash, m)
    return list(merged.values())


def log_summary(db_path: Path, logger: logging.Logger) -> None:
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        by_system = conn.execute(
            "SELECT system, COUNT(*) FROM episode GROUP BY system ORDER BY 2 DESC"
        ).fetchall()
        unknown_apps = conn.execute(
            "SELECT COUNT(*) FROM episode WHERE application = 'unknown'"
        ).fetchone()[0]
        patterns = conn.execute("SELECT COUNT(*) FROM pattern").fetchone()[0]
        fixes = conn.execute("SELECT COUNT(*) FROM fix").fetchone()[0]
    finally:
        conn.close()
    logger.info("Episodes per system: %s", ", ".join(f"{s}={n}" for s, n in by_system) or "(none)")
    logger.info(
        "Episodes with unknown application: %d | patterns: %d | fixes: %d",
        unknown_apps,
        patterns,
        fixes,
    )


def kb_check(settings: Settings) -> None:
    """The integrity check after a successful build: its lines only, never the exit code, and
    nothing it raises (a locked feedback.db, say) undoes the build."""
    from script_kb_check import check

    if settings.kb_check_outbox and not settings.inbox_base_dir:
        print("UNMEASURED answer outbox: KB_CHECK_OUTBOX is set but INBOX_BASE_DIR is empty")
    outbox = None
    if settings.kb_check_outbox and settings.inbox_base_dir:
        outbox = Path(settings.inbox_base_dir) / settings.inbox_output_subdir
    try:
        checks = check(Path(settings.kb_db_path), Path(settings.feedback_db), outbox)
    except Exception as exc:  # noqa: BLE001 — the class only: a message may hold row text
        print(f"UNMEASURED kb check: it broke: {type(exc).__name__}")
        return
    for line in checks:
        if not (outbox is None and settings.kb_check_outbox and line.name == "answer outbox"):
            print(line.line())


def main() -> int:
    settings = Settings()
    db = Path(settings.kb_db_path)
    logger = setup_logging(Path(settings.data_dir) / "rebuild_kb.log")
    logger.info("Starting KB rebuild of %s", db)

    old = read_l1_messages(db) if db.exists() else []
    exported = collect_messages(settings)
    messages = merge_messages(old, exported)
    logger.info(
        "Messages: %d from existing KB, %d from exports, %d after de-duplication.",
        len(old),
        len(exported),
        len(messages),
    )

    tmp = db.with_name(f"{db.stem}.rebuild{db.suffix}")
    try:
        store = SqliteVecStore(settings.model_copy(update={"kb_db_path": str(tmp)}))
        try:
            episode_ids = store.add_messages(messages)
        finally:
            store.close()
    except Exception:
        logger.exception("Rebuild incomplete; %s was left untouched. Resume from %s.", db, tmp)
        return 1

    if db.exists():
        backup = db.with_name(f"{db.stem}.v1-backup-{datetime.now():%Y%m%d-%H%M%S}{db.suffix}")
        db.replace(backup)
        logger.info("Previous KB kept as %s", backup)
    tmp.replace(db)
    logger.info("Rebuilt %d episodes into %s", len(episode_ids), db)
    log_summary(db, logger)
    kb_check(settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
