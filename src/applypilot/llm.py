"""
Unified LLM client for ApplyPilot.

Auto-detects provider from environment:
  GEMINI_API_KEY  -> Google Gemini (default: gemini-2.0-flash)
  OPENAI_API_KEY  -> OpenAI (default: gpt-4o-mini)
  LLM_URL         -> Local llama.cpp / Ollama compatible endpoint

LLM_MODEL env var overrides the model name for any provider.

Local patch #44: per-stage backends. The tailor, its judge, and cover letters
run through the Claude Code CLI (`claude -p`) by default, so they use the
Claude subscription and a stronger model. Everything else (scoring,
enrichment, smart extract) stays on the HTTP provider above. See
ClaudeCLIClient and get_client(stage) at the bottom of this file.

Local patch #55: the HTTP stages fall back to the Claude Code CLI when no HTTP
provider is configured or it fails (bad key, no credit, rate limit, unreachable).
See FallbackClient.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time

import httpx

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Provider detection
# ---------------------------------------------------------------------------

def _detect_provider() -> tuple[str, str, str]:
    """Return (base_url, model, api_key) based on environment variables.

    Reads env at call time (not module import time) so that load_env() called
    in _bootstrap() is always visible here.
    """
    gemini_key = os.environ.get("GEMINI_API_KEY", "")
    openai_key = os.environ.get("OPENAI_API_KEY", "")
    local_url = os.environ.get("LLM_URL", "")
    model_override = os.environ.get("LLM_MODEL", "")

    if gemini_key and not local_url:
        return (
            "https://generativelanguage.googleapis.com/v1beta/openai",
            model_override or "gemini-2.0-flash",
            gemini_key,
        )

    if openai_key and not local_url:
        return (
            "https://api.openai.com/v1",
            model_override or "gpt-4o-mini",
            openai_key,
        )

    if local_url:
        return (
            local_url.rstrip("/"),
            model_override or "local-model",
            os.environ.get("LLM_API_KEY", ""),
        )

    raise RuntimeError(
        "No LLM provider configured. "
        "Set GEMINI_API_KEY, OPENAI_API_KEY, or LLM_URL in your environment."
    )


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

_MAX_RETRIES = 5
_TIMEOUT = 120  # seconds

# Base wait on first 429/503 (doubles each retry, caps at 60s).
# Gemini free tier is 15 RPM = 4s minimum between requests; 10s gives headroom.
_RATE_LIMIT_BASE_WAIT = 10


_GEMINI_COMPAT_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
_GEMINI_NATIVE_BASE = "https://generativelanguage.googleapis.com/v1beta"


class LLMClient:
    """Thin LLM client supporting OpenAI-compatible and native Gemini endpoints.

    For Gemini keys, starts on the OpenAI-compat layer. On a 403 (which
    happens with preview/experimental models not exposed via compat), it
    automatically switches to the native generateContent API and stays there
    for the lifetime of the process.
    """

    def __init__(self, base_url: str, model: str, api_key: str) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self._client = httpx.Client(timeout=_TIMEOUT)
        # True once we've confirmed the native Gemini API works for this model
        self._use_native_gemini: bool = False
        self._is_gemini: bool = base_url.startswith(_GEMINI_COMPAT_BASE)

    # -- Native Gemini API --------------------------------------------------

    def _chat_native_gemini(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Call the native Gemini generateContent API.

        Used automatically when the OpenAI-compat endpoint returns 403,
        which happens for preview/experimental models not exposed via compat.

        Converts OpenAI-style messages to Gemini's contents/systemInstruction
        format transparently.
        """
        contents: list[dict] = []
        system_parts: list[dict] = []

        for msg in messages:
            role = msg["role"]
            text = msg.get("content", "")
            if role == "system":
                system_parts.append({"text": text})
            elif role == "user":
                contents.append({"role": "user", "parts": [{"text": text}]})
            elif role == "assistant":
                # Gemini uses "model" instead of "assistant"
                contents.append({"role": "model", "parts": [{"text": text}]})

        payload: dict = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            },
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": system_parts}

        url = f"{_GEMINI_NATIVE_BASE}/models/{self.model}:generateContent"
        resp = self._client.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json"},
            params={"key": self.api_key},
        )
        resp.raise_for_status()
        data = resp.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]

    # -- OpenAI-compat API --------------------------------------------------

    def _chat_compat(
        self,
        messages: list[dict],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Call the OpenAI-compatible endpoint."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        resp = self._client.post(
            f"{self.base_url}/chat/completions",
            json=payload,
            headers=headers,
        )

        # 403 on Gemini compat = model not available on compat layer.
        # Raise a specific sentinel so chat() can switch to native API.
        if resp.status_code == 403 and self._is_gemini:
            raise _GeminiCompatForbidden(resp)

        return self._handle_compat_response(resp)

    @staticmethod
    def _handle_compat_response(resp: httpx.Response) -> str:
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]

    # -- public API ---------------------------------------------------------

    @property
    def label(self) -> str:
        return f"api/{self.model}"

    def chat(
        self,
        messages: list[dict],
        temperature: float = 0.0,
        max_tokens: int = 4096,
        json_schema: dict | None = None,  # local patch #44: accepted for parity, ignored here
    ) -> str:
        """Send a chat completion request and return the assistant message text."""
        # Qwen3 optimization: prepend /no_think to skip chain-of-thought
        # reasoning, saving tokens on structured extraction tasks.
        if "qwen" in self.model.lower() and messages:
            first = messages[0]
            if first.get("role") == "user" and not first["content"].startswith("/no_think"):
                messages = [{"role": first["role"], "content": f"/no_think\n{first['content']}"}] + messages[1:]

        for attempt in range(_MAX_RETRIES):
            try:
                # Route to native Gemini if we've already confirmed it's needed
                if self._use_native_gemini:
                    return self._chat_native_gemini(messages, temperature, max_tokens)

                return self._chat_compat(messages, temperature, max_tokens)

            except _GeminiCompatForbidden as exc:
                # Model not available on OpenAI-compat layer — switch to native.
                log.warning(
                    "Gemini compat endpoint returned 403 for model '%s'. "
                    "Switching to native generateContent API. "
                    "(Preview/experimental models are often compat-only on native.)",
                    self.model,
                )
                self._use_native_gemini = True
                # Retry immediately with native — don't count as a rate-limit wait
                try:
                    return self._chat_native_gemini(messages, temperature, max_tokens)
                except httpx.HTTPStatusError as native_exc:
                    raise RuntimeError(
                        f"Both Gemini endpoints failed. Compat: 403 Forbidden. "
                        f"Native: {native_exc.response.status_code} — "
                        f"{native_exc.response.text[:200]}"
                    ) from native_exc

            except httpx.HTTPStatusError as exc:
                resp = exc.response
                if resp.status_code in (429, 503) and attempt < _MAX_RETRIES - 1:
                    # Respect Retry-After header if provided (Gemini sends this).
                    retry_after = (
                        resp.headers.get("Retry-After")
                        or resp.headers.get("X-RateLimit-Reset-Requests")
                    )
                    if retry_after:
                        try:
                            wait = float(retry_after)
                        except (ValueError, TypeError):
                            wait = _RATE_LIMIT_BASE_WAIT * (2 ** attempt)
                    else:
                        wait = min(_RATE_LIMIT_BASE_WAIT * (2 ** attempt), 60)

                    log.warning(
                        "LLM rate limited (HTTP %s). Waiting %ds before retry %d/%d. "
                        "Tip: Gemini free tier = 15 RPM. Consider a paid account "
                        "or switching to a local model.",
                        resp.status_code, wait, attempt + 1, _MAX_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                raise

            except httpx.TimeoutException:
                if attempt < _MAX_RETRIES - 1:
                    wait = min(_RATE_LIMIT_BASE_WAIT * (2 ** attempt), 60)
                    log.warning(
                        "LLM request timed out, retrying in %ds (attempt %d/%d)",
                        wait, attempt + 1, _MAX_RETRIES,
                    )
                    time.sleep(wait)
                    continue
                raise

        raise RuntimeError("LLM request failed after all retries")

    def ask(self, prompt: str, **kwargs) -> str:
        """Convenience: single user prompt -> assistant response."""
        return self.chat([{"role": "user", "content": prompt}], **kwargs)

    def close(self) -> None:
        self._client.close()


class _GeminiCompatForbidden(Exception):
    """Sentinel: Gemini OpenAI-compat returned 403. Switch to native API."""
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        super().__init__(f"Gemini compat 403: {response.text[:200]}")


# ---------------------------------------------------------------------------
# Claude Code CLI backend (local patch #44)
# ---------------------------------------------------------------------------

class LLMUnavailable(RuntimeError):
    """The backend cannot serve any request right now (not logged in, usage limit, CLI missing).

    Batch loops stop on this instead of recording a failed attempt for every
    remaining job, so the jobs are retried on the next run.
    """


class LLMAuthError(LLMUnavailable):
    """Claude Code is not logged in, or the CLI is missing."""


class LLMQuotaExhausted(LLMUnavailable):
    """The Claude subscription usage limit was reached."""


# stage -> (default backend, default model). Override per stage with
# LLM_BACKEND_<STAGE>=api|claude-cli and CLAUDE_MODEL_<STAGE>=<model>.
STAGE_DEFAULTS: dict[str, tuple[str, str]] = {
    "tailor": ("claude-cli", "opus"),
    "judge": ("claude-cli", "sonnet"),
    "cover": ("claude-cli", "opus"),
}

_AUTH_RE = re.compile(r"not logged in|/login|invalid api key|oauth token|authenticat", re.I)
_QUOTA_RE = re.compile(r"usage limit|hit your limit|limit reached|out of extra usage|weekly limit|session limit", re.I)
_TRANSIENT_RE = re.compile(r"overloaded|timed? ?out|internal server error|service unavailable|rate.?limit|connection", re.I)
_TRANSIENT_STATUS = {429, 500, 502, 503, 504, 529}

# Variables that would send the CLI somewhere other than the subscription login,
# or make it think it is nested inside another Claude Code session.
_STRIP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
              "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


class ClaudeCLIClient:
    """Runs one `claude -p` per request, using whatever login Claude Code has.

    Isolation: no tools, no MCP servers, no settings sources (so the user's
    hooks and plugins do not load), an empty temp dir as cwd (no CLAUDE.md),
    no saved session. The system message replaces Claude Code's own system
    prompt. temperature and max_tokens have no CLI equivalent and are ignored.
    """

    def __init__(self, model: str, stage: str = "") -> None:
        self.model = model
        self.stage = stage
        self.bin = os.environ.get("CLAUDE_CLI_BIN", "claude")
        self.timeout = float(os.environ.get("CLAUDE_CLI_TIMEOUT", "300"))
        self.effort = os.environ.get("CLAUDE_CLI_EFFORT", "").strip()
        self.fallback = os.environ.get("CLAUDE_CLI_FALLBACK_MODEL", "sonnet").strip()
        self.config_dir = os.environ.get("CLAUDE_CLI_CONFIG_DIR", "").strip()
        self.use_schema = _env_flag("CLAUDE_CLI_JSON_SCHEMA", True)
        self.retries = int(os.environ.get("CLAUDE_CLI_RETRIES", "3"))
        self.backoff = float(os.environ.get("CLAUDE_CLI_BACKOFF", "15"))

    @property
    def label(self) -> str:
        return f"claude-cli/{self.model}"

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _split(messages: list[dict]) -> tuple[str, str]:
        system = "\n\n".join(m.get("content", "") for m in messages if m.get("role") == "system")
        turns = [m for m in messages if m.get("role") != "system"]
        if len(turns) == 1 and turns[0].get("role") == "user":
            return system, turns[0].get("content", "")
        # Multi-turn: render as a transcript (no current caller does this).
        prompt = "\n\n".join(f"{m.get('role', 'user').upper()}:\n{m.get('content', '')}" for m in turns)
        return system, prompt

    def _command(self, system_file: str | None, json_schema: dict | None) -> list[str]:
        cmd = [self.bin, "-p", "--model", self.model,
               "--tools", "", "--setting-sources", "", "--strict-mcp-config",
               "--no-session-persistence", "--output-format", "json"]
        if system_file:
            cmd += ["--system-prompt-file", system_file]
        if self.fallback and self.fallback != self.model:
            cmd += ["--fallback-model", self.fallback]
        if self.effort:
            cmd += ["--effort", self.effort]
        if json_schema and self.use_schema:
            cmd += ["--json-schema", json.dumps(json_schema, separators=(",", ":"))]
        return cmd

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        for key in _STRIP_ENV:
            env.pop(key, None)
        if self.config_dir:
            env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(self.config_dir)
        return env

    def _run_once(self, system: str, prompt: str, json_schema: dict | None) -> dict:
        if not shutil.which(self.bin):
            raise LLMAuthError(f"Claude Code CLI '{self.bin}' is not on PATH")
        with tempfile.TemporaryDirectory(prefix="applypilot-claude-") as tmp:
            system_file = None
            if system:
                system_file = os.path.join(tmp, "system.txt")
                with open(system_file, "w", encoding="utf-8") as fh:
                    fh.write(system)
            proc = subprocess.run(
                self._command(system_file, json_schema),
                input=prompt, capture_output=True, text=True,
                timeout=self.timeout, cwd=tmp, env=self._env(),
            )
        out = (proc.stdout or "").strip()
        try:
            return json.loads(out[out.find("{"):]) if "{" in out else {}
        except json.JSONDecodeError:
            return {"is_error": True, "result": (proc.stderr or out)[-500:] or f"exit {proc.returncode}",
                    "_unparsed": True}

    # -- public API -----------------------------------------------------------

    def chat(
        self,
        messages: list[dict],
        temperature: float = 0.0,
        max_tokens: int = 4096,
        json_schema: dict | None = None,
    ) -> str:
        """Return the reply text; with json_schema, the structured output as a JSON string."""
        system, prompt = self._split(messages)
        last = ""
        for attempt in range(self.retries + 1):
            try:
                env = self._run_once(system, prompt, json_schema)
            except subprocess.TimeoutExpired:
                last = f"timed out after {self.timeout:.0f}s"
                env = None
            if env is not None:
                if not env:
                    last = "no output from claude"
                elif not env.get("is_error"):
                    log.debug("claude-cli %s/%s: %sms, turns=%s", self.stage, self.model,
                              env.get("duration_ms"), env.get("num_turns"))
                    structured = env.get("structured_output")
                    if structured is not None:
                        return json.dumps(structured)
                    return str(env.get("result") or "")
                else:
                    last = str(env.get("result") or env.get("subtype") or "unknown error")
                    status = env.get("api_error_status")
                    if status in (401, 403) or _AUTH_RE.search(last):
                        raise LLMAuthError(f"Claude Code is not logged in: {last[:200]}")
                    if _QUOTA_RE.search(last):
                        raise LLMQuotaExhausted(f"Claude usage limit: {last[:200]}")
                    transient = status in _TRANSIENT_STATUS or _TRANSIENT_RE.search(last) or env.get("_unparsed")
                    if not transient:
                        raise RuntimeError(f"claude-cli ({self.model}) error: {last[:300]}")
                    if status == 429 and attempt == self.retries:
                        raise LLMQuotaExhausted(f"Claude kept returning 429: {last[:200]}")
            if attempt < self.retries:
                wait = min(self.backoff * (2 ** attempt), 120)
                log.warning("claude-cli %s (%s) failed: %s. Retry %d/%d in %ds.",
                            self.stage, self.model, last[:120], attempt + 1, self.retries, wait)
                time.sleep(wait)
        raise RuntimeError(f"claude-cli ({self.model}) failed after {self.retries + 1} tries: {last[:300]}")

    def ask(self, prompt: str, **kwargs) -> str:
        return self.chat([{"role": "user", "content": prompt}], **kwargs)

    def close(self) -> None:
        pass


def stage_backend(stage: str) -> tuple[str, str]:
    """(backend, model) for a stage. backend is 'claude-cli' or 'api'."""
    default_backend, default_model = STAGE_DEFAULTS.get(stage, ("api", ""))
    backend = os.environ.get(f"LLM_BACKEND_{stage.upper()}", "").strip().lower() or default_backend
    if backend not in ("api", "claude-cli"):
        log.warning("Unknown LLM_BACKEND_%s=%r; using api.", stage.upper(), backend)
        backend = "api"
    model = os.environ.get(f"CLAUDE_MODEL_{stage.upper()}", "").strip() or default_model or "sonnet"
    return backend, model


def cli_stages() -> list[str]:
    """Stages currently routed to the Claude Code CLI."""
    return [s for s in STAGE_DEFAULTS if stage_backend(s)[0] == "claude-cli"]


# ---------------------------------------------------------------------------
# HTTP -> Claude Code CLI fallback (local patch #55)
# ---------------------------------------------------------------------------

_HTTP_KEYS = ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL")
_ACCOUNT_STATUS = {401, 402, 403, 429}
_KEY_TEXT_RE = re.compile(r"api[ _-]?key|credit|quota|billing|permission|unauthori[sz]ed", re.I)

# Set once the HTTP provider has failed with an account-level error (or is not configured),
# so every later call in this process goes straight to the CLI instead of failing first.
_http_dead: str = ""


def http_provider_configured() -> bool:
    return any(os.environ.get(k) for k in _HTTP_KEYS)


def cli_fallback_enabled() -> bool:
    """LLM_CLI_FALLBACK (default on): HTTP stages fall back to the Claude Code CLI."""
    return _env_flag("LLM_CLI_FALLBACK", True)


def cli_available() -> bool:
    return shutil.which(os.environ.get("CLAUDE_CLI_BIN", "claude")) is not None


def llm_available() -> bool:
    """True when some LLM can serve the HTTP stages: a provider key, or the CLI fallback."""
    return http_provider_configured() or (cli_fallback_enabled() and cli_available())


def _account_level(exc: Exception) -> bool:
    """True when the HTTP provider as a whole is unusable (no key, bad key, no credit, rate
    limit after retries, unreachable), not just this one request."""
    if isinstance(exc, httpx.HTTPStatusError):
        resp = exc.response
        return resp.status_code in _ACCOUNT_STATUS or (
            resp.status_code == 400 and bool(_KEY_TEXT_RE.search(resp.text[:500])))
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    if isinstance(exc, RuntimeError):
        msg = str(exc)
        return any(t in msg for t in ("No LLM provider configured", "Both Gemini endpoints failed",
                                      "failed after all retries"))
    return False


class FallbackClient:
    """HTTP provider first; on failure, the same request through the Claude Code CLI.

    An account-level failure (no provider, rejected key, no credit, rate limit, unreachable)
    switches the whole process to the CLI. Any other HTTP failure falls back for that request
    only. CLI errors (not logged in, usage limit) propagate as LLMUnavailable.
    The CLI model is CLAUDE_MODEL_<STAGE>, default sonnet.
    """

    def __init__(self, stage: str = "") -> None:
        self.stage = stage
        self._cli: ClaudeCLIClient | None = None

    def _cli_client(self) -> ClaudeCLIClient:
        model = (os.environ.get(f"CLAUDE_MODEL_{self.stage.upper()}", "").strip() if self.stage else "") \
            or "sonnet"
        if self._cli is None or self._cli.model != model:
            self._cli = ClaudeCLIClient(model, self.stage or "api-fallback")
        return self._cli

    @property
    def label(self) -> str:
        if _http_dead and cli_fallback_enabled():
            return self._cli_client().label
        try:
            return _http_client().label
        except RuntimeError:
            return self._cli_client().label

    def chat(self, messages: list[dict], temperature: float = 0.0, max_tokens: int = 4096,
             json_schema: dict | None = None) -> str:
        global _http_dead
        if not (_http_dead and cli_fallback_enabled()):
            try:
                return _http_client().chat(messages, temperature=temperature, max_tokens=max_tokens)
            except Exception as exc:
                if not cli_fallback_enabled():
                    raise
                if _account_level(exc):
                    _http_dead = str(exc)[:200] or type(exc).__name__
                    log.warning("HTTP LLM unusable (%s); using the Claude Code CLI (%s) for the rest "
                                "of this run.", _http_dead, self._cli_client().model)
                else:
                    log.warning("HTTP LLM request failed (%s); retrying it on the Claude Code CLI.",
                                str(exc)[:200])
        return self._cli_client().chat(messages, temperature=temperature, max_tokens=max_tokens,
                                       json_schema=json_schema)

    def ask(self, prompt: str, **kwargs) -> str:
        return self.chat([{"role": "user", "content": prompt}], **kwargs)

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_instance: LLMClient | None = None
_stage_clients: dict[str, ClaudeCLIClient] = {}
_fallback_clients: dict[str, FallbackClient] = {}


def _http_client() -> LLMClient:
    global _instance
    if _instance is None:
        base_url, model, api_key = _detect_provider()
        log.info("LLM provider: %s  model: %s", base_url, model)
        _instance = LLMClient(base_url, model, api_key)
    return _instance


def get_client(stage: str | None = None) -> LLMClient | ClaudeCLIClient | FallbackClient:
    """Return the client for a stage ('tailor', 'judge', 'cover', 'score', ...).

    Stages routed to 'api' (and calls with no stage) use the shared HTTP singleton, wrapped
    so they fall back to the Claude Code CLI (local patch #55; LLM_CLI_FALLBACK=0 turns it off).
    """
    if stage:
        backend, model = stage_backend(stage)
        if backend == "claude-cli":
            client = _stage_clients.get(stage)
            if client is None or client.model != model:
                log.info("LLM backend for %s: claude-cli  model: %s", stage, model)
                client = _stage_clients[stage] = ClaudeCLIClient(model, stage)
            return client
    if not cli_fallback_enabled():
        return _http_client()
    key = stage or ""
    client = _fallback_clients.get(key)
    if client is None:
        client = _fallback_clients[key] = FallbackClient(key)
    return client
