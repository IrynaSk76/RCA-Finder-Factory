"""Import documentation into the KB: user-guide PDFs and curated facts (Q103–Q108, ADR-0008).

Usage:
    python script_import_docs.py            # skip documents whose release/version is unchanged
    python script_import_docs.py --force    # re-import even when unchanged
"""

import hashlib
import logging
import sys
from pathlib import Path

from incident_analyzer.config import Settings
from incident_analyzer.index.sqlite_store import SqliteVecStore
from incident_analyzer.ingestion.curated_facts import load_curated_facts
from incident_analyzer.ingestion.pdf_document import parse_pdf
from incident_analyzer.models import DocumentRejected
from script_build_kb import setup_logging


def import_documentation(
    settings: Settings, store: SqliteVecStore, logger: logging.Logger, force: bool = False
) -> int:
    """Import every PDF directly in user_guides_dir, then curated facts. Return rejected count."""
    rejected = 0
    for path in sorted(Path(settings.user_guides_dir).glob("*.pdf")):
        try:
            result = store.replace_document(parse_pdf(path), force=force)
        except DocumentRejected as exc:
            logger.error("Not imported: %s", exc)
            rejected += 1
            continue
        label = f"{result.document} ({result.system}, {result.version_label})"
        if result.skipped:
            logger.info("Skipped %s: already imported. Use --force to re-import.", label)
        else:
            logger.info(
                "Imported %s: %d sections, %d with facts, %d facts, %d LLM calls.",
                label, result.sections, result.sections_with_facts, result.facts,
                result.llm_calls,
            )

    if settings.reference_facts_path:
        facts_path = Path(settings.reference_facts_path)
        fingerprint = hashlib.sha256(facts_path.read_bytes()).hexdigest()
        try:
            count = store.replace_curated_facts(
                load_curated_facts(facts_path), fingerprint, force=force
            )
        except DocumentRejected as exc:
            logger.error("Curated facts not imported: %s", exc)
            return rejected + 1
        if count is None:
            logger.info("Skipped curated facts: unchanged.")
        else:
            logger.info("Imported %d curated facts from %s.", count, facts_path)
    return rejected


def main() -> None:
    args = sys.argv[1:]
    if args not in ([], ["--force"]):
        print(__doc__)
        sys.exit(2)

    settings = Settings()
    logger = setup_logging(Path(settings.data_dir) / "import_docs.log")
    store = SqliteVecStore(settings)
    try:
        rejected = import_documentation(settings, store, logger, force=args == ["--force"])
    finally:
        store.close()
    if rejected:
        sys.exit(1)


if __name__ == "__main__":
    main()
