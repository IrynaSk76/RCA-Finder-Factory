import argparse
from datetime import UTC, datetime, timedelta
from pathlib import Path

from incident_analyzer.config import Settings
from incident_analyzer.usage.tracker import UsageTracker

parser = argparse.ArgumentParser(description="Show token/cost usage, optionally by period.")
period = parser.add_mutually_exclusive_group()
period.add_argument("--today", action="store_true")
period.add_argument("--month", action="store_true", help="since the 1st of the current month")
period.add_argument("--year", action="store_true", help="since Jan 1st of the current year")
period.add_argument("--days", type=int, metavar="N", help="since N days ago")
parser.add_argument("--by-task", action="store_true", help="also cost per incident (Inbox answers)")
args = parser.parse_args()

now = datetime.now(UTC)
since = None
if args.today:
    since = now.replace(hour=0, minute=0, second=0, microsecond=0)
elif args.month:
    since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
elif args.year:
    since = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
elif args.days is not None:
    since = now - timedelta(days=args.days)

settings = Settings()
tracker = UsageTracker(Path(settings.usage_db))
print(tracker.report(since=since))
if args.by_task:
    print()
    print(tracker.task_report(since=since))
