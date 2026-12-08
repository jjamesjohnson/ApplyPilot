"""Local patch #37: JobSpy search rotation (searches_per_run) + catch-up hours_old.

Offline: _run_one_search is replaced, no request leaves the machine.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from applypilot.discovery import jobspy as ap_js

CFG = {
    "queries": [{"query": "A", "tier": 1}, {"query": "B", "tier": 2}, {"query": "C", "tier": 3}],
    "locations": [{"location": "Remote", "remote": True}, {"location": "Minneapolis, MN", "remote": False}],
    "defaults": {},
    "jobspy": {"searches_per_run": 2},
}


@pytest.fixture
def conn(monkeypatch):
    c = sqlite3.connect(":memory:")
    monkeypatch.setattr(ap_js, "get_connection", lambda *a, **k: c)
    monkeypatch.setattr(ap_js, "init_db", lambda *a, **k: c)
    c.execute("CREATE TABLE jobs (url TEXT PRIMARY KEY)")
    return c


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake_one(s, sites, rps, hours_old, *rest):
        seen.append((ap_js.search_key(s), hours_old))
        if s["query"] == "C":
            return {"new": 0, "existing": 0, "errors": 1, "total": 0, "error": "boom"}
        return {"new": 1, "existing": 0, "errors": 0, "total": 3}
    monkeypatch.setattr(ap_js, "_run_one_search", fake_one)
    return seen


def crawl(cfg=CFG):
    return ap_js._full_crawl(search_cfg=cfg, sites=["indeed"], hours_old=72)


def test_rotation_covers_all_searches_in_order(conn, calls):
    for _ in range(3):
        crawl()
    keys = [k for k, _ in calls]
    assert len(keys) == 6 and len(set(keys)) == 6  # 3 runs x 2 = every search once
    assert keys[:2] == ["A|Remote|remote", "A|Minneapolis, MN|onsite"]  # tier 1 first
    crawl()
    assert [k for k, _ in calls[6:]] == keys[:2]  # 4th run starts the cycle again, oldest first


def test_result_reports_counts(conn, calls):
    r = crawl()
    assert r["queries"] == 2 and r["queries_total"] == 6


def test_zero_means_every_search(conn, calls):
    crawl({**CFG, "jobspy": {"searches_per_run": 0}})
    assert len(calls) == 6
    assert conn.execute("SELECT COUNT(*) FROM jobspy_searches").fetchone()[0] == 6


def test_failures_back_off_after_three(conn):
    s = {"query": "C", "location": "Remote", "remote": True, "tier": 3}
    other = {"query": "A", "location": "Remote", "remote": True, "tier": 1}
    for _ in range(3):
        ap_js.record_search(conn, s, {"errors": 1, "error": "x"})
    ap_js.record_search(conn, other, {"errors": 0, "total": 1, "new": 0})
    row = conn.execute("SELECT fail_count, last_status, last_error FROM jobspy_searches "
                       "WHERE search_key = ?", (ap_js.search_key(s),)).fetchone()
    assert row == (3, "error", "x")
    now = datetime.now(timezone.utc).timestamp()
    assert ap_js.pick_searches(conn, [s, other], 5, now=now + 3600) == [other]       # backing off
    assert s in ap_js.pick_searches(conn, [s, other], 5, now=now + 2 * 86400)        # due again
    ap_js.record_search(conn, s, {"errors": 0, "total": 2, "new": 1})
    assert conn.execute("SELECT fail_count FROM jobspy_searches WHERE search_key = ?",
                        (ap_js.search_key(s),)).fetchone()[0] == 0


def test_catch_up_widens_hours_old(conn):
    s = {"query": "A", "location": "Remote", "remote": True}
    assert ap_js.search_hours_old(conn, s, 72, 168) == 72  # never run
    ap_js.record_search(conn, s, {"errors": 0})
    four_days = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
    conn.execute("UPDATE jobspy_searches SET last_checked_at = ?", (four_days,))
    assert ap_js.search_hours_old(conn, s, 72, 168) == 96 + 12
    ten_days = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    conn.execute("UPDATE jobspy_searches SET last_checked_at = ?", (ten_days,))
    assert ap_js.search_hours_old(conn, s, 72, 168) == 168  # capped


def test_crawl_passes_widened_hours_old(conn, calls):
    crawl()
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    conn.execute("UPDATE jobspy_searches SET last_checked_at = ?", (old,))
    for _ in range(3):
        crawl()
    widened = [h for k, h in calls[2:] if k.startswith("A|")]
    assert widened and all(h == 120 + 12 for h in widened)
