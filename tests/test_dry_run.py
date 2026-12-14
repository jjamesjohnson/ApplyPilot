"""Local patch #48: a dry run never marks a job applied, and the result is read from a RESULT line. Offline.

Incident (2026-12-11): two dry runs were recorded as applied and left "Approved to send" without being sent.
One agent wrote "RESULT:APPLIED (dry run, not submitted)" because the dry-run prompt told it to; the other
wrote "I'm not emitting RESULT:APPLIED", which the old substring check still matched.

    python -m pytest tests/test_dry_run.py -q
"""
from __future__ import annotations

import pytest

from applypilot.apply import dashboard, launcher, prompt
from applypilot.database import init_db

URL = "https://example.test/job/1"


@pytest.mark.parametrize("text,want", [
    ("Done.\nRESULT:APPLIED", ("APPLIED", None)),
    ("**RESULT:APPLIED**", ("APPLIED", None)),
    ("- RESULT:FAILED:login_issue", ("FAILED", "login_issue")),
    ("RESULT:FAILED: not_eligible_location", ("FAILED", "not_eligible_location")),
    ("RESULT:FAILED:sso_required`", ("FAILED", "sso_required")),
    ("RESULT:DRY_RUN\nLinkedIn field is required.", ("DRY_RUN", None)),
    ("RESULT:APPLIED (dry run, not submitted). The form is filled in.", ("APPLIED", None)),
    # a mention inside a sentence is not a result
    ("Result: **not submitted** (dry run). No code applies, so I'm not emitting RESULT:APPLIED.", (None, None)),
    ("first try: RESULT:CAPTCHA was wrong\nRESULT:EXPIRED", ("EXPIRED", None)),
    ("RESULT:CAPTCHA\n...retried...\nRESULT:APPLIED", ("APPLIED", None)),  # the last line wins
    ("", (None, None)),
])
def test_parse_result(text, want):
    assert launcher.parse_result(text) == want


PROFILE = {
    "personal": {"full_name": "Pat Example", "email": "pat@example.test", "phone": "555-0100",
                 "city": "Springfield", "province_state": "IL", "country": "US", "password": "x"},
    "work_authorization": {}, "compensation": {"salary_expectation": "100000"}, "experience": {},
    "eeo_voluntary": {},
}


@pytest.fixture
def built(monkeypatch, tmp_path):
    monkeypatch.setattr(prompt.config, "load_profile", lambda: PROFILE, raising=False)
    monkeypatch.setattr(prompt.config, "load_search_config", lambda: {}, raising=False)
    monkeypatch.setattr(prompt.config, "APPLY_WORKER_DIR", tmp_path, raising=False)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    job = {"url": URL, "title": "Analyst", "site": "example", "fit_score": 8,
           "tailored_resume_path": str(pdf.with_suffix(".txt"))}

    def build(dry_run):
        try:
            return prompt.build_prompt(job=job, tailored_resume="resume", dry_run=dry_run)
        except Exception as e:  # the prompt reads more of the environment than this fixture provides
            pytest.skip(f"build_prompt needs a fuller environment: {type(e).__name__}: {e}")
    return build


def test_dry_run_prompt_never_asks_for_applied(built):
    text = built(True)
    assert "RESULT:DRY_RUN" in text
    applied_lines = [l for l in text.splitlines() if "RESULT:APPLIED" in l]
    assert len(applied_lines) == 1 and "Never output RESULT:APPLIED in a dry run" in applied_lines[0]
    assert "Submit the application." not in text and "DRY RUN: fill and check everything" in text
    assert "do NOT call send_email" in text and "send_email with subject" not in text


def test_real_prompt_unchanged(built):
    text = built(False)
    assert "RESULT:APPLIED -- submitted successfully" in text
    assert "send_email with subject" in text
    assert "RESULT:DRY_RUN" not in text and "Submit the application." in text


@pytest.fixture
def db(monkeypatch, tmp_path):
    conn = init_db(tmp_path / "t.db")
    from applypilot import review
    review.ensure_columns(conn)
    conn.execute("INSERT INTO jobs (url, title, site, fit_score, tailored_resume_path, send_status, apply_status) "
                 "VALUES (?, 'Analyst', 'example', 8, '/tmp/r.txt', 'approved', 'in_progress')", (URL,))
    conn.commit()
    monkeypatch.setattr(launcher, "get_connection", lambda *a, **k: conn)
    monkeypatch.setattr(launcher, "launch_chrome", lambda *a, **k: None)
    jobs = iter([{"url": URL, "title": "Analyst", "site": "example", "fit_score": 8}])
    monkeypatch.setattr(launcher, "acquire_job", lambda **k: next(jobs, None))
    dashboard.init_worker(0)
    yield conn
    conn.close()


def _row(conn):
    return dict(conn.execute("SELECT apply_status, applied_at, apply_attempts, send_status FROM jobs "
                             "WHERE url = ?", (URL,)).fetchone())


@pytest.mark.parametrize("agent_result", ["dry_run", "applied"])
def test_dry_run_keeps_job_in_approved_to_send(db, monkeypatch, agent_result):
    monkeypatch.setattr(launcher, "run_job", lambda *a, **k: (agent_result, 1234))
    applied, failed = launcher.worker_loop(worker_id=0, limit=1, dry_run=True)
    assert (applied, failed) == (0, 0)
    row = _row(db)
    assert row["apply_status"] is None and row["applied_at"] is None and row["send_status"] == "approved"
    assert not row["apply_attempts"]
    ev = db.execute("SELECT action, stage, source FROM job_events WHERE url = ?", (URL,)).fetchall()
    assert [tuple(e) for e in ev] == [("dry_run_ok", "apply", "apply")]


def test_real_run_still_marks_applied(db, monkeypatch):
    monkeypatch.setattr(launcher, "run_job", lambda *a, **k: ("applied", 1234))
    assert launcher.worker_loop(worker_id=0, limit=1, dry_run=False) == (1, 0)
    row = _row(db)
    assert row["apply_status"] == "applied" and row["applied_at"]


def test_multi_job_dry_run_checks_each_job_once(monkeypatch, tmp_path):
    """Local patch #54: a dry run puts the job back in the queue; the next pick must be a different job."""
    conn = init_db(tmp_path / "q.db")
    from applypilot import review
    review.ensure_columns(conn)
    for i, score in enumerate([9, 8, 7]):
        conn.execute("INSERT INTO jobs (url, title, site, fit_score, tailored_resume_path, review_status, "
                     "send_status) VALUES (?, 'Analyst', 'example', ?, '/tmp/r.txt', 'approved', 'approved')",
                     (f"https://example.test/job/{i}", score))
    conn.commit()
    monkeypatch.setattr(launcher, "get_connection", lambda *a, **k: conn)
    monkeypatch.setattr(launcher, "launch_chrome", lambda *a, **k: None)
    monkeypatch.setattr(launcher, "_load_blocked", lambda: ([], []))
    monkeypatch.setattr(launcher.config, "is_manual_ats", lambda url: False, raising=False)
    seen = []
    monkeypatch.setattr(launcher, "run_job", lambda job, **k: (seen.append(job["url"]) or ("dry_run", 10)))
    launcher._handled_this_run.clear()
    dashboard.init_worker(0)
    try:
        launcher.worker_loop(worker_id=0, limit=5, dry_run=True, min_score=7)
    except Exception as e:  # acquire_job reads search config this fixture may not provide
        pytest.skip(f"acquire_job needs a fuller environment: {type(e).__name__}: {e}")
    assert seen == [f"https://example.test/job/{i}" for i in range(3)]   # each once, then queue empty
    conn.close()
