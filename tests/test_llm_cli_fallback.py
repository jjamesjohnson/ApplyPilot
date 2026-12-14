"""Local patch #55: HTTP LLM stages (scoring, enrichment, smart extract) fall back to the
Claude Code CLI. Offline: the HTTP client and the CLI client are stubs.

    python -m pytest tests/test_llm_cli_fallback.py -q
"""
from __future__ import annotations

import httpx
import pytest

from applypilot import llm
from applypilot.scoring import scorer


class FakeCLI:
    calls: list = []
    mode = "ok"

    def __init__(self, model, stage=""):
        self.model, self.stage = model, stage

    label = "claude-cli/fake"

    def chat(self, messages, **kw):
        FakeCLI.calls.append((self.model, self.stage))
        if FakeCLI.mode == "auth":
            raise llm.LLMAuthError("Not logged in")
        return "**SCORE:** 7\n**KEYWORDS:** python\n**REASONING:** good fit"


def _http_error(status, text=""):
    req = httpx.Request("POST", "https://api.example.test/chat/completions")
    return httpx.HTTPStatusError("err", request=req, response=httpx.Response(status, text=text, request=req))


class FakeHTTP:
    def __init__(self, exc=None):
        self.exc, self.calls, self.label = exc, 0, "api/fake"

    def chat(self, messages, **kw):
        self.calls += 1
        if self.exc:
            raise self.exc
        return "SCORE: 5\nKEYWORDS: x\nREASONING: http"


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(llm, "ClaudeCLIClient", FakeCLI)
    monkeypatch.setattr(llm, "_http_dead", "")
    monkeypatch.setattr(llm, "_fallback_clients", {})
    monkeypatch.setattr(llm, "_instance", None)
    monkeypatch.delenv("LLM_CLI_FALLBACK", raising=False)
    monkeypatch.delenv("LLM_BACKEND_SCORE", raising=False)
    monkeypatch.delenv("CLAUDE_MODEL_SCORE", raising=False)
    FakeCLI.calls, FakeCLI.mode = [], "ok"


def _use_http(monkeypatch, http):
    monkeypatch.setattr(llm, "_http_client", lambda: http)


MSGS = [{"role": "user", "content": "hi"}]


def test_http_ok_does_not_touch_cli(monkeypatch):
    _use_http(monkeypatch, FakeHTTP())
    assert "http" in llm.get_client("score").chat(MSGS)
    assert FakeCLI.calls == []


def test_no_provider_goes_to_cli_and_stays(monkeypatch):
    http = FakeHTTP(RuntimeError("No LLM provider configured. Set GEMINI_API_KEY"))
    _use_http(monkeypatch, http)
    c = llm.get_client("score")
    c.chat(MSGS)
    c.chat(MSGS)
    assert http.calls == 1 and FakeCLI.calls == [("sonnet", "score")] * 2


@pytest.mark.parametrize("exc", [
    _http_error(401), _http_error(402), _http_error(429),
    _http_error(400, "API key not valid. Please pass a valid API key."),
    httpx.ConnectError("refused"),
])
def test_account_errors_switch_whole_run(monkeypatch, exc):
    http = FakeHTTP(exc)
    _use_http(monkeypatch, http)
    llm.get_client("score").chat(MSGS)
    llm.get_client().chat(MSGS)  # enrichment / smart extract share the switch
    assert http.calls == 1 and len(FakeCLI.calls) == 2


def test_one_off_error_falls_back_for_that_request_only(monkeypatch):
    http = FakeHTTP(_http_error(400, "context length exceeded"))
    _use_http(monkeypatch, http)
    c = llm.get_client("score")
    c.chat(MSGS)
    c.chat(MSGS)
    assert http.calls == 2 and len(FakeCLI.calls) == 2


def test_fallback_off_raises(monkeypatch):
    monkeypatch.setenv("LLM_CLI_FALLBACK", "0")
    _use_http(monkeypatch, FakeHTTP(_http_error(401)))
    with pytest.raises(httpx.HTTPStatusError):
        llm.get_client("score").chat(MSGS)


def test_model_override(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODEL_SCORE", "haiku")
    _use_http(monkeypatch, FakeHTTP(_http_error(401)))
    llm.get_client("score").chat(MSGS)
    assert FakeCLI.calls == [("haiku", "score")]


def test_score_job_parses_markdown_cli_reply(monkeypatch):
    _use_http(monkeypatch, FakeHTTP(_http_error(402)))
    monkeypatch.setattr(scorer, "_preferences_block", lambda: "")
    r = scorer.score_job("resume", {"title": "Eng", "site": "x", "full_description": "d"})
    assert r == {"score": 7, "keywords": "python", "reasoning": "good fit"}


def test_score_job_raises_when_cli_unavailable(monkeypatch):
    _use_http(monkeypatch, FakeHTTP(_http_error(402)))
    monkeypatch.setattr(scorer, "_preferences_block", lambda: "")
    FakeCLI.mode = "auth"
    with pytest.raises(llm.LLMUnavailable):
        scorer.score_job("resume", {"title": "Eng", "site": "x", "full_description": "d"})
