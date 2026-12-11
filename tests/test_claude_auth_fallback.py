"""Local patch #51: apply falls back to the Claude Code login when the API key fails. Offline.

Incident (2026-12-11): ANTHROPIC_API_KEY was set and out of credit. `claude` printed "Credit balance is too
low" and exited in 3 s; the launcher recorded failed:no_result_line and used one of the job's attempts.

A fake `claude` script stands in for the real CLI; nothing reaches Anthropic.

    python -m pytest tests/test_claude_auth_fallback.py -q
"""
from __future__ import annotations

import json
import os
import stat
import sys
import textwrap

import pytest

from applypilot.apply import dashboard, launcher
from applypilot.database import init_db

URL = "https://example.test/job/1"

FAKE = textwrap.dedent("""\
    #!{python}
    import json, os, sys
    from pathlib import Path
    sys.stdin.read()
    log = Path(os.environ["FAKE_CLAUDE_LOG"])
    calls = json.loads(log.read_text()) if log.exists() else []
    calls.append({{"api_key": os.environ.get("ANTHROPIC_API_KEY"), "auth_token": os.environ.get("ANTHROPIC_AUTH_TOKEN"),
                  "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}})
    log.write_text(json.dumps(calls))
    key_mode = os.environ.get("FAKE_KEY_MODE", "credit")
    login_mode = os.environ.get("FAKE_LOGIN_MODE", "ok")
    mode = key_mode if os.environ.get("ANTHROPIC_API_KEY") else login_mode
    def emit(m):
        print(json.dumps(m), flush=True)
    if mode == "credit":
        emit({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Credit balance is too low"}}]}}}})
        emit({{"type": "result", "is_error": True, "result": "Credit balance is too low", "total_cost_usd": 0}})
    elif mode == "badkey":
        emit({{"type": "result", "is_error": True, "result": "Invalid API key · Fix external API key"}})
    elif mode == "nologin":
        emit({{"type": "result", "is_error": True, "result": "Not logged in · Please run /login"}})
    else:
        emit({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "name": "browser_navigate",
              "input": {{"url": "https://example.test"}}}}]}}}})
        emit({{"type": "assistant", "message": {{"content": [{{"type": "text", "text": "Filled.\\nRESULT:DRY_RUN"}}]}}}})
        emit({{"type": "result", "is_error": False, "result": "", "total_cost_usd": 0.01}})
""")


@pytest.fixture
def fake(monkeypatch, tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "claude"
    exe.write_text(FAKE.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.json"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("APPLYPILOT_CLAUDE_AUTH", raising=False)
    monkeypatch.delenv("CLAUDE_CLI_CONFIG_DIR", raising=False)
    monkeypatch.setattr(launcher.config, "APP_DIR", tmp_path, raising=False)
    monkeypatch.setattr(launcher.config, "LOG_DIR", tmp_path, raising=False)
    monkeypatch.setattr(launcher.prompt_mod, "build_prompt", lambda **k: "PROMPT")
    wdir = tmp_path / "worker"
    wdir.mkdir()
    monkeypatch.setattr(launcher, "reset_worker_dir", lambda wid: wdir)
    launcher._key_failed.clear()
    dashboard.init_worker(0)
    yield lambda: json.loads(log.read_text()) if log.exists() else []
    launcher._key_failed.clear()


JOB = {"url": URL, "title": "Analyst", "site": "example", "fit_score": 8}


def test_credit_error_falls_back_to_login(fake):
    result, _ = launcher.run_job(JOB, port=9222, dry_run=True)
    assert result == "dry_run"
    calls = fake()
    assert [c["api_key"] for c in calls] == ["sk-test-not-real", None]


def test_later_jobs_go_straight_to_login(fake):
    launcher.run_job(JOB, port=9222, dry_run=True)
    launcher.run_job(JOB, port=9222, dry_run=True)
    assert [c["api_key"] for c in fake()] == ["sk-test-not-real", None, None]


def test_rejected_key_falls_back(fake, monkeypatch):
    monkeypatch.setenv("FAKE_KEY_MODE", "badkey")
    assert launcher.run_job(JOB, port=9222, dry_run=True)[0] == "dry_run"


def test_login_also_fails_is_account_error(fake, monkeypatch):
    monkeypatch.setenv("FAKE_LOGIN_MODE", "nologin")
    assert launcher.run_job(JOB, port=9222, dry_run=True)[0] == "account_error:not_logged_in"
    assert len(fake()) == 2


def test_api_key_mode_never_falls_back(fake, monkeypatch):
    monkeypatch.setenv("APPLYPILOT_CLAUDE_AUTH", "api_key")
    assert launcher.run_job(JOB, port=9222, dry_run=True)[0] == "account_error:credit_balance_too_low"
    assert [c["api_key"] for c in fake()] == ["sk-test-not-real"]


def test_login_mode_skips_the_key(fake, monkeypatch):
    monkeypatch.setenv("APPLYPILOT_CLAUDE_AUTH", "login")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-test")
    monkeypatch.setenv("CLAUDE_CLI_CONFIG_DIR", "/tmp/profile-x")
    assert launcher.run_job(JOB, port=9222, dry_run=True)[0] == "dry_run"
    assert fake() == [{"api_key": None, "auth_token": None, "config_dir": "/tmp/profile-x"}]


@pytest.mark.parametrize("text,stats,tools,want", [
    ("Credit balance is too low", {"is_error": True}, 0, "credit_balance_too_low"),
    ("Invalid API key · Fix external API key", {}, 0, "api_key_rejected"),
    ("Not logged in · Please run /login", {"is_error": True}, 0, "not_logged_in"),
    # a session that did work is about the job page, whatever its text says
    ("The page said: credit balance is too low", {"is_error": True}, 3, None),
    ("RESULT:FAILED:login_issue", {}, 0, None),
    ("x" * 600 + " invalid api key", {}, 0, None),
])
def test_account_error(text, stats, tools, want):
    assert launcher.account_error(text, stats, tools) == want


def test_account_error_puts_job_back_and_stops(monkeypatch, tmp_path):
    conn = init_db(tmp_path / "t.db")
    from applypilot import review
    review.ensure_columns(conn)
    conn.execute("INSERT INTO jobs (url, title, site, fit_score, apply_status, apply_attempts) "
                 "VALUES (?, 'Analyst', 'example', 8, 'in_progress', 0)", (URL,))
    conn.commit()
    monkeypatch.setattr(launcher, "get_connection", lambda *a, **k: conn)
    monkeypatch.setattr(launcher, "launch_chrome", lambda *a, **k: None)
    jobs = iter([dict(JOB), dict(JOB, url=URL + "2")])
    monkeypatch.setattr(launcher, "acquire_job", lambda **k: next(jobs, None))
    monkeypatch.setattr(launcher, "run_job", lambda *a, **k: ("account_error:credit_balance_too_low", 3000))
    dashboard.init_worker(0)
    launcher._stop_event.clear()
    try:
        assert launcher.worker_loop(worker_id=0, limit=2, dry_run=True) == (0, 0)
        assert launcher._stop_event.is_set()
    finally:
        launcher._stop_event.clear()
    row = conn.execute("SELECT apply_status, apply_error, apply_attempts FROM jobs WHERE url = ?", (URL,)).fetchone()
    assert tuple(row) == (None, None, 0)
    ev = conn.execute("SELECT action, reason FROM job_events WHERE url = ?", (URL,)).fetchall()
    assert [tuple(e) for e in ev] == [("account_error", "credit_balance_too_low")]
    assert next(jobs, None) is not None  # the second job was never taken
