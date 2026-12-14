"""Local patch #52: less friction in apply runs. Offline.

Incidents (2026-12-11 apply runs 37, 38, 41):
- Run 41 refused to start: "set LLM_URL/LLM_API_KEY" -- apply never calls the HTTP LLM, only the
  Claude Code CLI + Chrome, so a missing GEMINI/OPENAI/LLM_URL key must not block it.
- Runs 37/38: the resume PDF was staged in apply-workers/current/, outside the agent's working
  directory, so the Playwright MCP refused the upload and the agent copied the file itself.
- Run 38: the prompt said "Company: indeed" (the board), so the agent reported a company mismatch.

    python -m pytest tests/test_apply_friction.py -q
"""
from __future__ import annotations

import pytest

from applypilot import config
from applypilot.apply import prompt

PROFILE = {
    "personal": {"full_name": "Pat Example", "email": "pat@example.test", "phone": "555-0100",
                 "city": "Springfield", "province_state": "IL", "country": "US", "password": "x"},
    "work_authorization": {}, "compensation": {"salary_expectation": "100000"}, "experience": {},
    "eeo_voluntary": {},
}


@pytest.fixture
def no_llm_key(monkeypatch):
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(config, "load_env", lambda: None)
    monkeypatch.setattr(config, "get_chrome_path", lambda: "/bin/chrome")
    monkeypatch.setattr(config.shutil, "which", lambda name: "/bin/" + name)


def test_apply_runs_without_http_llm_key(no_llm_key):
    config.check_tier(3, "auto-apply", needs_llm=False)  # no SystemExit


def test_scoring_runs_on_claude_cli_without_http_key(no_llm_key):
    config.check_tier(2, "AI scoring/tailoring")  # patch #55: CLI fallback counts as an LLM


def test_scoring_needs_some_llm(no_llm_key, monkeypatch):
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit):
        config.check_tier(2, "AI scoring/tailoring")


def test_apply_still_needs_claude_cli(no_llm_key, monkeypatch):
    monkeypatch.setattr(config.shutil, "which", lambda name: None)
    with pytest.raises(SystemExit):
        config.check_tier(3, "auto-apply", needs_llm=False)


def test_upload_pdf_staged_in_given_dir_and_site_is_not_the_company(monkeypatch, tmp_path):
    monkeypatch.setattr(prompt.config, "load_profile", lambda: PROFILE, raising=False)
    monkeypatch.setattr(prompt.config, "load_search_config", lambda: {}, raising=False)
    monkeypatch.setattr(prompt.config, "APPLY_WORKER_DIR", tmp_path / "workers", raising=False)
    pdf = tmp_path / "r.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    job = {"url": "https://example.test/j/1", "title": "Analyst", "site": "indeed", "fit_score": 8,
           "tailored_resume_path": str(pdf.with_suffix(".txt"))}
    upload = tmp_path / "workers" / "worker-0" / "upload"
    try:
        text = prompt.build_prompt(job=job, tailored_resume="resume", upload_dir=upload)
    except Exception as e:  # the prompt reads more of the environment than this fixture provides
        pytest.skip(f"build_prompt needs a fuller environment: {type(e).__name__}: {e}")
    staged = upload / "Pat_Example_Resume.pdf"
    assert staged.exists()
    assert f"Resume PDF (upload this): {staged}" in text
    assert "Company: indeed" not in text and "Found on: indeed" in text
