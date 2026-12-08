"""JobSpy-based job discovery: searches Indeed, LinkedIn, Glassdoor, ZipRecruiter.

Uses python-jobspy to scrape multiple job boards, deduplicates results,
parses salary ranges, and stores everything in the ApplyPilot database.

Search queries, locations, and filtering rules are loaded from the user's
search configuration YAML (searches.yaml) rather than being hardcoded.
"""

import logging
import sqlite3
import time
from datetime import datetime, timezone

from jobspy import scrape_jobs

from applypilot import config
from applypilot.database import get_connection, init_db, store_jobs

log = logging.getLogger(__name__)


# -- LOCAL PATCH #36: ZipRecruiter cookie redirect + pacing ----------------
# (a) ZipRecruiter (Cloudflare) answers the first search with a 307 back to
#     the same URL plus a `zrbc=` token and sets cookies. jobspy 1.5.0 uses
#     allow_redirects=False and fails anything that is not 200 -> every search
#     logged "response status code 307". Follow the redirect in-session.
# (b) jobspy fetches a detail page for EVERY result with no delay, across all
#     query x location searches back to back -> hundreds of requests in a
#     burst -> "429 (Retry-After: 180)". jobspy swallows the 429 (logs it and
#     returns no rows), so _scrape_with_retry never sees it.
#     Fix: space ZipRecruiter requests (min_interval + jitter), honour one
#     Retry-After per request, then stop using ZipRecruiter for the rest of the
#     run (circuit breaker) instead of retrying into a longer block -- a
#     403 Cloudflare challenge trips the breaker immediately; and skip
#     detail fetches for jobs already in the DB or already seen this run.
# Tunable in searches.yaml:
#   ziprecruiter: {min_interval: 4, jitter: 3, max_retry_after: 300, fetch_known_details: false}
# Scoped to the jobspy.ziprecruiter module only.

import random
import threading

_ZR_LOCK = threading.Lock()
_ZR_STATE = {"last": 0.0, "paused": False, "known": None, "cfg": None}


def _zr_cfg() -> dict:
    if _ZR_STATE["cfg"] is None:
        try:
            raw = (config.load_search_config() or {}).get("ziprecruiter") or {}
        except Exception:
            raw = {}
        _ZR_STATE["cfg"] = {
            "min_interval": float(raw.get("min_interval", 4)),
            "jitter": float(raw.get("jitter", 3)),
            "max_retry_after": float(raw.get("max_retry_after", 300)),
            "fetch_known_details": bool(raw.get("fetch_known_details", False)),
        }
    return _ZR_STATE["cfg"]


def _zr_known_urls() -> set:
    if _ZR_STATE["known"] is None:
        try:
            rows = get_connection().execute(
                "SELECT url FROM jobs WHERE url LIKE '%ziprecruiter.com%'").fetchall()
            _ZR_STATE["known"] = {r[0] for r in rows}
        except Exception:
            _ZR_STATE["known"] = set()
    return _ZR_STATE["known"]


def _zr_wait_turn() -> None:
    cfg = _zr_cfg()
    with _ZR_LOCK:
        gap = cfg["min_interval"] + random.uniform(0, cfg["jitter"])
        wait = _ZR_STATE["last"] + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _ZR_STATE["last"] = time.monotonic()


def _zr_paced(request):
    def paced(method, url, *args, **kwargs):
        if _ZR_STATE["paused"]:
            raise RuntimeError("ZipRecruiter skipped for the rest of this run (rate limited)")
        _zr_wait_turn()
        resp = request(method, url, *args, **kwargs)
        if resp.status_code == 403:
            # Cloudflare JS challenge: no Retry-After and no script can pass it;
            # more requests only raise the IP's bot score. Stop for this run.
            _ZR_STATE["paused"] = True
            log.warning("ZipRecruiter returned 403 (Cloudflare %s); skipping it for the "
                        "rest of this run", resp.headers.get("cf-mitigated") or "block")
            return resp
        if resp.status_code != 429:
            return resp
        cfg = _zr_cfg()
        try:
            retry_after = float(resp.headers.get("retry-after") or 60)
        except ValueError:
            retry_after = 60.0
        if retry_after > cfg["max_retry_after"]:
            _ZR_STATE["paused"] = True
            log.warning("ZipRecruiter rate limited (Retry-After %.0fs > %.0fs cap); "
                        "skipping it for the rest of this run", retry_after, cfg["max_retry_after"])
            return resp
        log.warning("ZipRecruiter rate limited; waiting %.0fs (Retry-After)", retry_after)
        time.sleep(retry_after + random.uniform(1, 5))
        _zr_wait_turn()
        resp = request(method, url, *args, **kwargs)
        if resp.status_code == 429:
            _ZR_STATE["paused"] = True
            log.warning("ZipRecruiter still rate limited after waiting; "
                        "skipping it for the rest of this run")
        return resp
    return paced


def _patch_ziprecruiter() -> None:
    try:
        import jobspy.ziprecruiter as zr
    except ImportError:  # jobspy layout changed; nothing to patch
        return
    orig = getattr(zr, "create_session", None)
    if orig is None or getattr(orig, "_applypilot_patched", False):
        return

    def create_session(session, *args, **kwargs):
        session = orig(session, *args, **kwargs)
        if hasattr(session, "allow_redirects"):
            session.allow_redirects = True
        session.request = _zr_paced(session.request)
        return session

    create_session._applypilot_patched = True
    zr.create_session = create_session

    scraper = getattr(zr, "ZipRecruiter", None)
    orig_details = getattr(scraper, "_fetch_details", None)
    if orig_details is not None:
        def _fetch_details(self, job_id, job_url):
            known = _zr_known_urls()
            if job_url in known and not _zr_cfg()["fetch_known_details"]:
                return {}  # already stored / seen this run -- no request
            known.add(job_url)
            return orig_details(self, job_id, job_url)
        scraper._fetch_details = _fetch_details


_patch_ziprecruiter()


# -- Proxy parsing -----------------------------------------------------------

def parse_proxy(proxy_str: str) -> dict:
    """Parse host:port:user:pass into components."""
    parts = proxy_str.split(":")
    if len(parts) == 4:
        host, port, user, passwd = parts
        return {
            "host": host,
            "port": port,
            "user": user,
            "pass": passwd,
            "jobspy": f"{user}:{passwd}@{host}:{port}",
            "playwright": {
                "server": f"http://{host}:{port}",
                "username": user,
                "password": passwd,
            },
        }
    elif len(parts) == 2:
        host, port = parts
        return {
            "host": host,
            "port": port,
            "user": None,
            "pass": None,
            "jobspy": f"{host}:{port}",
            "playwright": {"server": f"http://{host}:{port}"},
        }
    else:
        raise ValueError(
            f"Proxy format not recognized: {proxy_str}. "
            f"Expected: host:port:user:pass or host:port"
        )


# -- Retry wrapper -----------------------------------------------------------

def _scrape_with_retry(kwargs: dict, max_retries: int = 2, backoff: float = 5.0):
    """Call scrape_jobs with retry on transient failures."""
    for attempt in range(max_retries + 1):
        try:
            return scrape_jobs(**kwargs)
        except Exception as e:
            err = str(e).lower()
            transient = any(k in err for k in ("timeout", "429", "proxy", "connection", "reset", "refused"))
            if transient and attempt < max_retries:
                wait = backoff * (attempt + 1)
                log.warning("Retry %d/%d in %.0fs: %s", attempt + 1, max_retries, wait, e)
                time.sleep(wait)
            else:
                raise


# -- Location filtering ------------------------------------------------------

def _load_location_config(search_cfg: dict) -> tuple[list[str], list[str]]:
    """Extract accept/reject location lists from search config.

    Falls back to sensible defaults if not defined in the YAML.
    """
    accept = search_cfg.get("location_accept", [])
    reject = search_cfg.get("location_reject_non_remote", [])
    return accept, reject


def _location_ok(location: str | None, accept: list[str], reject: list[str]) -> bool:
    """Check if a job location passes the user's location filter.

    Remote jobs are always accepted. Non-remote jobs must match an accept
    pattern and not match a reject pattern.
    """
    if not location:
        return True  # unknown location -- keep it, let scorer decide

    loc = location.lower()

    # Remote jobs always OK
    if any(r in loc for r in ("remote", "anywhere", "work from home", "wfh", "distributed")):
        return True

    # Reject non-remote matches
    for r in reject:
        if r.lower() in loc:
            return False

    # Accept matches
    for a in accept:
        if a.lower() in loc:
            return True

    # No match -- reject unknown
    return False


# -- DB storage (JobSpy DataFrame -> SQLite) ---------------------------------

def store_jobspy_results(conn: sqlite3.Connection, df, source_label: str) -> tuple[int, int]:
    """Store JobSpy DataFrame results into the DB. Returns (new, existing)."""
    now = datetime.now(timezone.utc).isoformat()
    new = 0
    existing = 0

    for _, row in df.iterrows():
        url = str(row.get("job_url", ""))
        if not url or url == "nan":
            continue

        title = str(row.get("title", "")) if str(row.get("title", "")) != "nan" else None
        company = str(row.get("company", "")) if str(row.get("company", "")) != "nan" else None
        location_str = str(row.get("location", "")) if str(row.get("location", "")) != "nan" else None

        # Build salary string from min/max
        salary = None
        min_amt = row.get("min_amount")
        max_amt = row.get("max_amount")
        interval = str(row.get("interval", "")) if str(row.get("interval", "")) != "nan" else ""
        currency = str(row.get("currency", "")) if str(row.get("currency", "")) != "nan" else ""
        # Local patch: Glassdoor's own estimates are not posted pay -- don't store
        # them as salary (would trip the wage floor at scoring time)
        if str(row.get("salary_source", "")) == "estimated":
            min_amt = max_amt = None
        if min_amt and str(min_amt) != "nan":
            if max_amt and str(max_amt) != "nan":
                salary = f"{currency}{int(float(min_amt)):,}-{currency}{int(float(max_amt)):,}"
            else:
                salary = f"{currency}{int(float(min_amt)):,}"
            if interval:
                salary += f"/{interval}"

        description = str(row.get("description", "")) if str(row.get("description", "")) != "nan" else None
        site_name = str(row.get("site", source_label))
        is_remote = row.get("is_remote", False)

        site_label = f"{site_name}"
        if is_remote:
            location_str = f"{location_str} (Remote)" if location_str else "Remote"

        strategy = "jobspy"

        # If JobSpy gave us a full description, promote it directly
        full_description = None
        detail_scraped_at = None
        if description and len(description) > 200:
            full_description = description
            detail_scraped_at = now

        # Extract apply URL if JobSpy provided it
        apply_url = str(row.get("job_url_direct", "")) if str(row.get("job_url_direct", "")) != "nan" else None

        try:
            conn.execute(
                "INSERT INTO jobs (url, title, salary, description, location, site, strategy, discovered_at, "
                "full_description, application_url, detail_scraped_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (url, title, salary, description, location_str, site_label, strategy, now,
                 full_description, apply_url, detail_scraped_at),
            )
            new += 1
        except sqlite3.IntegrityError:
            existing += 1

    conn.commit()
    return new, existing


# -- Single search execution -------------------------------------------------

def _run_one_search(
    search: dict,
    sites: list[str],
    results_per_site: int,
    hours_old: int,
    proxy_config: dict | None,
    defaults: dict,
    max_retries: int,
    accept_locs: list[str],
    reject_locs: list[str],
    glassdoor_map: dict,
) -> dict:
    """Run a single search query and store results in DB."""
    s = search
    label = f"\"{s['query']}\" in {s['location']} {'(remote)' if s.get('remote') else ''}"
    if "tier" in s:
        label += f" [tier {s['tier']}]"

    # Split sites: Glassdoor needs simplified location, others use original
    gd_location = glassdoor_map.get(s["location"], s["location"].split(",")[0])
    has_glassdoor = "glassdoor" in sites
    other_sites = [si for si in sites if si != "glassdoor"]

    all_dfs = []

    # Run non-Glassdoor sites with original location
    if other_sites:
        kwargs = {
            "site_name": other_sites,
            "search_term": s["query"],
            "location": s["location"],
            "results_wanted": results_per_site,
            "hours_old": hours_old,
            "description_format": "markdown",
            "country_indeed": defaults.get("country_indeed", "usa"),
            "verbose": 0,
        }
        if s.get("remote"):
            kwargs["is_remote"] = True
        if proxy_config:
            kwargs["proxies"] = [proxy_config["jobspy"]]
        if "linkedin" in other_sites:
            kwargs["linkedin_fetch_description"] = True
        if "zip_recruiter" in other_sites:  # local patch, BUGS.md #27
            kwargs["fetch_description"] = True
        try:
            df = _scrape_with_retry(kwargs, max_retries=max_retries)
            all_dfs.append(df)
        except Exception as e:
            log.error("[%s] (non-gd): %s", label, e)

    # Run Glassdoor separately with simplified location
    if has_glassdoor:
        gd_kwargs = {
            "site_name": ["glassdoor"],
            "search_term": s["query"],
            "location": gd_location,
            "results_wanted": results_per_site,
            "hours_old": hours_old,
            "description_format": "markdown",
            "verbose": 0,
        }
        if s.get("remote"):
            gd_kwargs["is_remote"] = True
        if proxy_config:
            gd_kwargs["proxies"] = [proxy_config["jobspy"]]
        try:
            gd_df = _scrape_with_retry(gd_kwargs, max_retries=max_retries)
            all_dfs.append(gd_df)
        except Exception as e:
            log.error("[%s] (glassdoor): %s", label, e)

    if not all_dfs:
        log.error("[%s]: all sites failed", label)
        return {"new": 0, "existing": 0, "errors": 1, "filtered": 0, "total": 0, "label": label}

    import pandas as pd
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        df = pd.concat(all_dfs, ignore_index=True) if len(all_dfs) > 1 else all_dfs[0]

    if len(df) == 0:
        log.info("[%s] 0 results", label)
        return {"new": 0, "existing": 0, "errors": 0, "filtered": 0, "total": 0, "label": label}

    # Filter by location before storing
    before = len(df)
    # Local patch: honour JobSpy's is_remote flag (location is often the employer's
    # city, e.g. "Columbus, OH" for a remote job) -- same "(Remote)" suffix the
    # store step adds, applied before filtering instead of after.
    def _loc_for_filter(row):
        loc = str(row.get("location", "")) if str(row.get("location", "")) != "nan" else None
        if row.get("is_remote") is True:
            loc = f"{loc} (Remote)" if loc else "Remote"
        return loc
    df = df[df.apply(lambda row: _location_ok(
        _loc_for_filter(row), accept_locs, reject_locs,
    ), axis=1)]
    # Local patch: drop titles matching exclude_titles
    from applypilot.title_filter import load_patterns, excluded_by
    _tp = load_patterns()
    if _tp and len(df):
        df = df[df.apply(lambda row: not excluded_by(
            str(row.get("title", "")) if str(row.get("title", "")) != "nan" else None, _tp,
        ), axis=1)]
    # Local patch: drop jobs whose posted pay tops out below min_salary
    from applypilot.salary import load_floor, jobspy_annual_max, discovery_below_floor
    _floor = load_floor()
    wage_dropped = 0
    if _floor and len(df):
        def _low(row):
            d = row.get("description")
            d = str(d) if d is not None and str(d) != "nan" else None
            return discovery_below_floor(jobspy_annual_max(row), d, floor=_floor) is not None
        _mask = df.apply(_low, axis=1)
        wage_dropped = int(_mask.sum())
        df = df[~_mask]
    filtered = before - len(df) - wage_dropped

    conn = get_connection()
    new, existing = store_jobspy_results(conn, df, s["query"])

    msg = f"[{label}] {before} results -> {new} new, {existing} dupes"
    if filtered:
        msg += f", {filtered} filtered (location/title)"
    if wage_dropped:
        msg += f", {wage_dropped} below wage floor"
    log.info(msg)

    return {"new": new, "existing": existing, "errors": 0, "filtered": filtered, "total": before, "label": label}


# -- Single query search -----------------------------------------------------

def search_jobs(
    query: str,
    location: str,
    sites: list[str] | None = None,
    remote_only: bool = False,
    results_per_site: int = 50,
    hours_old: int = 72,
    proxy: str | None = None,
    country_indeed: str = "usa",
) -> dict:
    """Run a single job search via JobSpy and store results in DB."""
    if sites is None:
        sites = ["indeed", "linkedin", "zip_recruiter"]

    proxy_config = parse_proxy(proxy) if proxy else None

    log.info("Search: \"%s\" in %s | sites=%s | remote=%s", query, location, sites, remote_only)

    kwargs = {
        "site_name": sites,
        "search_term": query,
        "location": location,
        "results_wanted": results_per_site,
        "hours_old": hours_old,
        "description_format": "markdown",
        "country_indeed": country_indeed,
        "verbose": 2,
    }

    if remote_only:
        kwargs["is_remote"] = True

    if proxy_config:
        kwargs["proxies"] = [proxy_config["jobspy"]]

    if "linkedin" in sites:
        kwargs["linkedin_fetch_description"] = True
    if "zip_recruiter" in sites:  # local patch, BUGS.md #27
        kwargs["fetch_description"] = True

    try:
        df = scrape_jobs(**kwargs)
    except Exception as e:
        log.error("JobSpy search failed: %s", e)
        return {"error": str(e), "total": 0, "new": 0, "existing": 0}

    total = len(df)
    log.info("JobSpy returned %d results", total)

    if total == 0:
        return {"total": 0, "new": 0, "existing": 0}

    if "site" in df.columns:
        site_counts = df["site"].value_counts()
        for site, count in site_counts.items():
            log.info("  %s: %d", site, count)

    conn = init_db()
    new, existing = store_jobspy_results(conn, df, query)
    log.info("Stored: %d new, %d already in DB", new, existing)

    db_total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE detail_scraped_at IS NULL").fetchone()[0]
    log.info("DB total: %d jobs, %d pending detail scrape", db_total, pending)

    return {"total": total, "new": new, "existing": existing}


# -- Full crawl (all queries x all locations) --------------------------------

def _full_crawl(
    search_cfg: dict,
    tiers: list[int] | None = None,
    locations: list[str] | None = None,
    sites: list[str] | None = None,
    results_per_site: int = 100,
    hours_old: int = 72,
    proxy: str | None = None,
    max_retries: int = 2,
) -> dict:
    """Run all search queries from search config across all locations."""
    if sites is None:
        sites = ["indeed", "linkedin", "zip_recruiter"]

    # Build search combinations from config
    queries = search_cfg.get("queries", [])
    locs = search_cfg.get("locations", [])
    defaults = search_cfg.get("defaults", {})
    glassdoor_map = search_cfg.get("glassdoor_location_map", {})
    accept_locs, reject_locs = _load_location_config(search_cfg)

    if tiers:
        queries = [q for q in queries if q.get("tier") in tiers]
    if locations:
        locs = [loc for loc in locs if loc.get("label") in locations]

    searches = []
    for q in queries:
        for loc in locs:
            searches.append({
                "query": q["query"],
                "location": loc["location"],
                "remote": loc.get("remote", False),
                "tier": q.get("tier", 0),
            })

    proxy_config = parse_proxy(proxy) if proxy else None

    log.info("Full crawl: %d search combinations", len(searches))
    log.info("Sites: %s | Results/site: %d | Hours old: %d",
             ", ".join(sites), results_per_site, hours_old)

    # Ensure DB schema is ready
    init_db()

    total_new = 0
    total_existing = 0
    total_errors = 0
    completed = 0

    # Local patch #37: rotate through searches across runs
    all_searches = len(searches)
    per_run = int(rotation_settings(search_cfg).get("searches_per_run") or 0)
    ledger = get_connection()
    if per_run > 0:
        searches = pick_searches(ledger, searches, per_run)
        cycle = -(-all_searches // per_run)
        log.info("Rotation: %d of %d searches this run (full cycle every %d runs)",
                 len(searches), all_searches, cycle)
        for s in searches:
            log.info("  - %s", search_key(s))

    rot = rotation_settings(search_cfg)
    for s in searches:
        h_old = hours_old
        if per_run > 0 and rot.get("catch_up", True):
            h_old = search_hours_old(ledger, s, hours_old, int(rot.get("max_hours_old") or hours_old))
            if h_old != hours_old:
                log.info("[%s] last searched >%dh ago: hours_old %d -> %d",
                         search_key(s), hours_old, hours_old, h_old)
        result = _run_one_search(
            s, sites, results_per_site, h_old,
            proxy_config, defaults, max_retries,
            accept_locs, reject_locs, glassdoor_map,
        )
        try:
            record_search(ledger, s, result)
        except sqlite3.Error as e:
            log.warning("Could not record search %s: %s", search_key(s), e)
        completed += 1
        total_new += result["new"]
        total_existing += result["existing"]
        total_errors += result["errors"]

        if completed % 5 == 0 or completed == len(searches):
            log.info("Progress: %d/%d queries done (%d new, %d dupes, %d errors)",
                     completed, len(searches), total_new, total_existing, total_errors)

    # Final stats
    conn = get_connection()
    db_total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    log.info("Full crawl complete: %d new | %d dupes | %d errors | %d total in DB",
             total_new, total_existing, total_errors, db_total)

    return {
        "new": total_new,
        "existing": total_existing,
        "errors": total_errors,
        "db_total": db_total,
        "queries": len(searches),
        "queries_total": all_searches,
    }


# -- LOCAL PATCH #37: search rotation ---------------------------------------
# Each discover runs only `jobspy.searches_per_run` of the query x location
# searches: never-searched first (by tier, then config order), then the one
# searched longest ago. Searches that fail 3+ times in a row back off 1, 2, 4
# ... up to 14 days (same ledger pattern as Workday's boards_per_run). Spreads
# requests across runs instead of bursting every board with every search.
# searches_per_run: 0 = original behaviour (every search every run).

SEARCH_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS jobspy_searches (
    search_key TEXT PRIMARY KEY,
    query TEXT,
    location TEXT,
    remote INTEGER,
    last_checked_at TEXT,
    last_status TEXT,
    last_error TEXT,
    last_found INTEGER,
    last_new INTEGER,
    fail_count INTEGER NOT NULL DEFAULT 0
);
"""

DEFAULT_ROTATION = {"searches_per_run": 0, "max_hours_old": 168, "catch_up": True}


def rotation_settings(search_cfg: dict | None = None) -> dict:
    if search_cfg is None:
        search_cfg = config.load_search_config() or {}
    out = dict(DEFAULT_ROTATION)
    out.update({k: v for k, v in (search_cfg.get("jobspy") or {}).items() if v is not None})
    return out


def search_key(s: dict) -> str:
    return f"{s['query']}|{s['location']}|{'remote' if s.get('remote') else 'onsite'}"


def _search_backoff(fail_count: int) -> float:
    return 0.0 if fail_count < 3 else min(2 ** (fail_count - 3), 14) * 86400.0


def _iso_ts(value: str | None) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp() if value else None
    except ValueError:
        return None


def pick_searches(conn: sqlite3.Connection, searches: list[dict], n: int,
                  now: float | None = None) -> list[dict]:
    """Up to n due searches: never-run first (tier, config order), then oldest."""
    now = time.time() if now is None else now
    conn.executescript(SEARCH_LEDGER_SQL)
    rows = {r[0]: r for r in conn.execute(
        "SELECT search_key, last_checked_at, fail_count FROM jobspy_searches")}
    due = []
    for i, s in enumerate(searches):
        row = rows.get(search_key(s))
        last = _iso_ts(row[1]) if row else None
        if last is None:
            when = float("-inf")
        else:
            when = last + _search_backoff(row[2] or 0)
            if when > now:
                continue
        due.append((when, s.get("tier", 0), i))
    due.sort()
    picked = [searches[i] for _, _, i in due]
    return picked[:n] if n > 0 else picked


def search_hours_old(conn: sqlite3.Connection, s: dict, hours_old: int,
                     max_hours_old: int, now: float | None = None) -> int:
    """hours_old widened to cover the gap since this search last succeeded.

    Never-run searches and recent ones use the configured hours_old; a search
    last run 4 days ago asks for ~4.5 days, capped at max_hours_old.
    """
    now = time.time() if now is None else now
    conn.executescript(SEARCH_LEDGER_SQL)
    row = conn.execute(
        "SELECT last_checked_at FROM jobspy_searches WHERE search_key = ? AND last_status = 'ok'",
        (search_key(s),)).fetchone()
    last = _iso_ts(row[0]) if row else None
    if last is None:
        return hours_old
    gap = int((now - last) / 3600) + 12
    return max(hours_old, min(gap, max(hours_old, max_hours_old)))


def record_search(conn: sqlite3.Connection, s: dict, result: dict) -> None:
    conn.executescript(SEARCH_LEDGER_SQL)
    now = datetime.now(timezone.utc).isoformat()
    ok = not result.get("errors")
    conn.execute(
        "INSERT INTO jobspy_searches (search_key, query, location, remote, last_checked_at, "
        "last_status, last_error, last_found, last_new, fail_count) VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(search_key) DO UPDATE SET last_checked_at=excluded.last_checked_at, "
        "last_status=excluded.last_status, last_error=excluded.last_error, "
        "last_found=excluded.last_found, last_new=excluded.last_new, "
        "fail_count=CASE WHEN excluded.last_status='ok' THEN 0 ELSE jobspy_searches.fail_count + 1 END",
        (search_key(s), s["query"], s["location"], int(bool(s.get("remote"))), now,
         "ok" if ok else "error", None if ok else str(result.get("error") or "search failed")[:500],
         result.get("total"), result.get("new"), 0 if ok else 1))
    conn.commit()


# -- Public entry point ------------------------------------------------------

def run_discovery(cfg: dict | None = None) -> dict:
    """Main entry point for JobSpy-based job discovery.

    Loads search queries and locations from the user's search config YAML,
    then runs a full crawl across all configured job boards.

    Args:
        cfg: Override the search configuration dict. If None, loads from
             the user's searches.yaml file.

    Returns:
        Dict with stats: new, existing, errors, db_total, queries.
    """
    if cfg is None:
        cfg = config.load_search_config()

    if not cfg:
        log.warning("No search configuration found. Run `applypilot init` to create one.")
        return {"new": 0, "existing": 0, "errors": 0, "db_total": 0, "queries": 0}

    proxy = cfg.get("proxy")
    sites = cfg.get("sites")
    results_per_site = cfg.get("defaults", {}).get("results_per_site", 100)
    hours_old = cfg.get("defaults", {}).get("hours_old", 72)
    tiers = cfg.get("tiers")
    locations = cfg.get("location_labels")

    return _full_crawl(
        search_cfg=cfg,
        tiers=tiers,
        locations=locations,
        sites=sites,
        results_per_site=results_per_site,
        hours_old=hours_old,
        proxy=proxy,
    )
