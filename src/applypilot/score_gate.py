"""Mechanical role gate in front of scoring (local patch #58 -- not part of upstream applypilot 0.3.0).

Titles that are sales, pre-sales, director, VP, manager or project-manager roles were rejected by hand
again and again (see the ``rejected`` queue), yet each one still cost an LLM scoring call. This gate
holds them back before scoring, with no LLM call.

How it works
  * ``jobs.score_hold`` is NULL (not held), a group name such as ``"director"`` (held), or
    ``"released"`` (you forced it to scoring; the gate never holds it again).
  * ``sweep(conn)`` marks unscored jobs whose title matches a group, and un-marks held jobs that no
    longer match (pattern edited). It runs at the start of every ``run score`` and whenever the
    web console loads a queue. Nothing is scored, deleted or rejected: a held job just sits in
    "Held by the role gate" until you release it.
  * ``get_jobs_by_stage("pending_score")`` skips held jobs; ``release()`` / ``hold()`` flip one job.

Config (searches.yaml, all optional)
    score_gate: false                  # turn the gate off; held jobs return to the scoring queue
    score_gate:                        # replace the built-in groups
      director:
        titles: ["re:\\\\bdirector\\\\b"]    # same syntax as exclude_titles (phrase or ``re:`` regex)
        except: ["re:\\\\bsolutions? director"]   # a title matching any ``except`` entry is not held
"""
from __future__ import annotations

import logging
import re

from applypilot.title_filter import compile_patterns

log = logging.getLogger(__name__)

RELEASED = "released"

# Order matters: the first group that matches names the hold.
DEFAULT_GROUPS: dict[str, dict[str, list[str]]] = {
    "sales": {
        "titles": [
            r"re:\b(pre[- ]?sales|sales|account executives?|business development|bdr|sdr)\b",
            r"re:(?-i:\bAE\b)",
        ],
        "except": [],
    },
    "director": {
        "titles": [r"re:\b(director|head of)\b"],
        "except": [],
    },
    "vp": {
        "titles": [r"re:\b(s|e|a)?vp\b|\bvice[- ]president\b"],
        "except": [],
    },
    "project manager": {
        "titles": [
            r"re:\b(project|program|portfolio|product)\s+(manager|owner|management office)\b",
            r"re:\b(pmo|scrum master)\b",
            r"re:(?-i:\bPM\b)",
        ],
        "except": [],
    },
    "manager": {
        "titles": [r"re:\b(manager|mgr)\b"],
        # "Implementation Analyst / Manager", "... Consultant, Manager": an individual-contributor
        # noun before the word manager means a hands-on role, so let scoring look at it.
        "except": [r"re:\b(analyst|consultant|architect|engineer|specialist)\b.*\b(manager|mgr)\b"],
    },
}


def _groups(search_cfg: dict | None = None) -> dict[str, dict[str, list[str]]] | None:
    """Gate groups from searches.yaml, the built-ins if the key is absent, None if turned off."""
    if search_cfg is None:
        from applypilot import config
        search_cfg = config.load_search_config() or {}
    cfg = search_cfg.get("score_gate", True)
    if cfg is False or cfg is None and "score_gate" in search_cfg:
        return None
    if isinstance(cfg, dict):
        out = {}
        for name, spec in cfg.items():
            if isinstance(spec, list):
                spec = {"titles": spec}
            if isinstance(spec, dict):
                out[str(name)] = {"titles": list(spec.get("titles") or []), "except": list(spec.get("except") or [])}
        return out
    return DEFAULT_GROUPS


def classify(title: str | None, groups: dict | None = None) -> str | None:
    """Name of the first gate group the title falls in, or None."""
    if not title:
        return None
    if groups is None:
        groups = _groups()
    for name, spec in (groups or {}).items():
        if any(p.search(title) for _, p in compile_patterns(spec.get("titles"))):
            if not any(p.search(title) for _, p in compile_patterns(spec.get("except"))):
                return name
    return None


def ensure_column(conn) -> None:
    if "score_hold" not in {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}:
        conn.execute("ALTER TABLE jobs ADD COLUMN score_hold TEXT")
        conn.commit()


def sql_not_held() -> str:
    """SQL fragment for the scoring queue: everything that is not held by the gate."""
    return " AND (score_hold IS NULL OR score_hold = 'released')"


def sweep(conn, search_cfg: dict | None = None) -> dict:
    """Hold unscored jobs that match a group; free held jobs that no longer match. Returns counts."""
    ensure_column(conn)
    groups = _groups(search_cfg)
    held = freed = 0
    if groups is None:  # gate off: free everything it holds (released jobs stay released)
        freed = conn.execute(
            "UPDATE jobs SET score_hold = NULL WHERE score_hold IS NOT NULL AND score_hold != ?",
            (RELEASED,)).rowcount
    else:
        rows = conn.execute(
            "SELECT url, title, score_hold FROM jobs WHERE fit_score IS NULL AND applied_at IS NULL "
            "AND COALESCE(review_status, '') != 'rejected' AND COALESCE(score_hold, '') != ?",
            (RELEASED,)).fetchall()
        for url, title, hold in rows:
            name = classify(title, groups)
            if name == hold:
                continue
            conn.execute("UPDATE jobs SET score_hold = ? WHERE url = ?", (name, url))
            if name is not None and hold is None:
                held += 1
            elif name is None:
                freed += 1
    conn.commit()
    if held or freed:
        log.info("score gate: %d job(s) held, %d freed", held, freed)
    return {"held": held, "freed": freed}


def release(conn, url: str, source: str = "cli") -> None:
    """Force one held job into the scoring queue (the gate will not hold it again)."""
    from applypilot import review
    ensure_column(conn)
    cur = conn.execute("UPDATE jobs SET score_hold = ? WHERE url = ? AND fit_score IS NULL "
                       "AND COALESCE(score_hold, '') NOT IN ('', ?)", (RELEASED, url, RELEASED))
    if cur.rowcount == 0:
        raise ValueError("not held by the role gate")
    review.log_event(conn, url, "release_score", stage="score", source=source)


def hold(conn, url: str, source: str = "cli") -> None:
    """Undo a release: let the gate judge the job again."""
    from applypilot import review
    ensure_column(conn)
    cur = conn.execute("UPDATE jobs SET score_hold = NULL WHERE url = ? AND fit_score IS NULL AND score_hold = ?",
                       (url, RELEASED))
    if cur.rowcount == 0:
        raise ValueError("not a released job")
    review.log_event(conn, url, "hold_score", stage="score", source=source)
    sweep(conn)
