"""Open screening questions and the saved-answer bank (local patch #46 -- not upstream).

When the apply agent meets a REQUIRED question that the profile, the salary/screening rules and the
saved answers do not cover (notice period, current total comp, ...), it stops before submitting and
prints ``RESULT:NEEDS_INPUT`` followed by a JSON list of the questions. The launcher stores them here
and parks the job at ``apply_status = 'needs_input'`` (no apply attempt is counted; ``acquire_job``
only takes NULL/'failed', so the job sits out of apply runs).

You answer on the dashboard ("Needs your answers"). An answer is saved either for every job
(``scope='global'``, the reusable bank) or for that job only (``scope='job'``). Once a job has no open
questions left it goes back to the apply queue (``apply_status = NULL``), and the next apply prompt
lists the saved answers so the agent can finish the form.

Table ``answers`` (one row per question asked by one job):
  id, url (job that asked), question, norm (normalised question text, for matching repeats),
  field_type, options_json, required, note (agent's reason), answer, scope ('global'|'job'),
  status ('open'|'answered'), asked_at, answered_at
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

OPEN, ANSWERED = "open", "answered"
GLOBAL, JOB = "global", "job"
NEEDS_INPUT = "needs_input"
MAX_PROMPT_ANSWERS = 150
_MAX_Q = 500
_MAX_A = 2000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def norm(question: str) -> str:
    """Lower-case, drop punctuation / required-markers, collapse whitespace."""
    q = (question or "").lower().replace("*", " ")
    q = re.sub(r"\(required\)|\(optional\)", " ", q)
    q = re.sub(r"[^\w\s]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def ensure_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS answers ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT, question TEXT NOT NULL, norm TEXT NOT NULL,"
        " field_type TEXT, options_json TEXT, required INTEGER DEFAULT 1, note TEXT, answer TEXT,"
        " scope TEXT DEFAULT 'global', status TEXT NOT NULL DEFAULT 'open',"
        " asked_at TEXT NOT NULL, answered_at TEXT)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS answers_url ON answers(url, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS answers_norm ON answers(norm, status)")


def _row(r) -> dict:
    d = dict(r)
    try:
        d["options"] = json.loads(d.get("options_json") or "[]")
    except ValueError:
        d["options"] = []
    return d


# ---------------------------------------------------------------------------
# Agent output
# ---------------------------------------------------------------------------

def parse_needs_input(output: str) -> list[dict] | None:
    """Questions after ``RESULT:NEEDS_INPUT`` in the agent's output, or None when it did not ask.

    Accepts the JSON array bare or inside a ```json fence; the first array after the marker wins.
    Returns [] when the marker is there but no usable question could be read.
    """
    i = (output or "").find("RESULT:NEEDS_INPUT")
    if i < 0:
        return None
    rest = output[i + len("RESULT:NEEDS_INPUT"):]
    dec = json.JSONDecoder()
    for m in re.finditer(r"\[", rest):
        try:
            data, _ = dec.raw_decode(rest, m.start())
        except ValueError:
            continue
        if isinstance(data, list) and data and all(isinstance(x, (dict, str)) for x in data):
            return [q for q in (_clean_q(x) for x in data) if q]
    return []


def _clean_q(x) -> dict | None:
    if isinstance(x, str):
        x = {"question": x}
    q = str(x.get("question") or x.get("label") or "").strip()[:_MAX_Q]
    if not q:
        return None
    opts = x.get("options") or []
    if not isinstance(opts, list):
        opts = [opts]
    return {"question": q,
            "field_type": str(x.get("type") or x.get("field_type") or "text")[:30],
            "options": [str(o)[:200] for o in opts][:50],
            "required": bool(x.get("required", True)),
            "note": str(x.get("note") or x.get("why") or "")[:500]}


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def record_questions(conn, url: str, questions: list[dict], commit: bool = True) -> int:
    """Store open questions for a job (a question already open for this job is not duplicated)."""
    ensure_table(conn)
    n = 0
    for q in questions:
        key = norm(q["question"])
        if not key:
            continue
        dup = conn.execute("SELECT 1 FROM answers WHERE url = ? AND norm = ? AND status = ?",
                           (url, key, OPEN)).fetchone()
        if dup:
            continue
        conn.execute(
            "INSERT INTO answers (url, question, norm, field_type, options_json, required, note, status, asked_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (url, q["question"], key, q.get("field_type") or "text", json.dumps(q.get("options") or []),
             1 if q.get("required", True) else 0, q.get("note") or "", OPEN, _now()))
        n += 1
    if commit:
        conn.commit()
    return n


def park_job(conn, url: str, n_questions: int, duration_ms: int | None = None) -> None:
    """Take a job out of the apply queue until its questions are answered (no attempt is counted)."""
    conn.execute(
        "UPDATE jobs SET apply_status = ?, apply_error = ?, agent_id = NULL, apply_duration_ms = ?"
        " WHERE url = ?",
        (NEEDS_INPUT, f"needs_input: {n_questions} question{'s' if n_questions != 1 else ''}",
         duration_ms, url))
    conn.commit()


def _requeue_if_done(conn, url: str) -> bool:
    if conn.execute("SELECT 1 FROM answers WHERE url = ? AND status = ?", (url, OPEN)).fetchone():
        return False
    cur = conn.execute(
        "UPDATE jobs SET apply_status = NULL, apply_error = NULL WHERE url = ? AND apply_status = ?",
        (url, NEEDS_INPUT))
    if cur.rowcount:
        from applypilot import review
        review.log_event(conn, url, "answered", stage="apply", source="web", commit=False)
    return bool(cur.rowcount)


def answer(conn, qid: int, text: str, scope: str = GLOBAL) -> dict:
    """Answer (or re-answer) one question. A global answer also closes the same question open on
    other jobs. Jobs left with no open questions go back to the apply queue.

    Returns {"answered": [ids], "requeued": [urls]}.
    """
    ensure_table(conn)
    text = (text or "").strip()[:_MAX_A]
    if not text:
        raise ValueError("empty answer")
    scope = GLOBAL if scope != JOB else JOB
    row = conn.execute("SELECT * FROM answers WHERE id = ?", (qid,)).fetchone()
    if row is None:
        raise KeyError(qid)
    now = _now()
    ids = [qid]
    conn.execute("UPDATE answers SET answer = ?, scope = ?, status = ?, answered_at = ? WHERE id = ?",
                 (text, scope, ANSWERED, now, qid))
    if scope == GLOBAL:
        same = [r[0] for r in conn.execute("SELECT id FROM answers WHERE norm = ? AND status = ? AND id != ?",
                                           (row["norm"], OPEN, qid)).fetchall()]
        for other in same:
            conn.execute("UPDATE answers SET answer = ?, scope = ?, status = ?, answered_at = ? WHERE id = ?",
                         (text, GLOBAL, ANSWERED, now, other))
        ids += same
    urls = {r[0] for r in conn.execute(
        f"SELECT DISTINCT url FROM answers WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall() if r[0]}
    requeued = sorted(u for u in urls if _requeue_if_done(conn, u))
    conn.commit()
    return {"answered": ids, "requeued": requeued}


def delete(conn, qid: int) -> None:
    """Forget a saved answer (or an open question). A job left with no open questions is requeued."""
    ensure_table(conn)
    row = conn.execute("SELECT url FROM answers WHERE id = ?", (qid,)).fetchone()
    if row is None:
        raise KeyError(qid)
    conn.execute("DELETE FROM answers WHERE id = ?", (qid,))
    if row[0]:
        _requeue_if_done(conn, row[0])
    conn.commit()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def for_job(conn, url: str) -> list[dict]:
    """Every question this job asked (open first), each with a suggested answer from the global bank."""
    ensure_table(conn)
    rows = [_row(r) for r in conn.execute(
        "SELECT * FROM answers WHERE url = ? ORDER BY (status = 'open') DESC, id", (url,)).fetchall()]
    for r in rows:
        if r["status"] == OPEN:
            prev = conn.execute(
                "SELECT answer FROM answers WHERE norm = ? AND status = ? AND scope = ? "
                "ORDER BY answered_at DESC LIMIT 1", (r["norm"], ANSWERED, GLOBAL)).fetchone()
            r["suggested"] = prev[0] if prev else ""
    return rows


def saved_for(conn, url: str | None) -> list[tuple[str, str]]:
    """(question, answer) pairs the apply prompt should use for this job: the global bank (latest answer
    per question) plus this job's own answers. Job answers win over global ones for the same question."""
    ensure_table(conn)
    rows = conn.execute(
        "SELECT question, norm, answer, scope FROM answers WHERE status = ? AND (scope = ? OR url = ?) "
        "ORDER BY (scope = 'job'), answered_at", (ANSWERED, GLOBAL, url or "")).fetchall()
    by_norm: dict[str, tuple[str, str]] = {}
    for q, key, a, _scope in rows:  # later rows (newer, then job-scoped) overwrite earlier ones
        by_norm.pop(key, None)
        by_norm[key] = (q, a)
    return list(by_norm.values())[-MAX_PROMPT_ANSWERS:]


def bank(conn) -> list[dict]:
    """Every answered question (for the saved-answers page), newest first."""
    ensure_table(conn)
    return [_row(r) for r in conn.execute(
        "SELECT a.*, j.title AS job_title, j.site AS job_site FROM answers a LEFT JOIN jobs j ON j.url = a.url "
        "WHERE a.status = ? ORDER BY a.answered_at DESC", (ANSWERED,)).fetchall()]


def open_count(conn) -> int:
    ensure_table(conn)
    return conn.execute("SELECT COUNT(*) FROM answers WHERE status = ?", (OPEN,)).fetchone()[0]
