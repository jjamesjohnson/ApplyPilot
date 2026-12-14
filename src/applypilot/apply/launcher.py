"""Apply orchestration: acquire jobs, spawn Claude Code sessions, track results.

This is the main entry point for the apply pipeline. It pulls jobs from
the database, launches Chrome + Claude Code for each one, parses the
result, and updates the database. Supports parallel workers via --workers.
"""

import atexit
import json
import logging
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rich.console import Console
from rich.live import Live

from applypilot import config
from applypilot import answers as answers_mod  # local patch #46
from applypilot.database import get_connection
from applypilot.apply import chrome, dashboard, prompt as prompt_mod
from applypilot.apply.chrome import (
    launch_chrome, cleanup_worker, kill_all_chrome,
    reset_worker_dir, cleanup_on_exit, _kill_process_tree,
    BASE_CDP_PORT,
)
from applypilot.apply.dashboard import (
    init_worker, update_state, add_event, get_state,
    render_full, get_totals,
)

logger = logging.getLogger(__name__)

# Blocked sites loaded from config/sites.yaml
def _load_blocked():
    from applypilot.config import load_blocked_sites
    return load_blocked_sites()

# How often to poll the DB when the queue is empty (seconds)
POLL_INTERVAL = config.DEFAULTS["poll_interval"]

# Thread-safe shutdown coordination
_stop_event = threading.Event()

# Track active Claude Code processes for skip (Ctrl+C) handling
_claude_procs: dict[int, subprocess.Popen] = {}
_claude_lock = threading.Lock()

# local patch #47: exit hooks are installed by main(), not at import. Registering them at import
# meant ANY process that imported this module (pytest, the web server's mark_job, a quick
# `python -c` check) swept the CDP port on exit and SIGKILLed a running apply job.
_hooks_installed = False


def _cleanup_on_exit() -> None:
    """Atexit handler for an apply run: stop Claude sessions, then Chrome."""
    with _claude_lock:
        procs = list(_claude_procs.values())
        _claude_procs.clear()
    for cproc in procs:
        if cproc.poll() is None:
            _kill_process_tree(cproc.pid)
    cleanup_on_exit()


def _install_process_hooks() -> None:
    """Register exit cleanup + SIGTERM handling. Called from main(); idempotent."""
    global _hooks_installed
    if _hooks_installed:
        return
    atexit.register(_cleanup_on_exit)
    if platform.system() != "Windows" and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    _hooks_installed = True


# ---------------------------------------------------------------------------
# MCP config
# ---------------------------------------------------------------------------

def _make_mcp_config(cdp_port: int) -> dict:
    """Build MCP config dict for a specific CDP port."""
    return {
        "mcpServers": {
            "playwright": {
                "command": "npx",
                "args": [
                    "@playwright/mcp@latest",
                    f"--cdp-endpoint=http://localhost:{cdp_port}",
                    # local patch #42: no --viewport-size; the page uses the real window size
                    # (set in chrome.launch_chrome) so screen and viewport sizes agree.
                ],
            },
            # local patch #41: stdlib IMAP/SMTP server (iCloud by default) replaces the Gmail MCP.
            # Credentials come from the environment / APPLYPILOT_DIR/.env, never from this file.
            "email": {
                "command": sys.executable,
                "args": ["-m", "applypilot.apply.mailserver"],
                "env": {"APPLYPILOT_DIR": str(config.APP_DIR)},
            },
        }
    }


# ---------------------------------------------------------------------------
# Database operations
# ---------------------------------------------------------------------------

def acquire_job(target_url: str | None = None, min_score: int = 7,
                worker_id: int = 0, exclude: set[str] | frozenset[str] = frozenset()) -> dict | None:
    """Atomically acquire the next job to apply to.

    Args:
        target_url: Apply to a specific URL instead of picking from queue.
        min_score: Minimum fit_score threshold.
        worker_id: Worker claiming this job (for tracking).
        exclude: local patch #54: URLs this run already handled. A dry run puts each job back in
            the queue, and the queue order is fixed (fit_score DESC, url), so without this a
            multi-job dry run checked the same top job every time.

    Returns:
        Job dict or None if the queue is empty.
    """
    conn = get_connection()
    from applypilot.salary import ensure_columns as _ensure_salary_cols  # local patch
    _ensure_salary_cols(conn)
    from applypilot.review import gate_sql, send_gate_sql, ensure_columns as _ensure_review_cols  # local patch #33/#35
    _ensure_review_cols(conn)
    review_clause = gate_sql() + send_gate_sql()
    try:
        conn.execute("BEGIN IMMEDIATE")

        if target_url:
            # Local patch (BUGS.md #34): exact match first; the stock code stripped the query
            # string, so any indeed.com/viewjob?jk=... URL matched the FIRST Indeed job.
            sel = """
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path,
                       salary_min, salary_max, salary_period
                FROM jobs
                WHERE {match}
                  AND tailored_resume_path IS NOT NULL
                  AND (apply_status IS NULL OR apply_status != 'in_progress')
                  AND COALESCE(review_status, '') != 'rejected'
                  {send}
                LIMIT 1
            """.replace("{send}", send_gate_sql())
            row = conn.execute(sel.format(match="(url = ? OR application_url = ?)"),
                               (target_url, target_url)).fetchone()
            if not row:
                like = f"%{target_url.rstrip('/')}%"  # keep the query string (it identifies the job)
                row = conn.execute(sel.format(match="(url LIKE ? OR application_url LIKE ?)"),
                                   (like, like)).fetchone()
        else:
            blocked_sites, blocked_patterns = _load_blocked()
            # Local patch: wage floor (searches.yaml min_salary); unknown pay passes
            from applypilot.salary import load_floor
            wage_floor = load_floor()
            # Build parameterized filters to avoid SQL injection
            params: list = [min_score, wage_floor]
            site_clause = ""
            if blocked_sites:
                placeholders = ",".join("?" * len(blocked_sites))
                site_clause = f"AND site NOT IN ({placeholders})"
                params.extend(blocked_sites)
            url_clauses = ""
            if blocked_patterns:
                url_clauses = " ".join(f"AND url NOT LIKE ?" for _ in blocked_patterns)
                params.extend(blocked_patterns)
            if exclude:
                url_clauses += f" AND url NOT IN ({','.join('?' * len(exclude))})"
                params.extend(sorted(exclude))
            row = conn.execute(f"""
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path,
                       salary_min, salary_max, salary_period
                FROM jobs
                WHERE tailored_resume_path IS NOT NULL
                  AND (apply_status IS NULL OR apply_status = 'failed')
                  AND (apply_attempts IS NULL OR apply_attempts < ?)
                  AND fit_score >= ?
                  AND (salary_max IS NULL OR salary_max >= ?)
                  {review_clause}
                  {site_clause}
                  {url_clauses}
                ORDER BY fit_score DESC, url
                LIMIT 1
            """, [config.DEFAULTS["max_apply_attempts"]] + params).fetchone()

        if not row:
            conn.rollback()
            return None

        # Skip manual ATS sites (unsolvable CAPTCHAs)
        from applypilot.config import is_manual_ats
        apply_url = row["application_url"] or row["url"]
        if is_manual_ats(apply_url):
            conn.execute(
                "UPDATE jobs SET apply_status = 'manual', apply_error = 'manual ATS' WHERE url = ?",
                (row["url"],),
            )
            conn.commit()
            logger.info("Skipping manual ATS: %s", row["url"][:80])
            return None

        now = datetime.now(timezone.utc).isoformat()
        conn.execute("""
            UPDATE jobs SET apply_status = 'in_progress',
                           agent_id = ?,
                           last_attempted_at = ?
            WHERE url = ?
        """, (f"worker-{worker_id}", now, row["url"]))
        conn.commit()

        return dict(row)
    except Exception:
        conn.rollback()
        raise


def mark_result(url: str, status: str, error: str | None = None,
                permanent: bool = False, duration_ms: int | None = None,
                task_id: str | None = None) -> None:
    """Update a job's apply status in the database."""
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    if status == "applied":
        conn.execute("""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?
            WHERE url = ?
        """, (now, duration_ms, task_id, url))
    else:
        attempts = 99 if permanent else "COALESCE(apply_attempts, 0) + 1"
        conn.execute(f"""
            UPDATE jobs SET apply_status = ?, apply_error = ?,
                           apply_attempts = {attempts}, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?
            WHERE url = ?
        """, (status, error or "unknown", duration_ms, task_id, url))
    conn.commit()


def record_dry_run(url: str, duration_ms: int | None = None) -> None:
    """local patch #48: log a passed dry run (form filled, not submitted) without changing the job's status."""
    from applypilot.review import log_event
    secs = f"{round(duration_ms / 1000)}s" if duration_ms else None
    log_event(get_connection(), url, "dry_run_ok", stage="apply", reason=secs, source="apply")


def _record_account_error(url: str, reason: str) -> None:
    """local patch #51: log a run stopped by a Claude account problem (credit, key, login) without
    changing the job's status or attempts, so the dashboard can say why nothing was tried."""
    from applypilot.review import log_event
    log_event(get_connection(), url, "account_error", stage="apply", reason=reason, source="apply")


# local patch #54: URLs this apply run has already picked up (shared by all workers; reset in main()).
_handled_this_run: set[str] = set()
_handled_lock = threading.Lock()

STALE_LOCK_MINUTES_DEFAULT = 120


def release_stale_locks(max_age_minutes: float | None = None) -> list[str]:
    """Local patch #53: give back jobs left 'in_progress' by a run that ended without unlocking.

    A run that is stopped hard (SIGKILL, a crash, the machine sleeping or shutting down) never
    reaches its release_lock / mark_result, so the job stays 'in_progress' and every later run --
    including apply --url -- skips it for good. A claim older than any real job (default 2 hours,
    APPLYPILOT_STALE_LOCK_MINUTES) cannot belong to a live session, so release it. No attempt is
    counted: the session never finished. Returns the released URLs.
    """
    if max_age_minutes is None:
        try:
            max_age_minutes = float(os.environ.get("APPLYPILOT_STALE_LOCK_MINUTES", STALE_LOCK_MINUTES_DEFAULT))
        except ValueError:
            max_age_minutes = STALE_LOCK_MINUTES_DEFAULT
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
    conn = get_connection()
    rows = conn.execute(
        "SELECT url, title FROM jobs WHERE apply_status = 'in_progress' "
        "AND (last_attempted_at IS NULL OR last_attempted_at < ?)", (cutoff,)).fetchall()
    for r in rows:
        conn.execute("UPDATE jobs SET apply_status = NULL, agent_id = NULL "
                     "WHERE url = ? AND apply_status = 'in_progress'", (r[0],))
        logger.info("Released stale in_progress lock: %s (%s)", r[1], r[0][:80])
    conn.commit()
    return [r[0] for r in rows]


def release_lock(url: str) -> None:
    """Release the in_progress lock without changing status."""
    conn = get_connection()
    conn.execute(
        "UPDATE jobs SET apply_status = NULL, agent_id = NULL WHERE url = ? AND apply_status = 'in_progress'",
        (url,),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Utility modes (--gen, --mark-applied, --mark-failed, --reset-failed)
# ---------------------------------------------------------------------------

def gen_prompt(target_url: str, min_score: int = 7,
               model: str = "sonnet", worker_id: int = 0) -> Path | None:
    """Generate a prompt file and print the Claude CLI command for manual debugging.

    Returns:
        Path to the generated prompt file, or None if no job found.
    """
    job = acquire_job(target_url=target_url, min_score=min_score, worker_id=worker_id)
    if not job:
        return None

    # Read resume text
    resume_path = job.get("tailored_resume_path")
    txt_path = Path(resume_path).with_suffix(".txt") if resume_path else None
    resume_text = ""
    if txt_path and txt_path.exists():
        resume_text = txt_path.read_text(encoding="utf-8")

    prompt = prompt_mod.build_prompt(job=job, tailored_resume=resume_text)

    # Release the lock so the job stays available
    release_lock(job["url"])

    # Write prompt file
    config.ensure_dirs()
    site_slug = (job.get("site") or "unknown")[:20].replace(" ", "_")
    prompt_file = config.LOG_DIR / f"prompt_{site_slug}_{job['title'][:30].replace(' ', '_')}.txt"
    prompt_file.write_text(prompt, encoding="utf-8")

    # Write MCP config for reference
    port = BASE_CDP_PORT + worker_id
    mcp_path = config.APP_DIR / f".mcp-apply-{worker_id}.json"
    mcp_path.write_text(json.dumps(_make_mcp_config(port)), encoding="utf-8")

    return prompt_file


def mark_job(url: str, status: str, reason: str | None = None) -> None:
    """Manually mark a job's apply status in the database.

    Args:
        url: Job URL to mark.
        status: Either 'applied' or 'failed'.
        reason: Failure reason (only for status='failed').
    """
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    if status == "applied":
        conn.execute("""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL
            WHERE url = ?
        """, (now, url))
    else:
        conn.execute("""
            UPDATE jobs SET apply_status = 'failed', apply_error = ?,
                           apply_attempts = 99, agent_id = NULL
            WHERE url = ?
        """, (reason or "manual", url))
    conn.commit()


def reset_failed() -> int:
    """Reset all failed jobs so they can be retried.

    Returns:
        Number of jobs reset.
    """
    conn = get_connection()
    cursor = conn.execute("""
        UPDATE jobs SET apply_status = NULL, apply_error = NULL,
                       apply_attempts = 0, agent_id = NULL
        WHERE apply_status = 'failed'
          OR (apply_status IS NOT NULL AND apply_status != 'applied'
              AND apply_status != 'in_progress')
    """)
    conn.commit()
    return cursor.rowcount



# ---------------------------------------------------------------------------
# Claude session + auth fallback (local patch #51)
# ---------------------------------------------------------------------------

# Set once the API key has failed with a credit/auth error in this run, so later jobs go
# straight to the login instead of each spending a failed session first.
_key_failed = threading.Event()

_CREDIT_RE = re.compile(r"credit balance is too low", re.I)
_KEY_AUTH_RE = re.compile(
    r"invalid api key|invalid x-api-key|authentication_error|api key.{0,40}(?:disabled|revoked|expired)", re.I)
_LOGIN_RE = re.compile(r"not logged in|please run /login|oauth token has expired", re.I)


def _auth_setting() -> str:
    """APPLYPILOT_CLAUDE_AUTH: auto (API key, then the login on credit/auth errors; default),
    login (never use the key), api_key (never fall back)."""
    raw = os.environ.get("APPLYPILOT_CLAUDE_AUTH", "auto").strip().lower()
    return raw if raw in ("auto", "login", "api_key") else "auto"


def _auth_mode(env: dict) -> str:
    """'api_key' or 'login' for the next session."""
    has_key = bool(env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN"))
    setting = _auth_setting()
    if not has_key or setting == "login":
        return "login"
    if setting == "auto" and _key_failed.is_set():
        return "login"
    return "api_key"


def _login_env(env: dict) -> dict:
    """The env without the variables that outrank the Claude Code login (the same list the
    tailoring CLI backend strips, patch #44). CLAUDE_CLI_CONFIG_DIR picks a login profile."""
    from applypilot.llm import _STRIP_ENV
    out = {k: v for k, v in env.items() if k not in _STRIP_ENV}
    cfg = os.environ.get("CLAUDE_CLI_CONFIG_DIR", "").strip()
    if cfg:
        out["CLAUDE_CONFIG_DIR"] = os.path.expanduser(cfg)
    return out


def account_error(output: str, stats: dict, tool_uses: int) -> str | None:
    """'credit_balance_too_low' / 'api_key_rejected' / 'not_logged_in' when the session ended on an
    account problem before doing any work, else None. A session that used tools did real work, and
    the same words in its text would be about the job page, not the account."""
    if tool_uses:
        return None
    text = output or ""
    if not (stats.get("is_error") or len(text) < 500):
        return None
    if _CREDIT_RE.search(text):
        return "credit_balance_too_low"
    if _KEY_AUTH_RE.search(text):
        return "api_key_rejected"
    if _LOGIN_RE.search(text):
        return "not_logged_in"
    return None


def _run_session(cmd: list[str], env: dict, agent_prompt: str, worker_id: int,
                 worker_dir: Path, worker_log: Path, log_header: str
                 ) -> tuple[int | None, list[str], dict, int]:
    """Run one `claude -p` session to the end. Returns (returncode, text_parts, stats, tool_uses)."""
    stats: dict = {}
    text_parts: list[str] = []
    tool_uses = 0
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(worker_dir),
        # local patch #47: own process group, so killing this session's tree (skip, timeout,
        # error) stops Claude + its Playwright MCP without also stopping this runner.
        start_new_session=platform.system() != "Windows",
    )
    try:
        with _claude_lock:
            _claude_procs[worker_id] = proc

        proc.stdin.write(agent_prompt)
        proc.stdin.close()

        with open(worker_log, "a", encoding="utf-8") as lf:
            lf.write(log_header)

            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                    msg_type = msg.get("type")
                    if msg_type == "assistant":
                        for block in msg.get("message", {}).get("content", []):
                            bt = block.get("type")
                            if bt == "text":
                                text_parts.append(block["text"])
                                lf.write(block["text"] + "\n")
                            elif bt == "tool_use":
                                name = (
                                    block.get("name", "")
                                    .replace("mcp__playwright__", "")
                                    .replace("mcp__email__", "email:")
                                )
                                inp = block.get("input", {})
                                if "url" in inp:
                                    desc = f"{name} {inp['url'][:60]}"
                                elif "ref" in inp:
                                    desc = f"{name} {inp.get('element', inp.get('text', ''))}"[:50]
                                elif "fields" in inp:
                                    desc = f"{name} ({len(inp['fields'])} fields)"
                                elif "paths" in inp:
                                    desc = f"{name} upload"
                                else:
                                    desc = name

                                lf.write(f"  >> {desc}\n")
                                tool_uses += 1
                                ws = get_state(worker_id)
                                cur_actions = ws.actions if ws else 0
                                update_state(worker_id,
                                             actions=cur_actions + 1,
                                             last_action=desc[:35])
                    elif msg_type == "result":
                        stats = {
                            "input_tokens": msg.get("usage", {}).get("input_tokens", 0),
                            "output_tokens": msg.get("usage", {}).get("output_tokens", 0),
                            "cache_read": msg.get("usage", {}).get("cache_read_input_tokens", 0),
                            "cache_create": msg.get("usage", {}).get("cache_creation_input_tokens", 0),
                            "cost_usd": msg.get("total_cost_usd", 0),
                            "turns": msg.get("num_turns", 0),
                            "is_error": bool(msg.get("is_error")),
                        }
                        text_parts.append(msg.get("result", ""))
                except json.JSONDecodeError:
                    text_parts.append(line)
                    lf.write(line + "\n")

        proc.wait(timeout=300)
        return proc.returncode, text_parts, stats, tool_uses
    finally:
        with _claude_lock:
            _claude_procs.pop(worker_id, None)
        if proc.poll() is None:
            _kill_process_tree(proc.pid)

# ---------------------------------------------------------------------------
# Per-job execution
# ---------------------------------------------------------------------------

def run_job(job: dict, port: int, worker_id: int = 0,
            model: str = "sonnet", dry_run: bool = False,
            headless: bool = False) -> tuple[str, int]:
    """Spawn a Claude Code session for one job application.

    Returns:
        Tuple of (status_string, duration_ms). Status is one of:
        'applied', 'expired', 'captcha', 'login_issue',
        'failed:reason', or 'skipped'.
    """
    # Read tailored resume text
    resume_path = job.get("tailored_resume_path")
    txt_path = Path(resume_path).with_suffix(".txt") if resume_path else None
    resume_text = ""
    if txt_path and txt_path.exists():
        resume_text = txt_path.read_text(encoding="utf-8")

    # local patch #52: reset the worker dir first and stage the upload PDFs inside it -- the
    # Playwright MCP only uploads files under the agent's working directory.
    worker_dir = reset_worker_dir(worker_id)

    # Build the prompt
    agent_prompt = prompt_mod.build_prompt(
        job=job,
        tailored_resume=resume_text,
        dry_run=dry_run,
        interactive=not headless,  # local patch #42: a person can clear challenges in the window
        upload_dir=worker_dir / "upload",
    )

    # Write per-worker MCP config
    mcp_config_path = config.APP_DIR / f".mcp-apply-{worker_id}.json"
    mcp_config_path.write_text(json.dumps(_make_mcp_config(port)), encoding="utf-8")

    # Build claude command
    cmd = [
        "claude",
        "--model", model,
        "-p",
        "--mcp-config", str(mcp_config_path),
        "--permission-mode", "bypassPermissions",
        "--no-session-persistence",
        "--output-format", "stream-json",
        "--verbose", "-",
    ]

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)

    update_state(worker_id, status="applying", job_title=job["title"],
                 company=job.get("site", ""), score=job.get("fit_score", 0),
                 start_time=time.time(), actions=0, last_action="starting")
    add_event(f"[W{worker_id}] Starting: {job['title'][:40]} @ {job.get('site', '')}")

    worker_log = config.LOG_DIR / f"worker-{worker_id}.log"
    ts_header = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_header = (
        f"\n{'=' * 60}\n"
        f"[{ts_header}] {job['title']} @ {job.get('site', '')}\n"
        f"URL: {job.get('application_url') or job['url']}\n"
        f"Score: {job.get('fit_score', 'N/A')}/10\n"
        f"{'=' * 60}\n"
    )

    start = time.time()
    stats: dict = {}

    try:
        # local patch #51: run on the API key first; if the key is out of credit or rejected,
        # rerun the same job on the Claude Code login (claude.ai subscription).
        while True:
            use_login = _auth_mode(env) == "login"
            sess_env = _login_env(env) if use_login else env
            returncode, text_parts, stats, tool_uses = _run_session(
                cmd, sess_env, agent_prompt, worker_id, worker_dir, worker_log,
                log_header + ("(auth: claude.ai login)\n" if use_login else ""),
            )
            if returncode and returncode < 0:
                return "skipped", int((time.time() - start) * 1000)

            acct = account_error("\n".join(text_parts), stats, tool_uses)
            if acct and not use_login and _auth_setting() == "auto":
                _key_failed.set()
                add_event(f"[W{worker_id}] API key: {acct.replace('_', ' ')} -> using claude.ai login")
                update_state(worker_id, last_action="retrying on claude.ai login", actions=0)
                logger.warning("ANTHROPIC_API_KEY failed (%s); falling back to the Claude Code login", acct)
                continue
            break

        output = "\n".join(text_parts)
        elapsed = int(time.time() - start)
        duration_ms = int((time.time() - start) * 1000)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        job_log = config.LOG_DIR / f"claude_{ts}_w{worker_id}_{job.get('site', 'unknown')[:20]}.txt"
        job_log.write_text(output, encoding="utf-8")

        if stats:
            cost = stats.get("cost_usd", 0)
            ws = get_state(worker_id)
            prev_cost = ws.total_cost if ws else 0.0
            update_state(worker_id, total_cost=prev_cost + cost)

        def _clean_reason(s: str) -> str:
            return re.sub(r'[*`"]+$', '', s).strip()

        acct = account_error(output, stats, tool_uses)  # local patch #51
        if acct:
            which = "claude.ai login" if use_login else "API key"
            add_event(f"[W{worker_id}] CLAUDE ACCOUNT ({which}): {acct.replace('_', ' ')}")
            update_state(worker_id, status="failed", last_action=f"account: {acct[:25]}")
            return f"account_error:{acct}", duration_ms

        code, detail = parse_result(output)  # local patch #48

        # local patch #48: a dry run never counts as applied, whatever the agent wrote.
        if dry_run and code in ("DRY_RUN", "APPLIED"):
            add_event(f"[W{worker_id}] DRY RUN OK ({elapsed}s): {job['title'][:30]}")
            update_state(worker_id, status="dry_run", last_action=f"DRY RUN OK ({elapsed}s)")
            return "dry_run", duration_ms
        if not dry_run and code == "DRY_RUN":
            add_event(f"[W{worker_id}] DRY_RUN result in a real run ({elapsed}s)")
            update_state(worker_id, status="failed", last_action="dry_run result in real run")
            return "failed:dry_run_result_in_real_run", duration_ms

        # local patch #46: required questions the profile/saved answers do not cover -> park the job
        questions = answers_mod.parse_needs_input(output) if code == "NEEDS_INPUT" else None
        if questions is not None:
            if questions:
                conn = get_connection()
                answers_mod.record_questions(conn, job["url"], questions)
                add_event(f"[W{worker_id}] NEEDS INPUT ({elapsed}s): {len(questions)} question(s)")
                update_state(worker_id, status="needs_input",
                             last_action=f"NEEDS INPUT: {len(questions)} q ({elapsed}s)")
                return f"needs_input:{len(questions)}", duration_ms
            add_event(f"[W{worker_id}] NEEDS INPUT without readable questions ({elapsed}s)")
            update_state(worker_id, status="failed", last_action="needs_input: no questions")
            return "failed:needs_input_unparsed", duration_ms

        if code in ("APPLIED", "EXPIRED", "CAPTCHA", "LOGIN_ISSUE"):
            add_event(f"[W{worker_id}] {code} ({elapsed}s): {job['title'][:30]}")
            update_state(worker_id, status=code.lower(), last_action=f"{code} ({elapsed}s)")
            return code.lower(), duration_ms

        if code == "FAILED":
            reason = _clean_reason(detail) if detail else "unknown"
            if reason in {"captcha", "expired", "login_issue"}:
                add_event(f"[W{worker_id}] {reason.upper()} ({elapsed}s): {job['title'][:30]}")
                update_state(worker_id, status=reason, last_action=f"{reason.upper()} ({elapsed}s)")
                return reason, duration_ms
            add_event(f"[W{worker_id}] FAILED ({elapsed}s): {reason[:30]}")
            update_state(worker_id, status="failed", last_action=f"FAILED: {reason[:25]}")
            return f"failed:{reason}", duration_ms

        if code:
            add_event(f"[W{worker_id}] UNKNOWN RESULT {code} ({elapsed}s)")
            update_state(worker_id, status="failed", last_action=f"unknown result {code[:20]}")
            return f"failed:unknown_result_{code.lower()}", duration_ms

        add_event(f"[W{worker_id}] NO RESULT ({elapsed}s)")
        update_state(worker_id, status="failed", last_action=f"no result ({elapsed}s)")
        return "failed:no_result_line", duration_ms

    except subprocess.TimeoutExpired:
        duration_ms = int((time.time() - start) * 1000)
        elapsed = int(time.time() - start)
        add_event(f"[W{worker_id}] TIMEOUT ({elapsed}s)")
        update_state(worker_id, status="failed", last_action=f"TIMEOUT ({elapsed}s)")
        return "failed:timeout", duration_ms
    except Exception as e:
        duration_ms = int((time.time() - start) * 1000)
        add_event(f"[W{worker_id}] ERROR: {str(e)[:40]}")
        update_state(worker_id, status="failed", last_action=f"ERROR: {str(e)[:25]}")
        return f"failed:{str(e)[:100]}", duration_ms


# local patch #48: the result is the LAST line that starts with RESULT:<CODE> (markdown bullets/bold allowed).
# A plain substring test matched sentences such as "I'm not emitting RESULT:APPLIED" and recorded a
# dry run as applied.
_RESULT_LINE = re.compile(r"^[\s>*_`#-]*RESULT:([A-Z_]+)(?::\s*([^\s*`\"]+))?", re.MULTILINE)


def parse_result(output: str) -> tuple[str | None, str | None]:
    """(CODE, detail) from the agent's final RESULT line, or (None, None) when there is none."""
    matches = list(_RESULT_LINE.finditer(output or ""))
    if not matches:
        return None, None
    m = matches[-1]
    return m[1], (m[2] or None)


# ---------------------------------------------------------------------------
# Permanent failure classification
# ---------------------------------------------------------------------------

PERMANENT_FAILURES: set[str] = {
    "expired", "captcha", "login_issue",
    "not_eligible_location", "not_eligible_salary",
    "already_applied", "account_required",
    "not_a_job_application", "unsafe_permissions",
    "unsafe_verification", "sso_required",
    "site_blocked", "cloudflare_blocked", "blocked_by_cloudflare",
}

PERMANENT_PREFIXES: tuple[str, ...] = ("site_blocked", "cloudflare", "blocked_by")


def _is_permanent_failure(result: str) -> bool:
    """Determine if a failure should never be retried."""
    reason = result.split(":", 1)[-1] if ":" in result else result
    return (
        result in PERMANENT_FAILURES
        or reason in PERMANENT_FAILURES
        or any(reason.startswith(p) for p in PERMANENT_PREFIXES)
    )


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------

def worker_loop(worker_id: int = 0, limit: int = 1,
                target_url: str | None = None,
                min_score: int = 7, headless: bool = False,
                model: str = "sonnet", dry_run: bool = False) -> tuple[int, int]:
    """Run jobs sequentially until limit is reached or queue is empty.

    Args:
        worker_id: Numeric worker identifier.
        limit: Max jobs to process (0 = continuous).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome headless.
        model: Claude model name.
        dry_run: Don't click Submit.

    Returns:
        Tuple of (applied_count, failed_count).
    """
    applied = 0
    failed = 0
    continuous = limit == 0
    jobs_done = 0
    empty_polls = 0
    port = BASE_CDP_PORT + worker_id

    while not _stop_event.is_set():
        if not continuous and jobs_done >= limit:
            break

        update_state(worker_id, status="idle", job_title="", company="",
                     last_action="waiting for job", actions=0)

        with _handled_lock:
            handled = frozenset(_handled_this_run)
        job = acquire_job(target_url=target_url, min_score=min_score,
                          worker_id=worker_id, exclude=handled)
        if not job:
            if not continuous:
                add_event(f"[W{worker_id}] Queue empty")
                update_state(worker_id, status="done", last_action="queue empty")
                break
            empty_polls += 1
            update_state(worker_id, status="idle",
                         last_action=f"polling ({empty_polls})")
            if empty_polls == 1:
                add_event(f"[W{worker_id}] Queue empty, polling every {POLL_INTERVAL}s...")
            # Use Event.wait for interruptible sleep
            if _stop_event.wait(timeout=POLL_INTERVAL):
                break  # Stop was requested during wait
            continue

        empty_polls = 0
        with _handled_lock:  # local patch #54
            _handled_this_run.add(job["url"])

        chrome_proc = None
        try:
            add_event(f"[W{worker_id}] Launching Chrome...")
            chrome_proc = launch_chrome(worker_id, port=port, headless=headless)

            result, duration_ms = run_job(job, port=port, worker_id=worker_id,
                                            model=model, dry_run=dry_run, headless=headless)

            if result == "skipped":
                release_lock(job["url"])
                add_event(f"[W{worker_id}] Skipped: {job['title'][:30]}")
                continue
            elif result.startswith("account_error:"):  # local patch #51
                # Not the job's fault: put it back without using an attempt, and stop the run,
                # since every other job would hit the same account problem.
                release_lock(job["url"])
                _record_account_error(job["url"], result.split(":", 1)[1])
                add_event(f"[W{worker_id}] Stopping: Claude account problem, job put back in the queue")
                update_state(worker_id, status="done", last_action=result[:35])
                _stop_event.set()
                break
            elif result.startswith("needs_input:"):  # local patch #46
                n_q = int(result.split(":", 1)[1] or 0)
                answers_mod.park_job(get_connection(), job["url"], n_q, duration_ms=duration_ms)
                failed += 1
                update_state(worker_id, jobs_failed=failed, jobs_done=applied + failed)
            elif result == "dry_run" or (dry_run and result == "applied"):  # local patch #48
                # Not sent: the job stays in Approved to send. The check is kept in job_events.
                release_lock(job["url"])
                record_dry_run(job["url"], duration_ms)
                update_state(worker_id, jobs_done=applied + failed)
            elif result == "applied":
                mark_result(job["url"], "applied", duration_ms=duration_ms)
                applied += 1
                update_state(worker_id, jobs_applied=applied,
                             jobs_done=applied + failed)
            else:
                reason = result.split(":", 1)[-1] if ":" in result else result
                mark_result(job["url"], "failed", reason,
                            permanent=_is_permanent_failure(result),
                            duration_ms=duration_ms)
                failed += 1
                update_state(worker_id, jobs_failed=failed,
                             jobs_done=applied + failed)

        except KeyboardInterrupt:
            release_lock(job["url"])
            if _stop_event.is_set():
                break
            add_event(f"[W{worker_id}] Job skipped (Ctrl+C)")
            continue
        except Exception as e:
            logger.exception("Worker %d launcher error", worker_id)
            add_event(f"[W{worker_id}] Launcher error: {str(e)[:40]}")
            release_lock(job["url"])
            failed += 1
            update_state(worker_id, jobs_failed=failed)
        finally:
            if chrome_proc:
                cleanup_worker(worker_id, chrome_proc)

        jobs_done += 1
        if target_url:
            break

    update_state(worker_id, status="done", last_action="finished")
    return applied, failed


# ---------------------------------------------------------------------------
# Main entry point (called from cli.py)
# ---------------------------------------------------------------------------

def main(limit: int = 1, target_url: str | None = None,
         min_score: int = 7, headless: bool = False, model: str = "sonnet",
         dry_run: bool = False, continuous: bool = False,
         poll_interval: int = 60, workers: int = 1) -> None:
    """Launch the apply pipeline.

    Args:
        limit: Max jobs to apply to (0 or with continuous=True means run forever).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome in headless mode.
        model: Claude model name.
        dry_run: Don't click Submit.
        continuous: Run forever, polling for new jobs.
        poll_interval: Seconds between DB polls when queue is empty.
        workers: Number of parallel workers (default 1).
    """
    global POLL_INTERVAL
    POLL_INTERVAL = poll_interval
    _stop_event.clear()
    _install_process_hooks()  # local patch #47

    config.ensure_dirs()
    console = Console()

    with _handled_lock:  # local patch #54
        _handled_this_run.clear()

    # local patch #53: jobs a hard-stopped run left 'in_progress' go back to the queue.
    released = release_stale_locks()
    if released:
        console.print(f"[yellow]Released {len(released)} job(s) left in progress by an earlier run "
                      "that was stopped.[/yellow]")

    if continuous:
        effective_limit = 0
        mode_label = "continuous"
    else:
        effective_limit = limit
        mode_label = f"{limit} jobs"

    # Initialize dashboard for all workers
    for i in range(workers):
        init_worker(i)

    worker_label = f"{workers} worker{'s' if workers > 1 else ''}"
    console.print(f"Launching apply pipeline ({mode_label}, {worker_label}, poll every {POLL_INTERVAL}s)...")
    console.print("[dim]Ctrl+C = skip current job(s) | Ctrl+C x2 = stop[/dim]")

    # Double Ctrl+C handler
    _ctrl_c_count = 0

    def _sigint_handler(sig, frame):
        nonlocal _ctrl_c_count
        _ctrl_c_count += 1
        if _ctrl_c_count == 1:
            console.print("\n[yellow]Skipping current job(s)... (Ctrl+C again to STOP)[/yellow]")
            # Kill all active Claude processes to skip current jobs
            with _claude_lock:
                for wid, cproc in list(_claude_procs.items()):
                    if cproc.poll() is None:
                        _kill_process_tree(cproc.pid)
        else:
            console.print("\n[red bold]STOPPING[/red bold]")
            _stop_event.set()
            with _claude_lock:
                for wid, cproc in list(_claude_procs.items()):
                    if cproc.poll() is None:
                        _kill_process_tree(cproc.pid)
            kill_all_chrome()
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _sigint_handler)

    try:
        with Live(render_full(), console=console, refresh_per_second=2) as live:
            # Daemon thread for display refresh only (no business logic)
            _dashboard_running = True

            def _refresh():
                while _dashboard_running:
                    live.update(render_full())
                    time.sleep(0.5)

            refresh_thread = threading.Thread(target=_refresh, daemon=True)
            refresh_thread.start()

            if workers == 1:
                # Single worker — run directly in main thread
                total_applied, total_failed = worker_loop(
                    worker_id=0,
                    limit=effective_limit,
                    target_url=target_url,
                    min_score=min_score,
                    headless=headless,
                    model=model,
                    dry_run=dry_run,
                )
            else:
                # Multi-worker — distribute limit across workers
                if effective_limit:
                    base = effective_limit // workers
                    extra = effective_limit % workers
                    limits = [base + (1 if i < extra else 0)
                              for i in range(workers)]
                else:
                    limits = [0] * workers  # continuous mode

                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="apply-worker") as executor:
                    futures = {
                        executor.submit(
                            worker_loop,
                            worker_id=i,
                            limit=limits[i],
                            target_url=target_url,
                            min_score=min_score,
                            headless=headless,
                            model=model,
                            dry_run=dry_run,
                        ): i
                        for i in range(workers)
                    }

                    results: list[tuple[int, int]] = []
                    for future in as_completed(futures):
                        wid = futures[future]
                        try:
                            results.append(future.result())
                        except Exception:
                            logger.exception("Worker %d crashed", wid)
                            results.append((0, 0))

                total_applied = sum(r[0] for r in results)
                total_failed = sum(r[1] for r in results)

            _dashboard_running = False
            refresh_thread.join(timeout=2)
            live.update(render_full())

        totals = get_totals()
        console.print(
            f"\n[bold]Done: {total_applied} applied, {total_failed} failed "
            f"(${totals['cost']:.3f})[/bold]"
        )
        console.print(f"Logs: {config.LOG_DIR}")

    except KeyboardInterrupt:
        pass
    finally:
        _stop_event.set()
        kill_all_chrome()
