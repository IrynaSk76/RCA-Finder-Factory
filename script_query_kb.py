"""One-shot query against the episodic KB for manual spot-checks (Q17-style).

Usage:
    python script_query_kb.py "why is the FPC report empty for client X?"
"""

import sys

from incident_analyzer.agent.answer import answer
from incident_analyzer.config import Settings
from incident_analyzer.index.sqlite_store import SqliteVecStore


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print('Usage: python script_query_kb.py "<question>"')
        return 1
    query = argv[1]

    settings = Settings()
    store = SqliteVecStore(settings)
    try:
        print(answer(query, store, settings))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
