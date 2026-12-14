"""Offline tests for the role gate before scoring (local patch #58). No LLM, no real data folder."""
from __future__ import annotations

import sqlite3

import pytest

from applypilot import score_gate as g


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(tmp_path / "t.db")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE jobs (url TEXT PRIMARY KEY, title TEXT, full_description TEXT, fit_score INTEGER, discovered_at TEXT, "
              "applied_at TEXT, review_status TEXT, review_reason TEXT, reviewed_at TEXT, rejected_stage TEXT, "
              "reject_reason TEXT, send_status TEXT, send_reviewed_at TEXT)")
    from applypilot import review
    review.ensure_columns(c)
    monkeypatch.setattr("applypilot.config.load_search_config", lambda: {})
    return c


def _add(c, url, title, score=None, status=None):
    c.execute("INSERT INTO jobs (url, title, full_description, fit_score, review_status) VALUES (?,?,?,?,?)",
              (url, title, "desc", score, status))
    c.commit()


@pytest.mark.parametrize("title,group", [
    ("Senior Sales Engineer", "sales"), ("Presales Consultant - SAP", "sales"), ("Pre-Sales Enterprise Architect", "sales"),
    ("Corporate Account Executive", "sales"), ("Director, Professional Services", "director"),
    ("Head of Delivery", "director"), ("VP, Services Delivery", "vp"), ("Vice President, Engineering", "vp"),
    ("Associate VP, AI Factory", "vp"), ("Senior Project Manager", "project manager"), ("Sr PM", "project manager"),
    ("Scrum Master / Team Coach", "project manager"), ("Technical Program Manager", "project manager"),
    ("Manager, Professional Services", "manager"), ("Implementation Manager", "manager"),
])
def test_held_titles(title, group):
    assert g.classify(title) == group


@pytest.mark.parametrize("title", [
    "Implementation Analyst / Manager", "Workday HCM Implementation Consultant, Manager",
    "Salesforce Implementation Consultant", "Solutions Architect", "Integration Engineer",
    "Professional Services Consultant", "Technical Implementation Consultant", "Forward Deployed Engineer",
    "Customer Success Architect", "Application Specialist", "",
])
def test_scored_titles(title):
    assert g.classify(title) is None


def test_sweep_holds_and_queue_skips_held(conn):
    from applypilot.database import get_jobs_by_stage
    _add(conn, "a", "Director of Delivery")
    _add(conn, "b", "Implementation Consultant")
    _add(conn, "c", "Regional Sales Manager", status="rejected")
    assert g.sweep(conn)["held"] == 1
    held = {r[0]: r[1] for r in conn.execute("SELECT url, score_hold FROM jobs")}
    assert held == {"a": "director", "b": None, "c": None}
    urls = [j["url"] for j in get_jobs_by_stage(conn=conn, stage="pending_score", limit=0)]
    assert urls == ["b"]


def test_release_forces_scoring_and_survives_sweeps(conn):
    from applypilot.database import get_jobs_by_stage
    _add(conn, "a", "Director of Delivery")
    g.sweep(conn)
    g.release(conn, "a", source="test")
    assert g.sweep(conn) == {"held": 0, "freed": 0}
    assert [j["url"] for j in get_jobs_by_stage(conn=conn, stage="pending_score", limit=0)] == ["a"]
    assert conn.execute("SELECT action FROM job_events WHERE url='a'").fetchone()[0] == "release_score"
    g.hold(conn, "a", source="test")  # undo: the gate judges it again
    assert conn.execute("SELECT score_hold FROM jobs WHERE url='a'").fetchone()[0] == "director"


def test_release_needs_a_held_job(conn):
    _add(conn, "b", "Implementation Consultant")
    with pytest.raises(ValueError):
        g.release(conn, "b")


def test_scored_jobs_are_never_touched(conn):
    _add(conn, "a", "Director of Delivery", score=8)
    assert g.sweep(conn) == {"held": 0, "freed": 0}


def test_config_can_turn_gate_off_and_free_held_jobs(conn, monkeypatch):
    _add(conn, "a", "Director of Delivery")
    g.sweep(conn)
    monkeypatch.setattr("applypilot.config.load_search_config", lambda: {"score_gate": False})
    assert g.sweep(conn)["freed"] == 1
    assert conn.execute("SELECT score_hold FROM jobs WHERE url='a'").fetchone()[0] is None


def test_config_can_replace_groups(conn, monkeypatch):
    monkeypatch.setattr("applypilot.config.load_search_config",
                        lambda: {"score_gate": {"recruiters": {"titles": ["recruiter"]}}})
    _add(conn, "a", "Technical Recruiter")
    _add(conn, "b", "Director of Delivery")
    g.sweep(conn)
    assert dict(conn.execute("SELECT url, score_hold FROM jobs").fetchall()) == {"a": "recruiters", "b": None}


def test_pattern_edit_frees_jobs(conn, monkeypatch):
    _add(conn, "a", "Director of Delivery")
    g.sweep(conn)
    monkeypatch.setattr("applypilot.config.load_search_config",
                        lambda: {"score_gate": {"director": {"titles": ["director"], "except": ["delivery"]}}})
    assert g.sweep(conn)["freed"] == 1
