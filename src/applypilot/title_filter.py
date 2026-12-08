"""Title exclusion filter (local patch -- not part of upstream applypilot 0.3.0).

Reads ``exclude_titles`` from searches.yaml. Each entry is either:
  * a plain phrase -- matched case-insensitively as whole words
    ("intern" matches "Intern" but NOT "International"), or
  * a regex prefixed with ``re:`` -- matched case-insensitively with re.search
    (e.g. ``re:\\bsoftware (development )?engineer``).

Used in three places:
  1. Discovery (jobspy / smartextract / workday) -- excluded titles are never stored.
  2. Scoring -- excluded titles get fit_score=0 without an LLM call.
  3. Re-screen at the start of every scoring run -- already-stored jobs that
     match a (possibly newly added) pattern are demoted to fit_score=0 and
     marked failed/excluded_title, unless already applied.
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)

_cache: dict[tuple, list[tuple[str, re.Pattern]]] = {}
_cfg_cache: dict = {}
_inc_cache: dict = {}


def compile_patterns(raw: list | None) -> list[tuple[str, re.Pattern]]:
    key = tuple(raw or [])
    if key in _cache:
        return _cache[key]
    out: list[tuple[str, re.Pattern]] = []
    for entry in raw or []:
        if not isinstance(entry, str) or not entry.strip():
            continue
        text = entry.strip()
        try:
            if text.lower().startswith("re:"):
                pat = re.compile(text[3:].strip(), re.I)
            else:
                pat = re.compile(r"(?<!\w)" + re.escape(text) + r"(?!\w)", re.I)
        except re.error as e:
            log.warning("exclude_titles: bad pattern %r ignored (%s)", entry, e)
            continue
        out.append((text, pat))
    _cache[key] = out
    return out


def load_patterns(search_cfg: dict | None = None) -> list[tuple[str, re.Pattern]]:
    if search_cfg is None:
        from applypilot import config
        path = config.SEARCH_CONFIG_PATH
        mtime = path.stat().st_mtime if path.exists() else None
        if _cfg_cache.get("mtime") != mtime or "raw" not in _cfg_cache:
            _cfg_cache["raw"] = (config.load_search_config() or {}).get("exclude_titles")
            _cfg_cache["mtime"] = mtime
        return compile_patterns(_cfg_cache["raw"])
    return compile_patterns(search_cfg.get("exclude_titles"))


def excluded_by(title: str | None, patterns: list[tuple[str, re.Pattern]] | None = None) -> str | None:
    """Return the matching pattern text if the title is excluded, else None."""
    if not title:
        return None
    if patterns is None:
        patterns = load_patterns()
    for text, pat in patterns:
        if pat.search(title):
            return text
    return None


def rescreen_db(conn, patterns: list[tuple[str, re.Pattern]] | None = None) -> int:
    """Demote stored jobs whose titles now match exclude_titles. Returns count."""
    if patterns is None:
        patterns = load_patterns()
    if not patterns:
        return 0
    rows = conn.execute(
        "SELECT url, title, fit_score, score_reasoning, apply_status FROM jobs "
        "WHERE applied_at IS NULL AND COALESCE(apply_status, '') NOT IN ('applied', 'in_progress') "
        "AND (fit_score IS NULL OR fit_score > 0 OR apply_status IS NULL)"
    ).fetchall()
    n = 0
    for url, title, score, reasoning, status in rows:
        hit = excluded_by(title, patterns)
        if not hit:
            continue
        if score is None or score > 0:
            note = f"EXCLUDED_TITLE: {hit}"
            if score is not None:
                note += f" (previous score {score})"
            new_reason = note + ("\n" + reasoning if reasoning else "")
            conn.execute(
                "UPDATE jobs SET fit_score = 0, score_reasoning = ? WHERE url = ?",
                (new_reason, url),
            )
        if status is None:
            conn.execute(
                "UPDATE jobs SET apply_status = 'failed', apply_error = ?, apply_attempts = 99 "
                "WHERE url = ? AND apply_status IS NULL",
                (f"excluded_title: {hit}", url),
            )
        n += 1
        log.info("Excluded by title (%s): %s", hit, title)
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# include_titles allowlist (local patch, BUGS.md #29)
# ---------------------------------------------------------------------------
# If searches.yaml has a non-empty ``include_titles`` list, a job's title must
# match at least one entry (same syntax as exclude_titles) or it is marked
# fit_score=0 / "OFF_TARGET_TITLE" at scoring time WITHOUT an LLM call.
# Reversible: widen the list and the next ``run score`` re-queues any
# OFF_TARGET_TITLE job whose title now matches.

OFF_TARGET_TAG = "OFF_TARGET_TITLE"


def load_include_patterns(search_cfg: dict | None = None) -> list[tuple[str, re.Pattern]]:
    if search_cfg is None:
        from applypilot import config
        path = config.SEARCH_CONFIG_PATH
        mtime = path.stat().st_mtime if path.exists() else None
        if _inc_cache.get("mtime") != mtime or "raw" not in _inc_cache:
            _inc_cache["raw"] = (config.load_search_config() or {}).get("include_titles")
            _inc_cache["mtime"] = mtime
        return compile_patterns(_inc_cache["raw"])
    return compile_patterns(search_cfg.get("include_titles"))


def off_target(title: str | None, include: list[tuple[str, re.Pattern]] | None = None) -> bool:
    """True if an include_titles list is configured and the title matches none of it."""
    if include is None:
        include = load_include_patterns()
    if not include:
        return False
    return not any(pat.search(title or "") for _, pat in include)


def requeue_off_target(conn, include: list[tuple[str, re.Pattern]] | None = None) -> int:
    """Clear OFF_TARGET_TITLE scores for titles that now match include_titles. Returns count."""
    if include is None:
        include = load_include_patterns()
    rows = conn.execute(
        "SELECT url, title FROM jobs WHERE fit_score = 0 AND score_reasoning LIKE ?",
        (OFF_TARGET_TAG + "%",),
    ).fetchall()
    n = 0
    for url, title in rows:
        if not off_target(title, include):
            conn.execute(
                "UPDATE jobs SET fit_score = NULL, score_reasoning = NULL, scored_at = NULL WHERE url = ?",
                (url,),
            )
            n += 1
    conn.commit()
    return n
