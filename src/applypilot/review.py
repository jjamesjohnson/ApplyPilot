"""Manual approval gate (local patch -- not part of upstream applypilot 0.3.0, BUGS.md #33).

Adds ``jobs.review_status`` (NULL = not reviewed, 'approved', 'rejected') and ``reviewed_at``.
When searches.yaml has ``require_approval: true``:
  * tailor  (get_jobs_by_stage 'pending_tailor')  -> only approved jobs
  * cover   (cover_letter.run_cover_letters)       -> only approved jobs
  * apply   (launcher.acquire_job queue)           -> only approved jobs
  * apply --url <job>                              -> refused if the job was rejected
``applypilot review`` walks un-reviewed jobs one at a time (single keypress decisions).
"""
from __future__ import annotations

import re
import textwrap
import webbrowser
from datetime import datetime, timezone
from urllib.parse import urlparse

APPROVED, REJECTED = "approved", "rejected"


def ensure_columns(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    for col in ("review_status", "reviewed_at"):
        if col not in cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} TEXT")
    conn.commit()


def required(search_cfg: dict | None = None) -> bool:
    if search_cfg is None:
        from applypilot import config
        search_cfg = config.load_search_config() or {}
    return bool(search_cfg.get("require_approval", False))


def gate_sql(conn=None) -> str:
    """SQL fragment ('' when the gate is off) to AND onto a jobs WHERE clause."""
    if conn is not None:
        ensure_columns(conn)
    return " AND review_status = 'approved'" if required() else ""


def set_status(conn, url: str, status: str | None) -> None:
    ensure_columns(conn)
    now = datetime.now(timezone.utc).isoformat() if status else None
    conn.execute("UPDATE jobs SET review_status = ?, reviewed_at = ? WHERE url = ?", (status, now, url))
    conn.commit()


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
