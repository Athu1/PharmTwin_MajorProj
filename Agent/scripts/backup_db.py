"""Back up, check and test-restore the PharmTwinAI database.

  py -3 scripts/backup_db.py                          # back up to Agent/backups/
  py -3 scripts/backup_db.py --mirror D:/PharmBackup  # also copy to a second disk
  py -3 scripts/backup_db.py --status                 # when was the last good backup?
  py -3 scripts/backup_db.py --drill                  # restore the newest dump and check it
  py -3 scripts/backup_db.py --drill <file.sql.gz>    # ...or a specific one

Schedule the plain form nightly (Windows Task Scheduler, or cron on Linux) and
run ``--drill`` by hand once a month. A backup you have never restored is a
hope, not a backup.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.backup import (  # noqa: E402
    DEFAULT_BACKUP_DIR, BackupError, backup_status, create_backup, restore_drill,
)


def _human(n: int | None) -> str:
    if not n:
        return "0 B"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def main() -> int:
    ap = argparse.ArgumentParser(description="PharmTwinAI database backup")
    ap.add_argument("--out", default=str(DEFAULT_BACKUP_DIR),
                    help="Where the primary copy goes")
    ap.add_argument("--mirror", action="append", default=[],
                    help="Another folder to copy the dump into (repeatable): "
                         "a second disk, a USB drive, a synced cloud folder")
    ap.add_argument("--scheduled", action="store_true",
                    help="Mark this run as scheduled rather than manual")
    ap.add_argument("--no-prune", action="store_true",
                    help="Keep every old backup instead of applying retention")
    ap.add_argument("--status", action="store_true",
                    help="Report the last verified backup and exit")
    ap.add_argument("--drill", nargs="?", const="__latest__", default=None,
                    help="Restore a dump into a scratch database and compare row counts")
    args = ap.parse_args()

    if args.status:
        s = backup_status()
        print(s["message"])
        if s.get("last_backup_at"):
            print(f"  file     : {s.get('file_path')}")
            print(f"  size     : {_human(s.get('file_bytes'))}")
            print(f"  copies   : {s.get('copies') or 'primary only — no off-site copy'}")
        if s.get("recent_failures"):
            print(f"  WARNING  : {s['recent_failures']} failed backup run(s) in the last 7 days")
        return 0 if s.get("ok") else 1

    if args.drill is not None:
        target = args.drill
        if target == "__latest__":
            dumps = sorted(Path(args.out).glob("pharmtwinai-*.sql.gz"))
            if not dumps:
                print(f"No dumps found in {args.out}. Run a backup first.")
                return 1
            target = str(dumps[-1])
        print(f"Restore drill on {target} (into a scratch database, live data untouched)...")
        r = restore_drill(target)
        print(f"  {r['note']}")
        for table, (live, restored) in sorted(r["differences"].items()):
            print(f"    {table}: live={live} restored={restored}")
        return 0 if r["ok"] else 1

    print(f"Backing up to {args.out} ...")
    try:
        r = create_backup(args.out, mirrors=args.mirror,
                          kind="SCHEDULED" if args.scheduled else "MANUAL",
                          prune=not args.no_prune)
    except BackupError as exc:
        print(f"FAILED: {exc}")
        return 1

    print(f"  file     : {r['path']}")
    print(f"  size     : {_human(r['bytes'])}")
    print(f"  sha256   : {r['sha256'][:16]}...")
    print(f"  {r['verify_note']}")
    print(f"  rows     : " + ", ".join(f"{k}={v:,}" for k, v in sorted(r["row_counts"].items())))
    if r["mirrors_written"]:
        print(f"  copied to: {', '.join(r['mirrors_written'])}")
    else:
        print("  copied to: nowhere else — "
              "pass --mirror so a copy survives this machine being lost")
    for p in r["mirror_problems"]:
        print(f"  MIRROR FAILED: {p}")
    if r["pruned"]:
        print(f"  pruned   : {len(r['pruned'])} old backup(s)")
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
