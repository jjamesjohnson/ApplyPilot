"""Local patch #53: jobs left 'in_progress' by a hard-stopped run go back to the queue. Offline.

Incident (2026-12-14): 5 jobs were stuck 'in_progress' since 2026-12-11 (runs stopped mid-job, before
patch #47); every later run, including apply --url, skipped them.

    python -m pytest tests/test_stale_locks.py -q
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from applypilot.apply import launcher
from applypilot.database import init_db


def _ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


@pytest.fixture
def conn(monkeypatch, tmp_path):
    c = init_db(tmp_path / "t.db")
    rows = [("u/stale", "in_progress", _ago(3 * 24 * 60)), ("u/live", "in_progress", _ago(5)),
            ("u/nodate", "in_progress", None), ("u/failed", "failed", _ago(3 * 24 * 60))]
    for url, status, at in rows:
        c.execute("INSERT INTO jobs (url, title, site, apply_status, agent_id, last_attempted_at, apply_attempts) "
                  "VALUES (?, 't', 's', ?, 'worker-0', ?, 0)", (url, status, at))
    c.commit()
    monkeypatch.setattr(launcher, "get_connection", lambda *a, **k: c)
    monkeypatch.delenv("APPLYPILOT_STALE_LOCK_MINUTES", raising=False)
    yield c
    c.close()


def _status(c):
    return {r[0]: (r[1], r[2], r[3]) for r in
            c.execute("SELECT url, apply_status, agent_id, apply_attempts FROM jobs")}


def test_releases_only_old_claims(conn):
    assert sorted(launcher.release_stale_locks()) == ["u/nodate", "u/stale"]
    s = _status(conn)
    assert s["u/stale"] == (None, None, 0)          # back in the queue, no attempt used
    assert s["u/nodate"] == (None, None, 0)
    assert s["u/live"] == ("in_progress", "worker-0", 0)   # a running session keeps its claim
    assert s["u/failed"][0] == "failed"


def test_threshold_from_env(conn, monkeypatch):
    monkeypatch.setenv("APPLYPILOT_STALE_LOCK_MINUTES", "1")
    assert sorted(launcher.release_stale_locks()) == ["u/live", "u/nodate", "u/stale"]
