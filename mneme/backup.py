"""Nightly copies of Mneme's database, made with SQLite's online backup (consistent while Mneme runs).
Kept: the last 7 days and the last 4 Sundays. They live in data/backups, on the same disk as the
database, so they guard against mistakes, not against losing the server: back up the data folder too."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

KEEP_DAILY = 7
KEEP_WEEKLY = 4
AT_HOUR = 3  # local time, after the overnight stories have started


def folder(data_dir: Path) -> Path:
    return data_dir / "backups"


def _copies(out: Path) -> list[Path]:
    """Backups newest first: "mneme-20261201-030000.sqlite", and older ones named "maestro-…"."""
    found = [f for f in [*out.glob("mneme-*.sqlite"), *out.glob("maestro-*.sqlite")] if len(_stamp(f)) == 15]
    return sorted(found, key=_stamp, reverse=True)


def _stamp(f: Path) -> str:
    return f.stem.split("-", 1)[1] if "-" in f.stem else ""


def run(conn: sqlite3.Connection, data_dir: Path, now: datetime | None = None) -> Path:
    now = now or datetime.now()
    out = folder(data_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"mneme-{now:%Y%m%d-%H%M%S}.sqlite"
    dest = sqlite3.connect(path)
    try:
        conn.backup(dest)
    finally:
        dest.close()
    prune(out)
    return path


def prune(out: Path) -> list[Path]:
    """Keep the newest copy of each of the last 7 days, and of each of the last 4 Sundays."""
    files = _copies(out)
    keep: set[Path] = set()
    days: dict[str, Path] = {}
    for f in files:
        day = _stamp(f)[:8]
        days.setdefault(day, f)
    for day in sorted(days, reverse=True)[:KEEP_DAILY]:
        keep.add(days[day])
    sundays = [d for d in sorted(days, reverse=True) if datetime.strptime(d, "%Y%m%d").weekday() == 6]
    for day in sundays[:KEEP_WEEKLY]:
        keep.add(days[day])
    gone = [f for f in files if f not in keep]
    for f in gone:
        f.unlink(missing_ok=True)
    return gone


def listing(data_dir: Path) -> list[dict]:
    return [{"name": f.name, "size": f.stat().st_size, "when": _stamp(f)}
            for f in _copies(folder(data_dir))] if folder(data_dir).exists() else []


def seconds_until_next(tz: str, now: datetime | None = None) -> int:
    local = (now or datetime.now(ZoneInfo(tz))).astimezone(ZoneInfo(tz))
    nxt = local.replace(hour=AT_HOUR, minute=30, second=0, microsecond=0)
    if nxt <= local:
        nxt += timedelta(days=1)
    return int((nxt - local).total_seconds())
