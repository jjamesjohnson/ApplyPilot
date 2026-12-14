"""Offline tests for the per-phase reject + send gate patch (BUGS.md #35).

Runs against a COPY of a data folder (default ~/.applypilot); never touches the original,
never calls an LLM, never starts Chrome.

    ~/.pyenv/versions/3.13.0/bin/python -m pytest tests/test_gates.py -q
    APPLYPILOT_SRC=/path/to/data python -m pytest tests/test_gates.py -q
"""
from __future__ import annotations

import importlib
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(os.environ.get("APPLYPILOT_SRC", Path.home() / ".applypilot"))


@pytest.fixture()
def ap(tmp_path, monkeypatch):
    """Fresh copy of the data folder + freshly imported applypilot modules pointed at it."""
    data = tmp_path / "data"
    data.mkdir()
    for name in ("searches.yaml", "profile.json", "employers.yaml"):
        if (SRC / name).exists():
            shutil.copy(SRC / name, data / name)
    src = sqlite3.connect(f"file:{SRC / 'applypilot.db'}?mode=ro", uri=True)
    out = sqlite3.connect(data / "applypilot.db")
    src.backup(out)
    out.close()
    src.close()
    monkeypatch.setenv("APPLYPILOT_DIR", str(data))
    for mod in [m for m in sys.modules if m == "applypilot" or m.startswith("applypilot.")]:
        del sys.modules[mod]
    config = importlib.import_module("applypilot.config")
    database = importlib.import_module("applypilot.database")
    review = importlib.import_module("applypilot.review")
    database.init_db()
    conn = database.get_connection()
    cfg = {"require_approval": True, "require_send_approval": True}
    monkeypatch.setattr(config, "load_search_config", lambda: dict(cfg))

    class NS:
        pass

    ns = NS()
    ns.config, ns.database, ns.review, ns.conn, ns.cfg, ns.data = config, database, review, conn, cfg, data
    yield ns
    database.close_connection()


def _one(conn, where: str) -> str:
    row = conn.execute(f"SELECT url FROM jobs WHERE {where} LIMIT 1").fetchone()
    if row is None:
        pytest.skip(f"no job matching {where}")
    return row[0]


def test_schema(ap):
    cols = {r[1] for r in ap.conn.execute("PRAGMA table_info(jobs)")}
    assert {"rejected_stage", "reject_reason", "send_status", "send_reviewed_at"} <= cols
    assert ap.conn.execute("SELECT name FROM sqlite_master WHERE name='job_events'").fetchone()


def test_reject_skips_enrich_and_score(ap):
    db, rv, conn = ap.database, ap.review, ap.conn
    u = _one(conn, "detail_scraped_at IS NULL")
    before = {j["url"] for j in db.get_jobs_by_stage(conn, "pending_detail", limit=0)}
    assert u in before
    rv.decide(conn, u, "reject", stage="discover", reason="test")
    after = {j["url"] for j in db.get_jobs_by_stage(conn, "pending_detail", limit=0)}
    assert u not in after
    # enrichment's own query
    from applypilot.enrichment import detail
    skip = " AND ".join(f"site != '{s}'" for s in detail.SKIP_DETAIL_SITES)
    rows = conn.execute(f"SELECT url FROM jobs WHERE detail_scraped_at IS NULL AND {skip} "
                        "AND COALESCE(review_status, '') != 'rejected'").fetchall()
    assert u not in {r[0] for r in rows}

    s = _one(conn, "full_description IS NOT NULL AND fit_score IS NULL")
    rv.decide(conn, s, "reject", stage="score")
    assert s not in {j["url"] for j in db.get_jobs_by_stage(conn, "pending_score", limit=0)}


def test_review_gate_and_gate_off(ap):
    db, rv, conn = ap.database, ap.review, ap.conn
    u = _one(conn, "fit_score >= 7 AND full_description IS NOT NULL AND tailored_resume_path IS NULL")
    pend = lambda: {j["url"] for j in db.get_jobs_by_stage(conn, "pending_tailor", min_score=7, limit=0)}
    assert u not in pend()                       # gate on, undecided
    rv.decide(conn, u, "approve")
    assert u in pend()
    assert rv.still_wanted(conn, u)
    rv.decide(conn, u, "reject", stage="review")
    assert u not in pend() and not rv.still_wanted(conn, u)
    ap.cfg["require_approval"] = False           # gate off: rejected still excluded
    assert u not in pend()
    rv.decide(conn, u, "clear")
    assert u in pend()


def test_send_gate_blocks_apply(ap):
    rv, conn = ap.review, ap.conn
    from applypilot.apply import launcher
    u = _one(conn, "tailored_resume_path IS NOT NULL AND applied_at IS NULL "
                   "AND COALESCE(apply_status,'') != 'in_progress'")
    rv.decide(conn, u, "approve")
    # The data folder may already have this job send-approved (on 2026-12-14 every unapplied tailored
    # job was), so clear it on this copy: the test is about the gate, not the live data.
    rv.decide(conn, u, "send_clear")
    assert launcher.acquire_job(target_url=u) is None     # not send-approved yet
    with pytest.raises(ValueError):
        rv.decide(conn, _reject_other(rv, conn, u), "send_approve")
    rv.decide(conn, u, "send_approve")
    job = launcher.acquire_job(target_url=u)
    assert job and job["url"] == u
    launcher.release_lock(u)


def _reject_other(rv, conn, not_this: str) -> str:
    v = conn.execute("SELECT url FROM jobs WHERE url != ? LIMIT 1", (not_this,)).fetchone()[0]
    rv.decide(conn, v, "reject", stage="send")
    return v


def test_undo_walks_back(ap):
    rv, conn = ap.review, ap.conn
    u = _one(conn, "review_status IS NULL")
    rv.decide(conn, u, "approve")
    rv.decide(conn, u, "send_approve")
    rv.decide(conn, u, "reject", stage="send", reason="pay")
    st = lambda: conn.execute("SELECT review_status, send_status, reject_reason FROM jobs WHERE url=?",
                              (u,)).fetchone()
    assert tuple(st()) == ("rejected", None, "pay")
    rv.undo(conn, u)
    assert tuple(st()) == ("approved", "approved", None)
    rv.undo(conn, u)
    assert tuple(st()) == ("approved", None, None)
    rv.undo(conn, u)
    assert tuple(st()) == (None, None, None)
    assert rv.undo(conn, u) is None


def test_stats_exclude_rejected(ap):
    db, rv, conn = ap.database, ap.review, ap.conn
    before = db.get_stats(conn)
    u = _one(conn, "detail_scraped_at IS NULL AND COALESCE(review_status,'') != 'rejected'")
    rv.decide(conn, u, "reject", stage="discover")
    after = db.get_stats(conn)
    assert after["pending_detail"] == before["pending_detail"] - 1
    assert after["rejected"] == before["rejected"] + 1
