"""Local patch #44: tailor / judge / cover letters through the Claude Code CLI. Offline.

A fake `claude` script stands in for the real CLI; nothing reaches Anthropic.

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_claude_cli_backend.py -q
"""
from __future__ import annotations

import json
import sqlite3
import sys
import textwrap

import pytest

from applypilot import llm
from applypilot.scoring import cover_letter, tailor

FAKE = textwrap.dedent("""\
    #!{python}
    import json, os, sys
    from pathlib import Path
    log = Path(os.environ["FAKE_CLAUDE_LOG"])
    args = sys.argv[1:]
    sp = args[args.index("--system-prompt-file") + 1] if "--system-prompt-file" in args else None
    calls = json.loads(log.read_text()) if log.exists() else []
    calls.append({{"args": args, "stdin": sys.stdin.read(), "cwd": os.getcwd(),
                  "system": Path(sp).read_text() if sp else None,
                  "env": {{k: os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "CLAUDECODE", "CLAUDE_CONFIG_DIR")}}}})
    log.write_text(json.dumps(calls))
    mode = os.environ.get("FAKE_CLAUDE_MODE", "text").split(",")
    mode = mode[min(len(calls), len(mode)) - 1]
    env = {{"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "duration_ms": 5}}
    if mode == "text":
        env["result"] = "hello"
    elif mode == "structured":
        env["result"] = ""
        env["structured_output"] = {{"verdict": "PASS", "issues": "none"}}
    elif mode == "auth":
        env.update(is_error=True, result="Not logged in · Please run /login")
    elif mode == "quota":
        env.update(is_error=True, result="You've hit your limit · resets 5pm")
    elif mode == "overloaded":
        env.update(is_error=True, result="API Error: Overloaded", api_error_status=529)
    elif mode == "bad":
        env.update(is_error=True, result="Invalid model name")
    elif mode == "garbage":
        print("not json at all"); sys.exit(1)
    print(json.dumps(env))
""")


@pytest.fixture()
def fake_claude(tmp_path, monkeypatch):
    script = tmp_path / "claude"
    script.write_text(FAKE.format(python=sys.executable))
    script.chmod(0o755)
    log = tmp_path / "calls.json"
    monkeypatch.setenv("CLAUDE_CLI_BIN", str(script))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("CLAUDE_CLI_BACKOFF", "0")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-leak")
    monkeypatch.setenv("CLAUDECODE", "1")
    for stage in ("TAILOR", "JUDGE", "COVER"):
        monkeypatch.delenv(f"LLM_BACKEND_{stage}", raising=False)
        monkeypatch.delenv(f"CLAUDE_MODEL_{stage}", raising=False)
    monkeypatch.setattr(llm, "_stage_clients", {})

    def calls() -> list[dict]:
        return json.loads(log.read_text()) if log.exists() else []
    return calls


MSGS = [{"role": "system", "content": "SYS PROMPT"}, {"role": "user", "content": "USER TEXT"}]


def test_default_routing():
    assert llm.stage_backend("tailor") == ("claude-cli", "opus")
    assert llm.stage_backend("judge") == ("claude-cli", "sonnet")
    assert llm.stage_backend("cover") == ("claude-cli", "opus")
    assert llm.stage_backend("score")[0] == "api"


def test_env_override_back_to_api(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND_TAILOR", "api")
    monkeypatch.setenv("CLAUDE_MODEL_JUDGE", "haiku")
    assert llm.stage_backend("tailor")[0] == "api"
    assert llm.stage_backend("judge") == ("claude-cli", "haiku")
    assert "tailor" not in llm.cli_stages()


def test_isolated_invocation(fake_claude):
    client = llm.get_client("tailor")
    assert isinstance(client, llm.ClaudeCLIClient) and client.label == "claude-cli/opus"
    assert client.chat(MSGS) == "hello"
    call = fake_claude()[0]
    a = call["args"]
    assert a[a.index("--model") + 1] == "opus"
    assert a[a.index("--tools") + 1] == "" and a[a.index("--setting-sources") + 1] == ""
    for flag in ("-p", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in a
    assert a[a.index("--output-format") + 1] == "json"
    assert a[a.index("--fallback-model") + 1] == "sonnet"
    assert call["system"] == "SYS PROMPT" and call["stdin"] == "USER TEXT"
    assert "applypilot-claude-" in call["cwd"]
    assert call["env"] == {"ANTHROPIC_API_KEY": None, "CLAUDECODE": None, "CLAUDE_CONFIG_DIR": None}


def test_judge_has_no_fallback_to_itself(fake_claude):
    llm.get_client("judge").chat(MSGS)
    assert "--fallback-model" not in fake_claude()[0]["args"]


def test_structured_output_and_schema_flag(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "structured")
    out = llm.get_client("judge").chat(MSGS, json_schema=tailor.JUDGE_SCHEMA)
    assert json.loads(out) == {"verdict": "PASS", "issues": "none"}
    a = fake_claude()[0]["args"]
    assert json.loads(a[a.index("--json-schema") + 1]) == tailor.JUDGE_SCHEMA
    assert tailor._parse_judge(out) == (True, "none")


def test_schema_can_be_disabled(fake_claude, monkeypatch):
    monkeypatch.setenv("CLAUDE_CLI_JSON_SCHEMA", "0")
    llm.ClaudeCLIClient("opus").chat(MSGS, json_schema={"type": "object"})
    assert "--json-schema" not in fake_claude()[0]["args"]


def test_config_dir_override(fake_claude, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CLI_CONFIG_DIR", str(tmp_path / "cfg"))
    llm.ClaudeCLIClient("opus").chat(MSGS)
    assert fake_claude()[0]["env"]["CLAUDE_CONFIG_DIR"] == str(tmp_path / "cfg")


@pytest.mark.parametrize("mode,exc", [("auth", llm.LLMAuthError), ("quota", llm.LLMQuotaExhausted)])
def test_unavailable_errors_raise_without_retry(fake_claude, monkeypatch, mode, exc):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    with pytest.raises(exc):
        llm.ClaudeCLIClient("opus").chat(MSGS)
    assert len(fake_claude()) == 1


def test_transient_errors_retry(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "overloaded,garbage,text")
    assert llm.ClaudeCLIClient("opus").chat(MSGS) == "hello"
    assert len(fake_claude()) == 3


def test_other_errors_fail_fast(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad")
    with pytest.raises(RuntimeError) as err:
        llm.ClaudeCLIClient("opus").chat(MSGS)
    assert not isinstance(err.value, llm.LLMUnavailable)
    assert len(fake_claude()) == 1


def test_missing_binary_is_unavailable(monkeypatch):
    monkeypatch.setenv("CLAUDE_CLI_BIN", "/nonexistent/claude")
    with pytest.raises(llm.LLMAuthError):
        llm.ClaudeCLIClient("opus").chat(MSGS)


def test_judge_text_format_still_parses():
    assert tailor._parse_judge("VERDICT: FAIL\nISSUES: made up D3") == (False, "made up D3")
    assert tailor._parse_judge('{"verdict": "fail", "issues": "x"}') == (False, "x")


def test_tailor_schema_follows_projects():
    no = tailor._tailor_schema({"resume_facts": {"preserved_projects": []}})
    yes = tailor._tailor_schema({"resume_facts": {"preserved_projects": ["Widget"]}})
    assert "projects" not in no["properties"] and no["additionalProperties"] is False
    assert "projects" in yes["properties"]
    assert set(no["required"]) == {"title", "summary", "skills", "experience", "education"}


# ── batch loops stop on LLMUnavailable without charging attempts ─────────

def _db(urls):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE jobs (url TEXT, tailor_attempts INT, tailored_resume_path TEXT, tailored_at TEXT,"
                 " cover_attempts INT, cover_letter_path TEXT, cover_letter_at TEXT, fit_score INT,"
                 " full_description TEXT, title TEXT, site TEXT)")
    for u in urls:
        conn.execute("INSERT INTO jobs VALUES (?,0,'/t.txt',NULL,0,NULL,NULL,9,'desc','Eng','Acme')", (u,))
    return conn


def _common(monkeypatch, tmp_path, mod):
    resume = tmp_path / "resume.txt"
    resume.write_text("base resume")
    monkeypatch.setattr(mod, "load_profile", lambda: {})
    monkeypatch.setattr(mod, "RESUME_PATH", resume)
    import applypilot.review as review
    monkeypatch.setattr(review, "still_wanted", lambda conn, url: True)
    monkeypatch.setattr(review, "gate_sql", lambda conn: "")


def test_run_tailoring_stops_on_quota(monkeypatch, tmp_path):
    _common(monkeypatch, tmp_path, tailor)
    conn = _db(["u1", "u2", "u3"])
    monkeypatch.setattr(tailor, "get_connection", lambda: conn)
    monkeypatch.setattr(tailor, "TAILORED_DIR", tmp_path / "t")
    monkeypatch.setattr(tailor, "get_jobs_by_stage", lambda **kw: [
        {"url": u, "title": "Eng", "site": "Acme"} for u in ("u1", "u2", "u3")])
    import applypilot.salary as salary
    import applypilot.title_filter as title_filter
    monkeypatch.setattr(title_filter, "rescreen_db", lambda conn: None)
    monkeypatch.setattr(salary, "backfill", lambda conn: None)
    monkeypatch.setattr(salary, "rescreen_wage", lambda conn: None)
    seen = []

    def fake_tailor(resume_text, job, profile, validation_mode="normal"):
        seen.append(job["url"])
        if job["url"] == "u2":
            raise llm.LLMQuotaExhausted("limit")
        return "TAILORED", {"status": "approved", "attempts": 1}
    monkeypatch.setattr(tailor, "tailor_resume", fake_tailor)
    import applypilot.scoring.pdf as pdf
    monkeypatch.setattr(pdf, "convert_to_pdf", lambda p: p)

    out = tailor.run_tailoring()
    assert seen == ["u1", "u2"]
    assert out["approved"] == 1 and out["stopped"] == "limit"
    attempts = dict(conn.execute("SELECT url, tailor_attempts FROM jobs").fetchall())
    assert attempts == {"u1": 1, "u2": 0, "u3": 0}


def test_run_cover_letters_stops_on_auth(monkeypatch, tmp_path):
    _common(monkeypatch, tmp_path, cover_letter)
    conn = _db(["u1", "u2"])
    monkeypatch.setattr(cover_letter, "get_connection", lambda: conn)
    monkeypatch.setattr(cover_letter, "COVER_LETTER_DIR", tmp_path / "c")

    def fake_cl(*a, **kw):
        raise llm.LLMAuthError("not logged in")
    monkeypatch.setattr(cover_letter, "generate_cover_letter", fake_cl)

    out = cover_letter.run_cover_letters()
    assert out["generated"] == 0 and out["errors"] == 0 and out["stopped"] == "not logged in"
    assert [r[0] for r in conn.execute("SELECT cover_attempts FROM jobs")] == [0, 0]
