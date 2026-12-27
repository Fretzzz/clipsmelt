"""Daily copies of the database (safe while the agent is running). Media is not included:
finished clips are on Instagram and footage can be fetched again; approvals and history cannot."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import get_settings

KEEP = 14


def _db_path() -> Path | None:
    url = get_settings().database_url
    return Path(url[len("sqlite:///"):]) if url.startswith("sqlite:///") else None


def backup(dest: Path | None = None) -> Path | None:
    src = _db_path()
    if not src or not src.exists():
        return None
    folder = get_settings().data_dir / "backups"
    dest = dest or folder / f"clipagent-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.unlink(missing_ok=True)
    with closing(sqlite3.connect(src, timeout=30)) as a, closing(sqlite3.connect(tmp)) as b:
        a.backup(b)
        if b.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("the database copy failed its integrity check")
    tmp.replace(dest)
    return dest


def backup_if_due(log=print) -> Path | None:
    folder = get_settings().data_dir / "backups"
    have = sorted(folder.glob("clipagent-*.db"))
    if have and datetime.now(timezone.utc).timestamp() - have[-1].stat().st_mtime < timedelta(hours=23).total_seconds():
        return None
    out = backup()
    if out:
        log(f"database backed up to {out.name}")
        for old in sorted(folder.glob("clipagent-*.db"))[:-KEEP]:
            old.unlink()
    return out
