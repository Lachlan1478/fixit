import sqlite3
from datetime import datetime

import pytest

import jobs

SYD = jobs.SYD


def at(y, m, d, h, mi):
    return datetime(y, m, d, h, mi, tzinfo=SYD)


@pytest.fixture
def base(tmp_path):
    (tmp_path / "data").mkdir()
    con = sqlite3.connect(tmp_path / "data" / "options.db")
    con.execute("CREATE TABLE quotes (snap_date TEXT, snap_ts TEXT, underlying TEXT, symbol TEXT)")
    rows = [("2026-12-30", "2026-12-30T16:45:30+11:00", u, f"{u}{i}") for u in ("BHP", "RIO") for i in range(3)]
    rows.append(("2026-12-29", "2026-12-29T16:45:30+11:00", "BHP", "BHPX"))
    con.executemany("INSERT INTO quotes VALUES (?,?,?,?)", rows)
    con.commit()
    (tmp_path / "data" / "snapshot.log").write_text("BHP: 3 options\ndone, 0 failed: []\n")
    return tmp_path


def test_not_configured_without_database(tmp_path):
    assert jobs.asx_vol_status(tmp_path) == {"configured": False}


def test_status_reports_latest_run_and_history(base):
    s = jobs.asx_vol_status(base, now=at(2026, 12, 30, 17, 0), loaded=True)
    assert (s["names"], s["options"], s["days"], s["first_day"]) == (2, 6, 2, "2026-12-29")
    assert s["failed"] == 0 and not s["stale"] and s["job_loaded"]
    assert s["next_run"].startswith("2026-12-31T16:45")
    assert s["db_bytes"] > 0


def test_stale_when_a_due_run_was_missed(base):
    assert jobs.asx_vol_status(base, now=at(2026, 12, 31, 17, 0), loaded=True)["stale"]


def test_weekend_next_run_is_monday_and_failures_are_read_from_the_log(base):
    (base / "data" / "snapshot.log").write_text("done, 2 failed: ['A', 'B']\n")
    s = jobs.asx_vol_status(base, now=at(2027, 1, 2, 12, 0), loaded=False)
    assert s["failed"] == 2 and not s["job_loaded"]
    assert s["next_run"].startswith("2027-01-04T16:45")
    assert jobs.last_due(at(2027, 1, 2, 12, 0)) == at(2027, 1, 1, 16, 45)
