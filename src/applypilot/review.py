"""Manual approval gates (local patch -- not part of upstream applypilot 0.3.0, BUGS.md #33, #35).

Columns on ``jobs``:
  review_status   NULL | 'approved' | 'rejected'   review gate (score -> tailor) and the global reject flag
  reviewed_at     when review_status last changed
  rejected_stage  phase the job was rejected at (discover, enrich, score, review, tailor, cover, send, apply)
  reject_reason   free text / quick-pick reason
  send_status     NULL | 'approved'                 send gate (pdf -> apply)
  send_reviewed_at

Table ``job_events`` keeps every decision with the previous values, so any decision can be undone.

Rules:
  * A rejected job is skipped by EVERY phase (enrich, score, tailor, cover, apply), gate on or off.
  * searches.yaml ``require_approval: true``      -> tailor/cover/apply only take review-approved jobs.
  * searches.yaml ``require_send_approval: true`` -> apply only takes send-approved jobs (incl. --url).
``applypilot review`` walks un-reviewed jobs one at a time (single keypress decisions);
``applypilot-web`` (applypilot_web package) is the browser front end for the same decisions.
"""
from __future__ import annotations

import json
import re
import textwrap
import webbrowser
from datetime import datetime, timezone
from urllib.parse import urlparse

APPROVED, REJECTED = "approved", "rejected"
STAGES = ("discover", "enrich", "score", "review", "tailor", "cover", "send", "apply")
_DECISION_COLS = ("review_status", "reviewed_at", "rejected_stage", "reject_reason",
                  "send_status", "send_reviewed_at")


def ensure_columns(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    added = False
    for col in _DECISION_COLS:
        if col not in cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
            added = True
    conn.execute(
        "CREATE TABLE IF NOT EXISTS job_events ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, stage TEXT, action TEXT NOT NULL,"
        " reason TEXT, prev_json TEXT, source TEXT, at TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS job_events_url ON job_events(url, id)")
    if added:
        conn.commit()


def _cfg(search_cfg: dict | None) -> dict:
    if search_cfg is None:
        from applypilot import config
        search_cfg = config.load_search_config() or {}
    return search_cfg


def required(search_cfg: dict | None = None) -> bool:
    return bool(_cfg(search_cfg).get("require_approval", False))


def send_required(search_cfg: dict | None = None) -> bool:
    return bool(_cfg(search_cfg).get("require_send_approval", False))


def excluded_sql() -> str:
    """SQL fragment that drops rejected jobs. Always applies, independent of the gates."""
    return " AND COALESCE(review_status, '') != 'rejected'"


def gate_sql(conn=None) -> str:
    """SQL fragment for tailor/cover/apply: approved-only when the review gate is on, else not-rejected."""
    if conn is not None:
        ensure_columns(conn)
    return " AND review_status = 'approved'" if required() else excluded_sql()


def send_gate_sql() -> str:
    """SQL fragment for apply: send-approved only when the send gate is on ('' otherwise)."""
    return " AND send_status = 'approved'" if send_required() else ""


def still_wanted(conn, url: str, send: bool = False) -> bool:
    """Re-check one job right before spending LLM tokens / browser time on it (decisions can change mid-run)."""
    row = conn.execute("SELECT review_status, send_status FROM jobs WHERE url = ?", (url,)).fetchone()
    if row is None or row[0] == REJECTED:
        return False
    if required() and row[0] != APPROVED:
        return False
    if send and send_required() and row[1] != APPROVED:
        return False
    return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def decide(conn, url: str, action: str, stage: str | None = None, reason: str | None = None,
           source: str = "cli", commit: bool = True) -> dict:
    """Record one decision and log it to job_events (with the previous values, for undo).

    action: approve | reject | clear | send_approve | send_clear
      approve       review gate approve (also clears a previous rejection)
      reject        drop the job from every later phase; stage = where it was rejected
      clear         back to undecided (review + reject fields; send approval untouched)
      send_approve  send gate approve (job must not be rejected)
      send_clear    remove send approval
      reason        set/replace the reject_reason of an already-rejected job
    """
    ensure_columns(conn)
    row = conn.execute(f"SELECT {', '.join(_DECISION_COLS)} FROM jobs WHERE url = ?", (url,)).fetchone()
    if row is None:
        raise KeyError(url)
    prev = dict(zip(_DECISION_COLS, row))
    now = _now()
    reason = clean_reason(reason)
    if action == "approve":
        sets = {"review_status": APPROVED, "reviewed_at": now, "rejected_stage": None, "reject_reason": None}
    elif action == "reject":
        sets = {"review_status": REJECTED, "reviewed_at": now, "rejected_stage": stage, "reject_reason": reason,
                "send_status": None, "send_reviewed_at": None}
    elif action == "clear":
        sets = {"review_status": None, "reviewed_at": None, "rejected_stage": None, "reject_reason": None}
    elif action == "send_approve":
        if prev["review_status"] == REJECTED:
            raise ValueError("job is rejected; clear or approve it first")
        sets = {"send_status": APPROVED, "send_reviewed_at": now}
    elif action == "send_clear":
        sets = {"send_status": None, "send_reviewed_at": None}
    elif action == "reason":
        if prev["review_status"] != REJECTED:
            raise ValueError("job is not rejected")
        sets = {"reject_reason": reason}
        stage = stage or prev["rejected_stage"]
    else:
        raise ValueError(f"unknown action {action!r}")
    conn.execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in sets)} WHERE url = ?",
                 (*sets.values(), url))
    conn.execute("INSERT INTO job_events (url, stage, action, reason, prev_json, source, at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)", (url, stage, action, reason, json.dumps(prev), source, now))
    if commit:
        conn.commit()
    return {**prev, **sets}


REASON_MAX = 200


def clean_reason(reason) -> str | None:
    """Trim, collapse whitespace/control chars, cap length; '' -> None."""
    if reason is None:
        return None
    text = " ".join(str(reason).split())[:REASON_MAX].strip()
    return text or None


def reason_suggestions(conn, presets=(), limit: int = 40) -> list[str]:
    """Reasons used before (most used first), then presets not yet used."""
    ensure_columns(conn)
    used = [r[0] for r in conn.execute(
        "SELECT reason, COUNT(*) n, MAX(id) last FROM job_events "
        "WHERE action IN ('reject', 'reason') AND reason IS NOT NULL AND reason != '' "
        "GROUP BY reason ORDER BY n DESC, last DESC LIMIT ?", (limit,))]
    seen = {u.lower() for u in used}
    return used + [p for p in presets if p.lower() not in seen]


def undo(conn, url: str, source: str = "cli") -> dict | None:
    """Restore the values from before the latest non-undo decision on this job. Returns them, or None."""
    ensure_columns(conn)
    ev = conn.execute("SELECT id, prev_json FROM job_events WHERE url = ? AND action != 'undo' "
                      "AND prev_json IS NOT NULL "
                      "AND id NOT IN (SELECT CAST(reason AS INTEGER) FROM job_events "
                      "WHERE url = ? AND action = 'undo') ORDER BY id DESC LIMIT 1",
                      (url, url)).fetchone()
    if ev is None:
        return None
    prev = json.loads(ev[1])
    conn.execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in _DECISION_COLS)} WHERE url = ?",
                 (*(prev.get(k) for k in _DECISION_COLS), url))
    # reason holds the id of the undone event so repeated undo walks further back
    conn.execute("INSERT INTO job_events (url, stage, action, reason, prev_json, source, at) "
                 "VALUES (?, NULL, 'undo', ?, NULL, ?, ?)", (url, str(ev[0]), source, _now()))
    conn.commit()
    return prev


def log_event(conn, url: str, action: str, stage: str | None = None, reason: str | None = None,
              source: str = "cli", commit: bool = True) -> None:
    """Audit-only event (retry, mark applied, ...). Has no prev_json, so undo() skips it."""
    ensure_columns(conn)
    conn.execute("INSERT INTO job_events (url, stage, action, reason, prev_json, source, at) "
                 "VALUES (?, ?, ?, ?, NULL, ?, ?)", (url, stage, action, reason, source, _now()))
    if commit:
        conn.commit()


def set_status(conn, url: str, status: str | None) -> None:
    """Back-compat wrapper used by the CLI review walk-through."""
    action = {APPROVED: "approve", REJECTED: "reject", None: "clear"}[status]
    decide(conn, url, action, stage="review" if status == REJECTED else None)


def queue(conn, min_score: int = 7, redo: bool = False, limit: int = 0) -> list[dict]:
    """Jobs awaiting a decision: scored >= min_score, not applied/in progress.

    Already-tailored jobs first (they are next in line for apply), then by score.
    """
    ensure_columns(conn)
    where = ("fit_score >= ? AND full_description IS NOT NULL AND applied_at IS NULL "
             "AND COALESCE(apply_status, '') NOT IN ('applied', 'in_progress')")
    if not redo:
        where += " AND review_status IS NULL"
    q = (f"SELECT * FROM jobs WHERE {where} "
         "ORDER BY (tailored_resume_path IS NULL), fit_score DESC, discovered_at DESC")
    params: list = [min_score]
    if limit > 0:
        q += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(q, params).fetchall()
    return [dict(r) for r in rows]


def counts(conn, min_score: int = 7) -> dict:
    ensure_columns(conn)
    rows = conn.execute(
        "SELECT COALESCE(review_status, 'pending'), COUNT(*) FROM jobs "
        "WHERE fit_score >= ? AND applied_at IS NULL "
        "AND COALESCE(apply_status, '') NOT IN ('applied', 'in_progress') GROUP BY 1",
        (min_score,),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


# -- interactive walk-through -------------------------------------------------

def _render(console, job: dict, idx: int, total: int) -> None:
    from rich.panel import Panel
    from rich.text import Text

    reasoning = (job.get("score_reasoning") or "").strip().split("\n")
    keywords = reasoning[0] if reasoning else ""
    why = " ".join(reasoning[1:]).strip()
    apply_host = urlparse(job.get("application_url") or "").netloc or "—"
    stage = []
    stage.append("[green]tailored ✓[/green]" if job.get("tailored_resume_path") else "[dim]not tailored[/dim]")
    if job.get("cover_letter_path"):
        stage.append("[green]cover ✓[/green]")
    if job.get("review_status"):
        stage.append(f"[yellow]currently: {job['review_status']}[/yellow]")
    if job.get("apply_status"):
        stage.append(f"[dim]apply_status={job['apply_status']}[/dim]")

    head = Text.from_markup(
        f"[bold]Score {job.get('fit_score')}[/bold]  ·  {job.get('site') or '?'}  ·  "
        f"{(job.get('location') or '—')[:50]}  ·  [green]{job.get('salary') or 'pay not posted'}[/green]\n"
        f"{'  '.join(stage)}"
    )
    desc = (job.get("full_description") or "").strip()
    desc = re.sub(r"[^{}\n]{1,80}\{[^{}]{0,300}\}", " ", desc)  # stray CSS rules in some Indeed posts
    excerpt = textwrap.shorten(" ".join(desc.split()), width=1100, placeholder=" …")
    body = Text()
    body.append_text(head)
    body.append(f"\n\nPosting: {job.get('url')}\nApply via: {apply_host}\n", style="dim")
    if keywords:
        body.append(f"\nMatched: {keywords[:300]}", style="cyan")
    if why:
        body.append(f"\nWhy: {why[:600]}", style="italic")
    body.append(f"\n\n{excerpt}", style="white")
    console.clear()
    console.print(Panel(body, title=f"[bold]{job.get('title')}[/bold]",
                        subtitle=f"[{idx}/{total}]", expand=True))
    console.print("[bold green]a[/] approve   [bold red]r[/] reject   [bold]s[/] skip   "
                  "[bold]d[/] full description   [bold]o[/] open posting   "
                  "[bold]b[/] back   [bold]q[/] quit", highlight=False)


def interactive(min_score: int = 7, redo: bool = False, limit: int = 0) -> dict:
    import click
    from rich.console import Console
    from applypilot.database import get_connection

    console = Console()
    conn = get_connection()
    jobs = queue(conn, min_score=min_score, redo=redo, limit=limit)
    stats = {APPROVED: 0, REJECTED: 0, "skipped": 0}
    if not jobs:
        console.print(f"[green]Nothing to review[/green] (score >= {min_score}, not yet reviewed).")
        return stats

    i = 0
    decided: dict[int, str] = {}
    while 0 <= i < len(jobs):
        job = jobs[i]
        _render(console, job, i + 1, len(jobs))
        key = click.getchar().lower()
        if key == "a":
            set_status(conn, job["url"], APPROVED); job["review_status"] = APPROVED
            decided[i] = APPROVED; i += 1
        elif key == "r":
            set_status(conn, job["url"], REJECTED); job["review_status"] = REJECTED
            decided[i] = REJECTED; i += 1
        elif key == "s":
            decided[i] = "skipped"; i += 1
        elif key == "b":
            if i > 0:
                i -= 1
                if decided.pop(i, None) in (APPROVED, REJECTED) and not redo:
                    set_status(conn, jobs[i]["url"], None); jobs[i]["review_status"] = None
        elif key == "d":
            with console.pager(styles=False):
                console.print(f"{job.get('title')}\n{job.get('url')}\n\n{job.get('full_description') or ''}",
                              highlight=False, markup=False)
        elif key == "o":
            webbrowser.open(job.get("url") or "")
        elif key in ("q", "\x03", "\x1b"):
            break

    for v in decided.values():
        stats[v] = stats.get(v, 0) + 1
    console.clear()
    console.print(f"[bold]Review session:[/bold] [green]{stats[APPROVED]} approved[/green], "
                  f"[red]{stats[REJECTED]} rejected[/red], {stats['skipped']} skipped.")
    left = counts(conn, min_score).get("pending", 0)
    if left:
        console.print(f"[dim]{left} job(s) still awaiting review — run `applypilot review` again.[/dim]")
    if not required():
        console.print("[yellow]Note: require_approval is off in searches.yaml — decisions are recorded "
                      "but tailor/apply are not gated.[/yellow]")
    return stats
