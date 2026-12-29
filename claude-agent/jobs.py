"""Status of the asx-vol daily option snapshot job, for the dashboard."""
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SYD = ZoneInfo("Australia/Sydney")
RUN_AT = (16, 45)
LABEL = "com.asxvol.snapshot"


def _scheduled(day: datetime) -> datetime:
    return day.replace(hour=RUN_AT[0], minute=RUN_AT[1], second=0, microsecond=0)


def last_due(now: datetime) -> datetime:
    """Most recent weekday 16:45 that has already passed."""
    t = _scheduled(now)
    if t > now:
        t -= timedelta(days=1)
    while t.weekday() > 4:
        t -= timedelta(days=1)
    return t


def next_due(now: datetime) -> datetime:
    """Next weekday 16:45."""
    t = _scheduled(now)
    if t <= now:
        t += timedelta(days=1)
    while t.weekday() > 4:
        t += timedelta(days=1)
    return t


def _job_loaded() -> bool:
    r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    return r.returncode == 0


def asx_vol_status(base: Path | None = None, now: datetime | None = None, loaded: bool | None = None) -> dict:
    """Database size, last run and health of the snapshot job; `configured` is false before the first run."""
    base = Path(base or os.environ.get("ASX_VOL_DIR") or Path.home() / "code" / "asx-vol")
    now = now or datetime.now(SYD)
    db = base / "data" / "options.db"
    if not db.exists():
        return {"configured": False}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        day, ts, names, options = con.execute(
            "SELECT snap_date, MAX(snap_ts), COUNT(DISTINCT underlying), COUNT(*) FROM quotes "
            "WHERE snap_date = (SELECT MAX(snap_date) FROM quotes)").fetchone()
        days, first = con.execute("SELECT COUNT(DISTINCT snap_date), MIN(snap_date) FROM quotes").fetchone()
    finally:
        con.close()
    log = base / "data" / "snapshot.log"
    m = re.findall(r"done, (\d+) failed", log.read_text()) if log.exists() else []
    last = datetime.fromisoformat(ts)
    return {
        "configured": True,
        "job_loaded": _job_loaded() if loaded is None else loaded,
        "last_run": last.isoformat(),
        "stale": last < last_due(now) - timedelta(minutes=1),
        "failed": int(m[-1]) if m else None,
        "names": names,
        "options": options,
        "days": days,
        "first_day": first,
        "db_bytes": db.stat().st_size,
        "next_run": next_due(now).isoformat(),
    }
