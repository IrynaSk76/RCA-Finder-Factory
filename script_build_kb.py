"""Build the episodic knowledge base from email + ServiceNow exports (Slice 1).

Usage:
    python script_build_kb.py
"""

import logging
import sys
import time
from pathlib import Path

from incident_analyzer.config import Settings
from incident_analyzer.index.extraction import format_duration
from incident_analyzer.index.sqlite_store import SqliteVecStore
from incident_analyzer.ingestion import email as email_ingest
from incident_analyzer.ingestion import servicenow as snow_ingest
from incident_analyzer.models import Message


def setup_logging(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.INFO)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    stream_handler.setLevel(logging.INFO)

    package_logger = logging.getLogger("incident_analyzer")
    package_logger.setLevel(logging.INFO)
    package_logger.handlers.clear()
    package_logger.addHandler(file_handler)
    package_logger.addHandler(stream_handler)

    return logging.getLogger("incident_analyzer.script_build_kb")


def collect_messages(settings: Settings) -> list[Message]:
    data_dir = Path(settings.data_dir)
    messages: list[Message] = []

    # Change from glob to rglob if you wish to include files in subdirectories as well.
    for path in sorted((data_dir / "export_emails").glob("*.json")):
        messages.extend(email_ingest.ingest(path))
    for path in sorted((data_dir / "export_servicenow").glob("*.csv")):
        messages.extend(snow_ingest.ingest(path))

    return messages


def main() -> None:
    settings = Settings()
    log_path = Path(settings.data_dir) / "build_kb.log"
    logger = setup_logging(log_path)
    logger.info("Starting KB build. Log file: %s", log_path)

    start_total = time.perf_counter()
    messages = collect_messages(settings)
    logger.info("Collected %d messages.", len(messages))

    store = SqliteVecStore(settings)
    try:
        episode_ids = store.add_messages(messages)
        total_time = time.perf_counter() - start_total
        logger.info(
            "Built %d episodes into %s in %s.",
            len(episode_ids),
            settings.kb_db_path,
            format_duration(total_time),
        )
        # Imported lazily: script_import_docs reuses setup_logging from this module.
        from script_import_docs import import_documentation

        import_documentation(settings, store, logger)
    finally:
        store.close()
    from script_rebuild_kb import kb_check  # the same check on the same files, after closing

    kb_check(settings)


if __name__ == "__main__":
    main()
