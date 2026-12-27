#!/usr/bin/env python
"""Operator CLI for S4.5 SQLite backup preparation.

Default is dry-run (no files are created, source DB is not opened).
Use --execute only after explicit operator approval; it creates a unique
backup folder with SQLite Online Backup API output and a verified manifest.
Use --verify-only to verify an existing backup file read-only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scheduler_safety.backup import (  # noqa: E402
    BackupError,
    make_backup,
    verify_backup,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default='db.sqlite3', help='SQLite DB path (read-only)')
    parser.add_argument(
        '--backup-root',
        default=str(REPO_ROOT.parent / 'nautilus_scheduler_backups'),
        help='Root directory for unique backup folders',
    )
    parser.add_argument('--label', default='', help='Optional operator/change label')
    parser.add_argument(
        '--execute',
        action='store_true',
        help='Actually create a backup (requires separate operator approval)',
    )
    parser.add_argument(
        '--verify-only',
        metavar='BACKUP_FILE',
        default='',
        help='Verify an existing backup SQLite file read-only and exit',
    )
    args = parser.parse_args(argv)
    try:
        if args.verify_only:
            result = verify_backup(Path(args.verify_only))
            print(json.dumps({'ok': True, 'verification': result}, ensure_ascii=False, indent=2))
            return 0
        result = make_backup(
            Path(args.source),
            Path(args.backup_root),
            execute=bool(args.execute),
            label=args.label,
        )
        print(json.dumps({'ok': True, **result}, ensure_ascii=False, indent=2))
        return 0
    except BackupError as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
