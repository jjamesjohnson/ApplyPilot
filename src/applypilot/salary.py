"""Salary extraction (local patch -- not part of upstream applypilot 0.3.0).

Pulls pay ranges out of job descriptions (US pay-transparency text such as
"The base compensation range for this role is $137,100 USD - $254,700 USD")
and normalises them into:

    salary      TEXT     e.g. "$137,100-$254,700/yr"   (shown in `applypilot dashboard`)
    salary_min  INTEGER  annualised USD lower bound
    salary_max  INTEGER  annualised USD upper bound
    salary_period TEXT   "yr" | "hr" | "mo"  (period as posted)

Hourly figures are annualised at 2080 h, monthly at 12.
"""

from __future__ import annotations

import html
import logging
import re

log = logging.getLogger(__name__)

_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_CCY = r"(?:\s*(?:USD|US\$|usd|U\.S\. dollars))?"
_AMT_A = r"\$\s?(?P<a>" + _NUM + r")\s*(?P<ak>[kK]\b)?" + _CCY
_AMT_B = r"\$?\s?(?P<b>" + _NUM + r")\s*(?P<bk>[kK]\b)?" + _CCY
_SEP = r"\s*(?:-|–|—|to|and)\s*"
_RANGE_RE = re.compile(_AMT_A + _SEP + _AMT_B)
_SINGLE_RE = re.compile(_AMT_A)
# Amounts that are company/program sizes, not pay
_BIG_UNIT_RE = re.compile(r"^\s*(?:million|billion|trillion|mm\b|bn\b|[MB]\b)", re.I)
_PAY_KW_RE = re.compile(
    r"salary|pay\b|pay range|compensation|wage|base|earn|hourly|per hour|annual|OTE|on-target",
    re.I,
)
_HOUR_RE = re.compile(r"per hour|/\s?h(?:ou)?r\b|hourly|an hour|/hour", re.I)
_MONTH_RE = re.compile(r"per month|/\s?mo(?:nth)?\b|monthly", re.I)
_YEAR_RE = re.compile(r"per year|/\s?y(?:ea)?r\b|annual|annually|yearly|per annum", re.I)


def _num(s: str, k: str | None) -> float:
    v = float(s.replace(",", ""))
    return v * 1000 if k else v


def _period(after: str, before: str, hi: float) -> str:
    ctx_after = after[:60]
    if _HOUR_RE.search(ctx_after):
        return "hr"
    if _MONTH_RE.search(ctx_after):
        return "mo"
    if _YEAR_RE.search(ctx_after):
        return "yr"
    # Only the same line, right before the figure (avoid "visits 2 times per month" etc.)
    ctx_before = before.split("\n")[-1][-60:]
    if _HOUR_RE.search(ctx_before) and hi < 1000:
        return "hr"
    if _MONTH_RE.search(ctx_before) and hi < 100000:
        return "mo"
    if hi < 500:
        return "hr"
    if hi < 20000:
        return "mo"
    return "yr"


def _plausible(lo: float, hi: float, period: str) -> bool:
    if lo <= 0 or hi <= 0 or hi < lo:
        return False
    if period == "hr":
        return 7 <= lo and hi <= 1000
    if period == "mo":
        return 1000 <= lo and hi <= 100000
    return 15000 <= lo and hi <= 3000000


def _fmt(v: float) -> str:
    return f"${v:,.0f}" if v >= 1000 or v == int(v) else f"${v:,.2f}"


def extract_salary(text: str | None) -> dict | None:
    """Return {'text','min','max','period'} or None. min/max are annualised."""
    if not text:
        return None
    text = html.unescape(text)
    # typo "$84, 400" -> "$84,400"
    text = re.sub(r"(\$\s?\d{1,3}),[ \t]+(\d{3})(?!\d)", r"\1,\2", text)
    candidates: list[tuple[int, int, dict]] = []  # (priority, position, result)

    def consider(m: re.Match, lo: float, hi: float) -> None:
        after = text[m.end(): m.end() + 80]
        if _BIG_UNIT_RE.match(after) or _BIG_UNIT_RE.match(text[m.end("a"): m.end("a") + 10] if "a" in m.groupdict() else ""):
            return
        before = text[max(0, m.start() - 200): m.start()]
        period = _period(after, before, hi)
        if not _plausible(lo, hi, period):
            return
        mult = {"hr": 2080, "mo": 12, "yr": 1}[period]
        shown = _fmt(lo) if lo == hi else f"{_fmt(lo)}-{_fmt(hi)}"
        res = {
            "text": f"{shown}/{period}",
            "min": int(round(lo * mult)),
            "max": int(round(hi * mult)),
            "period": period,
        }
        prio = 0 if _PAY_KW_RE.search(before) else 1
        candidates.append((prio, m.start(), res))

    spans: list[tuple[int, int]] = []
    for m in _RANGE_RE.finditer(text):
        lo = _num(m.group("a"), m.group("ak"))
        hi = _num(m.group("b"), m.group("bk") or m.group("ak"))
        # "$120-150k" / typo "$90.000 - $100,000" -> lower bound in thousands
        if lo < 1000 <= hi and lo * 1000 <= hi:
            lo *= 1000
        # typo "$75,000 - $90,00" / "$100,000 - $110, 000" -> upper bound in thousands
        if hi < lo <= hi * 1000:
            hi *= 1000
        spans.append(m.span())
        consider(m, lo, hi)

    if not candidates:
        # Single figure, only when clearly about pay ("starting at $X", "up to $X")
        for m in _SINGLE_RE.finditer(text):
            if any(s <= m.start() < e for s, e in spans):
                continue
            before = text[max(0, m.start() - 200): m.start()]
            if not _PAY_KW_RE.search(before):
                continue
            v = _num(m.group("a"), m.group("ak"))
            consider(m, v, v)
            # "$79,900 - $ !27,700" (unparseable upper bound) -> show as "$79,900+"
            if candidates and candidates[-1][1] == m.start() and re.match(_SEP, text[m.end(): m.end() + 6]):
                r = candidates[-1][2]
                r["text"] = r["text"].replace("/", "+/", 1)
                r["max"] = None

    if not candidates:
        return None
    candidates.sort(key=lambda c: (c[0], c[1]))
    return candidates[0][2]


def ensure_columns(conn) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    for col, typ in (("salary_min", "INTEGER"), ("salary_max", "INTEGER"), ("salary_period", "TEXT")):
        if col not in cols:
            conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
    conn.commit()


def _parse_existing(salary_text: str) -> dict | None:
    """Parse a salary string a scraper already stored (e.g. JobSpy 'USD120,000-USD150,000/yearly')."""
    if not salary_text:
        return None
    t = re.sub(r"\b(USD|US)\s?(?=\d)", "$", salary_text)
    t = re.sub(r"/(yearly|year|annual)\b", " per year", t)
    t = re.sub(r"/(hourly|hour)\b", " per hour", t)
    t = re.sub(r"/(monthly|month)\b", " per month", t)
    return extract_salary("salary " + t)


def backfill(conn, only_missing: bool = True) -> int:
    """Fill salary/salary_min/salary_max for stored jobs. Returns count filled."""
    ensure_columns(conn)
    where = "WHERE salary_min IS NULL" if only_missing else ""
    rows = conn.execute(
        f"SELECT url, salary, full_description, description FROM jobs {where}"
    ).fetchall()
    n = 0
    for url, sal, full, desc in rows:
        res = _parse_existing(sal) if sal else None
        if not res:
            res = extract_salary(full) or extract_salary(desc)
        if not res:
            continue
        conn.execute(
            "UPDATE jobs SET salary = COALESCE(NULLIF(salary, ''), ?), salary_min = ?, "
            "salary_max = ?, salary_period = ? WHERE url = ?",
            (res["text"], res["min"], res["max"], res["period"], url),
        )
        n += 1
    conn.commit()
    return n


# ── Wage floor (searches.yaml: min_salary) ──────────────────────────────────

_LOW_WAGE_TAG = "LOW_WAGE:"
_PREV_RE = re.compile(r"\(previous score (\d+)\)")


def load_floor(search_cfg: dict | None = None) -> int:
    """Annual USD floor from searches.yaml `min_salary` (0 = disabled)."""
    if search_cfg is None:
        from applypilot import config
        search_cfg = config.load_search_config() or {}
    try:
        return int(search_cfg.get("min_salary") or 0)
    except (TypeError, ValueError):
        log.warning("min_salary in searches.yaml is not a number; wage floor disabled")
        return 0


# ── Salary ask (local patch #45) ─────────────────────────────────────────
# What the apply agent enters for desired / expected salary. Posted range ->
# halfway between the wage cut-off and the top of the range; no posted pay ->
# cut-off + salary_ask_bump (searches.yaml, editable in the web console).

DEFAULT_ASK_BUMP = 10_000


def load_ask_bump(search_cfg: dict | None = None) -> int:
    """searches.yaml `salary_ask_bump` (annual USD added to the cut-off when no pay is posted)."""
    if search_cfg is None:
        from applypilot import config
        search_cfg = config.load_search_config() or {}
    raw = search_cfg.get("salary_ask_bump")
    if raw is None or raw == "":
        return DEFAULT_ASK_BUMP
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        log.warning("salary_ask_bump in searches.yaml is not a number; using %d", DEFAULT_ASK_BUMP)
        return DEFAULT_ASK_BUMP


def salary_ask(cutoff: int, bump: int, posted_max: int | None) -> int:
    """Annual USD answer for desired salary, rounded to the nearest $1,000, never below the cut-off."""
    cutoff = max(0, int(cutoff or 0))
    if posted_max and int(posted_max) > 0:
        ask = (cutoff + int(posted_max)) / 2
    else:
        ask = cutoff + max(0, int(bump or 0))
    return max(cutoff, int(ask / 1000.0 + 0.5) * 1000)  # half-up (round() is half-to-even)


_JOBSPY_MULT = {"yearly": 1, "monthly": 12, "weekly": 52, "daily": 260, "hourly": 2080}


def _clean(v):
    s = str(v) if v is not None else ""
    return None if s in ("", "nan", "None", "NaN") else v


def jobspy_annual_max(row) -> int | None:
    """Annualised top of a JobSpy row's *posted* pay (None if unknown).

    Glassdoor's own estimates (salary_source == 'estimated') are ignored --
    the wage floor only applies to employer-posted pay.
    """
    if str(_clean(row.get("salary_source")) or "") == "estimated":
        return None
    cur = str(_clean(row.get("currency")) or "USD").upper()
    if cur != "USD":
        return None
    mult = _JOBSPY_MULT.get(str(_clean(row.get("interval")) or ""))
    hi = _clean(row.get("max_amount")) or _clean(row.get("min_amount"))
    if not mult or hi is None:
        return None
    try:
        v = float(hi) * mult
    except (TypeError, ValueError):
        return None
    return int(round(v)) if v > 0 else None


def discovery_below_floor(annual_max: int | None, description: str | None = None,
                          salary_text: str | None = None, floor: int | None = None) -> int | None:
    """Discovery-time wage check. Returns the annual max if below floor, else None.

    Uses the structured max if given, else the scraper's salary text, else the
    pay range in the description. No posted pay -> never dropped.
    """
    if floor is None:
        floor = load_floor()
    if not floor:
        return None
    mx = annual_max
    if mx is None and salary_text:
        mx = (_parse_existing(salary_text) or {}).get("max")
    if mx is None and description:
        mx = (extract_salary(description) or {}).get("max")
    return mx if (mx is not None and mx < floor) else None


def rescreen_wage(conn, floor: int | None = None) -> tuple[int, int]:
    """Apply the wage floor to stored jobs. Returns (demoted, restored).

    Demote: salary_max < floor (and not applied / in progress) -> fit_score=0,
            apply_status='failed', apply_error='low_wage: ...', attempts=99.
            The old score is kept in score_reasoning as "(previous score N)".
    Restore: jobs previously demoted by this function whose salary_max now
            meets the floor (floor lowered/removed) get their old score back
            (or NULL -> re-scored next run) and their low_wage failure cleared.
    Jobs with no posted salary_max are never touched.
    """
    ensure_columns(conn)
    if floor is None:
        floor = load_floor()
    demoted = restored = 0

    # Restore first (handles floor being lowered or removed)
    for url, reasoning, smax in conn.execute(
        "SELECT url, score_reasoning, salary_max FROM jobs "
        "WHERE score_reasoning LIKE ? AND applied_at IS NULL", (_LOW_WAGE_TAG + "%",)
    ).fetchall():
        if floor and smax is not None and smax < floor:
            continue
        first, _, rest = (reasoning or "").partition("\n")
        m = _PREV_RE.search(first)
        prev = int(m.group(1)) if m else None
        conn.execute("UPDATE jobs SET fit_score = ?, score_reasoning = ? WHERE url = ?",
                     (prev, rest or None, url))
        conn.execute(
            "UPDATE jobs SET apply_status = NULL, apply_error = NULL, apply_attempts = 0 "
            "WHERE url = ? AND apply_status = 'failed' AND apply_error LIKE 'low_wage:%'", (url,))
        restored += 1

    if floor:
        rows = conn.execute(
            "SELECT url, title, fit_score, score_reasoning, apply_status, salary_max FROM jobs "
            "WHERE salary_max IS NOT NULL AND salary_max < ? AND applied_at IS NULL "
            "AND COALESCE(apply_status, '') NOT IN ('applied', 'in_progress') "
            "AND COALESCE(score_reasoning, '') NOT LIKE ? "
            "AND COALESCE(score_reasoning, '') NOT LIKE 'EXCLUDED_TITLE:%'",
            (floor, _LOW_WAGE_TAG + "%"),
        ).fetchall()
        for url, title, score, reasoning, status, smax in rows:
            note = f"{_LOW_WAGE_TAG} max ${smax:,} < floor ${floor:,}"
            if score is not None:
                note += f" (previous score {score})"
            conn.execute("UPDATE jobs SET fit_score = 0, score_reasoning = ? WHERE url = ?",
                         (note + ("\n" + reasoning if reasoning else ""), url))
            if status is None:
                # Already-failed jobs keep their own reason/attempts; fit_score=0 blocks them anyway
                conn.execute(
                    "UPDATE jobs SET apply_status = 'failed', apply_attempts = 99, apply_error = ? "
                    "WHERE url = ?",
                    (f"low_wage: max ${smax:,} < ${floor:,}", url))
            demoted += 1
            log.info("Below wage floor ($%s < $%s): %s", f"{smax:,}", f"{floor:,}", title)
    conn.commit()
    return demoted, restored
