"""Workday ATS direct API scraper: searches employer career portals.

Scrapes Workday-powered career sites (TD, RBC, NVIDIA, Salesforce, etc.)
via the undocumented CXS JSON API. Zero LLM, zero browser -- pure HTTP.

Employer registry is loaded from config/employers.yaml instead of being
hardcoded. Supports sequential search + detail fetching with proxy.
"""

import json
import logging
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html.parser import HTMLParser

import yaml

from applypilot import config
from applypilot.config import CONFIG_DIR
from applypilot.database import get_connection, init_db

log = logging.getLogger(__name__)


# -- Employer registry from YAML --------------------------------------------

def user_employers_path():
    """Local patch: user's own Workday sites live in ~/.applypilot/employers.yaml."""
    return config.APP_DIR / "employers.yaml"


def board_key(employer: dict) -> str:
    """'https://NVIDIA.wd5.myworkdayjobs.com' + 'Site' -> 'nvidia.wd5.myworkdayjobs.com/site'."""
    host = re.sub(r"^https?://", "", employer.get("base_url", "")).strip("/")
    return f"{host}/{employer.get('site_id', '')}".lower()


def load_employers() -> dict:
    """Load the Workday employer registry.

    Local patch: merges the packaged config/employers.yaml with the user's
    ~/.applypilot/employers.yaml (written by `applypilot workday import`).
    A site listed in both is kept once (packaged entry wins). Entries with
    `enabled: false` are dropped.
    """
    employers: dict = {}
    seen: set[str] = set()
    for path in (CONFIG_DIR / "employers.yaml", user_employers_path()):
        if not path.exists():
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for key, emp in (data.get("employers") or {}).items():
            if not isinstance(emp, dict) or emp.get("enabled") is False:
                continue
            if not all(emp.get(k) for k in ("tenant", "site_id", "base_url")):
                log.warning("employers.yaml %s: entry '%s' needs tenant, site_id and base_url", path, key)
                continue
            bk = board_key(emp)
            if bk in seen or key in employers:
                continue
            seen.add(bk)
            employers[key] = emp
    if not employers:
        log.warning("No Workday employers found in %s or %s", CONFIG_DIR / "employers.yaml", user_employers_path())
    return employers


# -- Location filtering from search config -----------------------------------

def _load_location_filter(search_cfg: dict | None = None):
    """Load location accept/reject lists from search config."""
    if search_cfg is None:
        search_cfg = config.load_search_config()

    accept = search_cfg.get("location_accept", [])
    reject = search_cfg.get("location_reject_non_remote", [])
    return accept, reject


# -- Location derivation (local patch) ---------------------------------------
# Some tenants (e.g. Thomson Reuters, Moderna) leave `locationsText` empty in
# search results. Fall back to the externalPath segment + bulletFields, and
# append remoteType. Detail fetch later overwrites with the precise location.

_REQ_ID_RE = re.compile(r"^(JREQ|JR|REQ|R)[-_]?\d+([-_]\d+)?$", re.I)


def _path_location(external_path: str) -> str:
    """'/job/India-Bengaluru-Karnataka/Title_JREQ1' -> 'India Bengaluru Karnataka'."""
    m = re.match(r"^/job/([^/]+)/", external_path or "")
    if not m:
        return ""
    return " - ".join(p.replace("-", " ").strip() for p in m.group(1).split("---"))


def _append_remote_type(loc: str, remote_type: str | None) -> str:
    if remote_type and remote_type.lower() not in loc.lower():
        return f"{loc} ({remote_type})" if loc else remote_type
    return loc


def _derive_location(posting: dict) -> str:
    """Best-effort location string for a search-result posting."""
    loc = (posting.get("locationsText") or "").strip()
    if not loc:
        parts: list[str] = []
        path_loc = _path_location(posting.get("externalPath", ""))
        if path_loc:
            parts.append(path_loc)
        bullets = [
            b.strip() for b in (posting.get("bulletFields") or [])
            if isinstance(b, str) and b.strip() and not _REQ_ID_RE.match(b.strip())
        ]
        if bullets:
            parts.append(", ".join(bullets))
        loc = " | ".join(parts)
    return _append_remote_type(loc, posting.get("remoteType"))


def _detail_location(info: dict) -> str:
    """Precise location from jobPostingInfo: primary + additional + remoteType."""
    locs: list[str] = []
    primary = info.get("location") or (info.get("jobRequisitionLocation") or {}).get("descriptor")
    if primary:
        locs.append(primary)
    for extra in info.get("additionalLocations") or []:
        if extra and extra not in locs:
            locs.append(extra)
    return _append_remote_type("; ".join(locs), info.get("remoteType"))


def _location_ok(location: str | None, accept: list[str], reject: list[str]) -> bool:
    """Check if a job location passes the user's location filter."""
    if not location:
        return True

    loc = location.lower()

    if any(r in loc for r in ("remote", "anywhere", "work from home", "wfh", "distributed")):
        return True

    # Local patch: multi-location postings ("A; B; C" or "path | bullets")
    # pass if ANY single location passes reject-then-accept.
    segments = [s.strip() for s in re.split(r"[;|]", loc) if s.strip()] or [loc]
    for seg in segments:
        if any(r.lower() in seg for r in reject):
            continue
        if any(a.lower() in seg for a in accept):
            return True

    return False


# -- HTML stripper -----------------------------------------------------------

class _HTMLStripper(HTMLParser):
    """Strip HTML tags, keep text content."""

    def __init__(self):
        super().__init__()
        self._parts: list[str] = []
        self._skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip = True
        elif tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = False
        elif tag in ("p", "div", "li", "tr"):
            self._parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self._parts.append(data)

    def get_text(self) -> str:
        text = "".join(self._parts)
        text = re.sub(r"[^\S\n]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def strip_html(html: str) -> str:
    """Convert HTML to plain text."""
    if not html:
        return ""
    stripper = _HTMLStripper()
    stripper.feed(html)
    return stripper.get_text()


# -- Proxy -------------------------------------------------------------------

_opener = None


def setup_proxy(proxy_str: str | None) -> None:
    """Configure a global urllib opener with proxy support."""
    global _opener
    if not proxy_str:
        _opener = urllib.request.build_opener()
        return

    parts = proxy_str.split(":")
    if len(parts) == 4:
        host, port, user, passwd = parts
        proxy_url = f"http://{user}:{passwd}@{host}:{port}"
    elif len(parts) == 2:
        proxy_url = f"http://{parts[0]}:{parts[1]}"
    else:
        log.warning("Proxy format not recognized: %s (expected host:port:user:pass or host:port)", proxy_str)
        _opener = urllib.request.build_opener()
        return

    proxy_handler = urllib.request.ProxyHandler({
        "http": proxy_url,
        "https": proxy_url,
    })
    _opener = urllib.request.build_opener(proxy_handler)
    log.info("Proxy configured: %s:%s", parts[0], parts[1])


def _urlopen(req, timeout=30):
    """Open a URL using the configured opener (with or without proxy)."""
    if _opener:
        return _opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


# -- Pacing + rate limits (local patch) --------------------------------------
# Workday sits behind Cloudflare and answers 429 per IP when hit too fast.
# Every API call waits REQUEST_GAP seconds after the previous one (across
# threads); a 429 is retried once after RETRY_AFTER seconds, then raised as
# RateLimited so the rotation can stop the round.

class RateLimited(Exception):
    """Workday answered 429 Too Many Requests twice in a row."""


_pace = {"gap": 1.2, "retry_after": 10.0}
_pace_lock = threading.Lock()
_last_request = 0.0


def configure_pacing(gap: float | None = None, retry_after: float | None = None) -> None:
    if gap is not None:
        _pace["gap"] = max(0.0, float(gap))
    if retry_after is not None:
        _pace["retry_after"] = max(0.0, float(retry_after))


def _paced(call):
    global _last_request
    for attempt in (1, 2):
        with _pace_lock:
            wait = _last_request + _pace["gap"] - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_request = time.monotonic()
        try:
            return call()
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            if attempt == 1:
                log.info("Workday 429, waiting %.0fs before one retry", _pace["retry_after"])
                time.sleep(_pace["retry_after"])
                continue
            raise RateLimited(f"429 Too Many Requests for {e.url}") from e


# -- Workday API -------------------------------------------------------------

def workday_search(employer: dict, search_text: str, limit: int = 20, offset: int = 0) -> dict:
    """Search jobs via Workday CXS API. Returns JSON with total + jobPostings."""
    url = f"{employer['base_url']}/wday/cxs/{employer['tenant']}/{employer['site_id']}/jobs"
    payload = json.dumps({
        "appliedFacets": {},
        "limit": limit,
        "offset": offset,
        "searchText": search_text,
    }).encode()

    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")

    def call():
        with _urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    return _paced(call)


def workday_detail(employer: dict, external_path: str) -> dict:
    """Fetch full job detail via Workday CXS API."""
    url = f"{employer['base_url']}/wday/cxs/{employer['tenant']}/{employer['site_id']}{external_path}"

    req = urllib.request.Request(url)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")

    def call():
        with _urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    return _paced(call)


# -- Search + paginate -------------------------------------------------------

def search_employer(
    employer_key: str,
    employer: dict,
    search_text: str,
    location_filter: bool = True,
    max_results: int = 0,
    accept_locs: list[str] | None = None,
    reject_locs: list[str] | None = None,
    max_pages: int = 25,
) -> list[dict]:
    """Search an employer, paginate through all results, optionally filter by location.

    Local patch: a 429 (RateLimited) or a failure on the first page is raised
    so the caller can record it; a failure on a later page keeps what was found.
    """
    log.info("%s: searching \"%s\"...", employer["name"], search_text)

    all_jobs: list[dict] = []
    offset = 0
    page_size = 20  # Workday rejects limit > 20 with HTTP 400
    total = None

    while True:
        try:
            data = workday_search(employer, search_text, limit=page_size, offset=offset)
        except RateLimited:
            raise
        except Exception as e:
            log.error("%s: API error at offset %d: %s", employer["name"], offset, e)
            if offset == 0:
                raise
            break

        if total is None:
            total = data.get("total", 0)
            log.info("%s: %d total results", employer["name"], total)

        postings = data.get("jobPostings", [])
        if not postings:
            break

        from applypilot.title_filter import excluded_by  # local patch: exclude_titles
        for j in postings:
            if excluded_by(j.get("title")):
                continue
            loc = _derive_location(j)
            if location_filter and accept_locs is not None and reject_locs is not None:
                if not _location_ok(loc, accept_locs, reject_locs):
                    continue

            all_jobs.append({
                "title": j.get("title", ""),
                "location": loc,
                "posted": j.get("postedOn", ""),
                "external_path": j.get("externalPath", ""),
                "employer_key": employer_key,
                "employer_name": employer["name"],
            })

        offset += page_size
        page_num = offset // page_size
        if offset >= total:
            break
        if page_num >= max_pages:
            log.info("%s: capped at %d pages (%d results scanned)", employer["name"], max_pages, offset)
            break
        if max_results and len(all_jobs) >= max_results:
            all_jobs = all_jobs[:max_results]
            break

    log.info("%s: %d jobs found%s", employer["name"], len(all_jobs),
             " (filtered)" if location_filter else "")
    return all_jobs


# -- Fetch details -----------------------------------------------------------

def _fetch_one_detail(employer: dict, job: dict) -> dict:
    """Fetch detail for a single job."""
    try:
        detail = workday_detail(employer, job["external_path"])
        info = detail.get("jobPostingInfo", {})

        raw_desc = info.get("jobDescription", "")
        job["full_description"] = strip_html(raw_desc)
        job["apply_url"] = info.get("externalUrl", "")
        job["job_req_id"] = info.get("jobReqId", "")
        job["time_type"] = info.get("timeType", "")
        job["remote_type"] = info.get("remoteType", "")
        detail_loc = _detail_location(info)
        if detail_loc:
            job["location"] = detail_loc
        # Local patch: imported sites only know the tenant; use Workday's own company name
        org = (detail.get("hiringOrganization") or {}).get("name")
        if org and employer.get("name_auto"):
            job["employer_name"] = org

    except RateLimited:
        raise
    except Exception as e:
        job["full_description"] = ""
        job["apply_url"] = ""
        job["detail_error"] = str(e)

    return job


def fetch_details(employer: dict, jobs: list[dict]) -> list[dict]:
    """Fetch full description + apply URL for each job sequentially."""
    log.info("%s: fetching details for %d jobs...", employer["name"], len(jobs))

    completed = 0
    errors = 0
    t0 = time.time()

    for job in jobs:
        _fetch_one_detail(employer, job)
        completed += 1
        if "detail_error" in job:
            errors += 1

        if completed % 20 == 0 or completed == len(jobs):
            elapsed = time.time() - t0
            rate = completed / elapsed if elapsed > 0 else 0
            log.info("%s: %d/%d (%d errors) [%.1f jobs/sec]",
                     employer["name"], completed, len(jobs), errors, rate)

    elapsed = time.time() - t0
    log.info("%s: done in %.1fs (%.1f jobs/sec)", employer["name"], elapsed, len(jobs) / elapsed if elapsed > 0 else 0)
    return jobs


# -- DB storage --------------------------------------------------------------

def _fallback_url(employer: dict, external_path: str) -> str:
    return f"{employer['base_url']}/{employer['site_id']}{external_path}"


def store_results(conn: sqlite3.Connection, jobs: list[dict], employers: dict,
                  skipped: list[str] | None = None) -> tuple[int, int]:
    """Store corporate jobs in DB. Returns (new, existing).

    Local patch: URLs dropped by the wage floor are appended to `skipped`.
    """
    now = datetime.now(timezone.utc).isoformat()
    new = 0
    existing = 0

    for job in jobs:
        url = job.get("apply_url", "")
        if not url:
            emp = employers.get(job.get("employer_key", ""), {})
            if emp and job.get("external_path"):
                url = _fallback_url(emp, job["external_path"])
        if not url:
            continue

        description = job.get("full_description", "")
        short_desc = description[:500] if description else None
        full_description = description if len(description) > 200 else None
        detail_scraped_at = now if full_description else None
        detail_error = job.get("detail_error")

        site = job.get("employer_name", "Corporate")
        strategy = "workday_api"

        # Local patch: pull pay range out of the description
        from applypilot.salary import extract_salary
        sal = extract_salary(description) or {}
        # Local patch: skip jobs whose posted pay tops out below min_salary
        from applypilot.salary import load_floor
        _floor = load_floor()
        if _floor and sal.get("max") is not None and sal["max"] < _floor:
            log.debug("Below wage floor ($%s): %s", f"{sal['max']:,}", job.get("title"))
            if skipped is not None:
                skipped.append(url)
            continue

        try:
            conn.execute(
                "INSERT INTO jobs (url, title, salary, salary_min, salary_max, salary_period, "
                "description, location, site, strategy, "
                "discovered_at, full_description, application_url, detail_scraped_at, detail_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (url, job.get("title"), sal.get("text"), sal.get("min"), sal.get("max"), sal.get("period"),
                 short_desc, job.get("location"),
                 site, strategy, now, full_description, url, detail_scraped_at, detail_error),
            )
            new += 1
        except sqlite3.IntegrityError:
            existing += 1

    conn.commit()
    return new, existing


def _process_one(
    employer_key: str,
    employers: dict,
    search_text: str,
    location_filter: bool,
    accept_locs: list[str],
    reject_locs: list[str],
) -> dict:
    """Search one employer, fetch details, store results."""
    emp = employers[employer_key]

    try:
        jobs = search_employer(
            employer_key, emp, search_text,
            location_filter=location_filter,
            accept_locs=accept_locs,
            reject_locs=reject_locs,
        )
    except Exception as e:
        log.error("%s: ERROR searching '%s': %s", emp["name"], search_text, e)
        return {"employer": emp["name"], "query": search_text,
                "found": 0, "new": 0, "existing": 0, "error": str(e)}

    if not jobs:
        return {"employer": emp["name"], "query": search_text,
                "found": 0, "new": 0, "existing": 0}

    try:
        jobs = fetch_details(emp, jobs)
    except Exception as e:
        log.error("%s: ERROR fetching details for '%s': %s", emp["name"], search_text, e)

    conn = get_connection()
    new, existing = store_results(conn, jobs, employers)
    log.info("%s: %d new, %d already in DB", emp["name"], new, existing)

    return {"employer": emp["name"], "query": search_text,
            "found": len(jobs), "new": new, "existing": existing}


# -- Main orchestrator -------------------------------------------------------

def scrape_employers(
    search_text: str,
    employers: dict,
    employer_keys: list[str] | None = None,
    location_filter: bool = True,
    max_results: int = 0,
    accept_locs: list[str] | None = None,
    reject_locs: list[str] | None = None,
    workers: int = 1,
) -> dict:
    """Run full scrape: search -> filter -> detail -> store.

    Sequential by default. When workers > 1, processes employers in parallel
    using ThreadPoolExecutor.
    """
    if employer_keys is None:
        employer_keys = list(employers.keys())

    if accept_locs is None:
        accept_locs = []
    if reject_locs is None:
        reject_locs = []

    # Ensure DB schema
    init_db()

    total_new = 0
    total_existing = 0
    total_found = 0
    errors = 0
    t0 = time.time()

    valid_keys = [k for k in employer_keys if k in employers]

    if workers > 1 and len(valid_keys) > 1:
        # Parallel mode
        completed = 0
        with ThreadPoolExecutor(max_workers=min(workers, len(valid_keys))) as pool:
            futures = {
                pool.submit(
                    _process_one, key, employers, search_text,
                    location_filter, accept_locs, reject_locs,
                ): key
                for key in valid_keys
            }
            for future in as_completed(futures):
                result = future.result()
                completed += 1
                total_new += result["new"]
                total_existing += result["existing"]
                total_found += result["found"]
                if "error" in result:
                    errors += 1

                if completed % 10 == 0 or completed == len(valid_keys):
                    elapsed = time.time() - t0
                    log.info("[%s] Progress: %d/%d employers (%d new, %d dupes, %d errors) [%.0fs]",
                             search_text, completed, len(valid_keys), total_new, total_existing, errors, elapsed)
    else:
        # Sequential mode (default)
        completed = 0
        for key in valid_keys:
            result = _process_one(
                key, employers, search_text,
                location_filter, accept_locs, reject_locs,
            )
            completed += 1
            total_new += result["new"]
            total_existing += result["existing"]
            total_found += result["found"]
            if "error" in result:
                errors += 1

            if completed % 10 == 0 or completed == len(valid_keys):
                elapsed = time.time() - t0
                log.info("[%s] Progress: %d/%d employers (%d new, %d dupes, %d errors) [%.0fs]",
                         search_text, completed, len(valid_keys), total_new, total_existing, errors, elapsed)

    elapsed = time.time() - t0
    log.info("[%s] Done: %d found, %d new, %d dupes in %.0fs",
             search_text, total_found, total_new, total_existing, elapsed)

    return {"found": total_found, "new": total_new, "existing": total_existing}


# -- Rotation ledger (local patch) -------------------------------------------
# Each run searches only `workday.boards_per_run` sites: never-searched sites
# first, then the one checked longest ago. Sites that fail 3+ times in a row
# back off 1, 2, 4 ... up to 14 days. A 429 stops the round; the sites not
# reached keep their place in the queue.

LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS workday_boards (
    board TEXT PRIMARY KEY,
    employer_key TEXT,
    last_checked_at TEXT,
    last_status TEXT,
    last_error TEXT,
    last_found INTEGER,
    last_new INTEGER,
    fail_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS workday_seen (
    url TEXT PRIMARY KEY,
    seen_at TEXT,
    reason TEXT
);
"""

DEFAULT_WORKDAY = {
    "boards_per_run": 5,
    "quote_queries": True,
    "max_pages": 10,
    "request_gap_seconds": 1.2,
    "retry_after_seconds": 10,
}


def workday_settings(search_cfg: dict | None = None) -> dict:
    if search_cfg is None:
        search_cfg = config.load_search_config()
    out = dict(DEFAULT_WORKDAY)
    out.update({k: v for k, v in (search_cfg.get("workday") or {}).items() if v is not None})
    return out


def ensure_ledger(conn: sqlite3.Connection) -> None:
    conn.executescript(LEDGER_SQL)


def backoff_seconds(fail_count: int) -> float:
    if fail_count < 3:
        return 0.0
    return min(2 ** (fail_count - 3), 14) * 86400.0


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def ledger_rows(conn: sqlite3.Connection) -> dict[str, sqlite3.Row | tuple]:
    ensure_ledger(conn)
    cur = conn.execute(
        "SELECT board, employer_key, last_checked_at, last_status, last_error, "
        "last_found, last_new, fail_count FROM workday_boards")
    cols = [d[0] for d in cur.description]
    return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def pick_boards(conn: sqlite3.Connection, employers: dict, n: int, now: float | None = None) -> list[str]:
    """Return up to n employer keys that are due, oldest check first."""
    now = time.time() if now is None else now
    rows = ledger_rows(conn)
    due: list[tuple[float, int, str]] = []
    seen: set[str] = set()
    for i, (key, emp) in enumerate(employers.items()):
        bk = board_key(emp)
        if bk in seen:
            continue
        seen.add(bk)
        row = rows.get(bk)
        last = _ts(row["last_checked_at"]) if row else None
        if last is None:
            when = float("-inf")
        else:
            when = last + backoff_seconds(row["fail_count"] or 0)
            if when > now:
                continue
        due.append((when, i, key))
    due.sort()
    return [key for _, _, key in due[:n]] if n > 0 else [key for _, _, key in due]


def record_board(conn: sqlite3.Connection, key: str, employer: dict, *, ok: bool,
                 found: int | None = None, new: int | None = None, error: str | None = None,
                 status: str | None = None) -> None:
    ensure_ledger(conn)
    now = datetime.now(timezone.utc).isoformat()
    if ok:
        conn.execute(
            "INSERT INTO workday_boards (board, employer_key, last_checked_at, last_status, last_error, "
            "last_found, last_new, fail_count) VALUES (?, ?, ?, 'ok', NULL, ?, ?, 0) "
            "ON CONFLICT(board) DO UPDATE SET employer_key=excluded.employer_key, "
            "last_checked_at=excluded.last_checked_at, last_status='ok', last_error=NULL, "
            "last_found=excluded.last_found, last_new=excluded.last_new, fail_count=0",
            (board_key(employer), key, now, found, new))
    else:
        conn.execute(
            "INSERT INTO workday_boards (board, employer_key, last_checked_at, last_status, last_error, fail_count) "
            "VALUES (?, ?, ?, ?, ?, 1) "
            "ON CONFLICT(board) DO UPDATE SET employer_key=excluded.employer_key, "
            "last_checked_at=excluded.last_checked_at, last_status=excluded.last_status, "
            "last_error=excluded.last_error, fail_count=workday_boards.fail_count + 1",
            (board_key(employer), key, now, status or "error", (error or "")[:500]))
    conn.commit()


def quote_query(query: str) -> str:
    """Workday matches any word of an unquoted query; quotes make it a phrase."""
    q = query.replace('"', "").strip()
    return f'"{q}"' if q else ""


def _known(conn: sqlite3.Connection, employer: dict, job: dict) -> bool:
    url = _fallback_url(employer, job["external_path"])
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE url = ? COLLATE NOCASE OR application_url = ? COLLATE NOCASE "
        "UNION ALL SELECT 1 FROM workday_seen WHERE url = ? COLLATE NOCASE LIMIT 1",
        (url, url, url)).fetchone()
    return row is not None


def scan_board(conn: sqlite3.Connection, key: str, employers: dict, queries: list[str], *,
               location_filter: bool, accept_locs: list[str], reject_locs: list[str],
               max_pages: int) -> dict:
    """Search one site for every query, fetch details for unseen hits, store them.

    Raises RateLimited (after storing whatever details already came back) and
    any first-page search error.
    """
    emp = employers[key]
    hits: dict[str, dict] = {}
    for q in queries:
        for job in search_employer(key, emp, q, location_filter=location_filter,
                                   accept_locs=accept_locs, reject_locs=reject_locs,
                                   max_pages=max_pages):
            hits.setdefault(job["external_path"], job)

    fresh = [j for j in hits.values() if j.get("external_path") and not _known(conn, emp, j)]
    log.info("%s: %d hits, %d not seen before", emp["name"], len(hits), len(fresh))

    def store(jobs: list[dict]) -> tuple[int, int]:
        skipped: list[str] = []
        new, existing = store_results(conn, jobs, employers, skipped=skipped)
        now = datetime.now(timezone.utc).isoformat()
        conn.executemany("INSERT OR IGNORE INTO workday_seen (url, seen_at, reason) VALUES (?, ?, 'below_wage_floor')",
                         [(u, now) for u in skipped])
        conn.commit()
        return new, existing

    try:
        if fresh:
            fetch_details(emp, fresh)
    except RateLimited:
        store([j for j in fresh if "full_description" in j])
        raise
    new, existing = store(fresh) if fresh else (0, 0)
    return {"found": len(hits), "new": new, "existing": existing + len(hits) - len(fresh)}


def run_rotation(employers: dict, queries: list[str], settings: dict, *,
                 location_filter: bool, accept_locs: list[str], reject_locs: list[str],
                 only: list[str] | None = None) -> dict:
    """Search the next `boards_per_run` due sites (or the `only` keys)."""
    init_db()
    conn = get_connection()
    ensure_ledger(conn)
    keys = [k for k in (only or []) if k in employers] if only else \
        pick_boards(conn, employers, int(settings["boards_per_run"]))
    if settings.get("quote_queries", True):
        queries = [q for q in (quote_query(x) for x in queries) if q]

    out = {"found": 0, "new": 0, "existing": 0, "queries": len(queries),
           "boards": [], "errors": [], "rate_limited": False}
    log.info("Workday rotation: %d of %d sites this run: %s", len(keys), len(employers), ", ".join(keys) or "none due")
    for key in keys:
        emp = employers[key]
        try:
            r = scan_board(conn, key, employers, queries, location_filter=location_filter,
                           accept_locs=accept_locs, reject_locs=reject_locs,
                           max_pages=int(settings["max_pages"]))
        except RateLimited as e:
            record_board(conn, key, emp, ok=False, error=str(e), status="rate_limited")
            out["errors"].append(f"{emp['name']}: {e}")
            out["rate_limited"] = True
            log.warning("Workday said too many requests at %s; stopping this round. "
                        "The remaining sites keep their place for next run.", emp["name"])
            break
        except Exception as e:  # noqa: BLE001 - record and move on
            record_board(conn, key, emp, ok=False, error=f"{type(e).__name__}: {e}")
            out["errors"].append(f"{emp['name']}: {e}")
            log.error("%s: search failed: %s", emp["name"], e)
            continue
        record_board(conn, key, emp, ok=True, found=r["found"], new=r["new"])
        out["boards"].append({"key": key, "name": emp["name"], **r})
        for k in ("found", "new", "existing"):
            out[k] += r[k]
    log.info("Workday rotation done: %d sites, %d found, %d new%s", len(out["boards"]),
             out["found"], out["new"], " (stopped early: rate limited)" if out["rate_limited"] else "")
    return out


# -- Import a list of career-site links (local patch) -------------------------

_WD_HOST = re.compile(r"^([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com$", re.I)
_LOCALE = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")


def parse_workday_url(url: str) -> dict | None:
    """'https://imh.wd108.myworkdayjobs.com/en-US/IntermountainCareers?q=x' ->
    {tenant: imh, site_id: IntermountainCareers, base_url: https://imh.wd108.myworkdayjobs.com}."""
    from urllib.parse import urlparse
    u = urlparse(url.strip())
    m = _WD_HOST.match(u.hostname or "")
    if not m:
        return None
    parts = [p for p in u.path.split("/") if p]
    rest = parts[1:] if parts and _LOCALE.match(parts[0]) else parts
    if not rest or rest[0].lower() == "wday":
        return None
    host = u.hostname.lower()
    return {"tenant": m.group(1).lower(), "site_id": rest[0], "base_url": f"https://{host}"}


def import_workday_urls(text: str) -> dict:
    """Add Workday career-site links to ~/.applypilot/employers.yaml.

    Returns {added: [keys], known: n, skipped: [lines]}.
    """
    path = user_employers_path()
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None) or {}
    user = data.get("employers") or {}
    current = load_employers()
    seen = {board_key(e) for e in current.values()} | {board_key(e) for e in user.values() if isinstance(e, dict)}
    taken = set(current) | set(user)
    added, skipped, known = [], [], 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        ref = parse_workday_url(line)
        if not ref:
            skipped.append(line)
            continue
        if board_key(ref) in seen:
            known += 1
            continue
        seen.add(board_key(ref))
        key = ref["tenant"]
        if key in taken:
            key = re.sub(r"[^a-z0-9]+", "_", f"{ref['tenant']}_{ref['site_id']}".lower()).strip("_")
        n = 2
        base = key
        while key in taken:
            key = f"{base}_{n}"
            n += 1
        taken.add(key)
        user[key] = {"name": ref["tenant"].replace("-", " ").title(), "name_auto": True, **ref}
        added.append(key)
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        header = ("# Your Workday career sites (merged with ApplyPilot's built-in list).\n"
                  "# Added by `applypilot workday import`. Edit freely; set `enabled: false` to pause a site.\n"
                  "# name_auto: true means the company name comes from Workday at fetch time.\n\n")
        path.write_text(header + yaml.safe_dump({"employers": user}, sort_keys=False, allow_unicode=True),
                        encoding="utf-8")
    return {"added": added, "known": known, "skipped": skipped, "path": str(path)}


# -- Public entry point ------------------------------------------------------

def _queries(search_cfg: dict) -> list[str]:
    queries_cfg = search_cfg.get("queries", [])
    max_tier = search_cfg.get("workday_max_tier", 2)
    queries = [q["query"] for q in queries_cfg if q.get("tier", 99) <= max_tier]
    return queries or [q["query"] for q in queries_cfg]


def run_workday_discovery(employers: dict | None = None, workers: int = 1,
                          boards: int | None = None, only: list[str] | None = None) -> dict:
    """Main entry point for Workday-based corporate job discovery.

    Local patch: by default runs the rotation (workday.boards_per_run sites per
    run, oldest first, quoted queries, paced requests, stop on 429). Set
    `workday: {boards_per_run: 0}` in searches.yaml for the original full
    crawl of every site.

    Args:
        employers: Override the employer registry. If None, loads from YAML.
        workers: Parallel threads for the full crawl (rotation is sequential).
        boards: Override boards_per_run for this run.
        only: Search exactly these employer keys (rotation mode).
    """
    if employers is None:
        employers = load_employers()

    if not employers:
        log.warning("No employers configured. Run `applypilot workday import <file>` or edit employers.yaml.")
        return {"found": 0, "new": 0, "existing": 0, "queries": 0}

    search_cfg = config.load_search_config()
    settings = workday_settings(search_cfg)
    if boards is not None:
        settings["boards_per_run"] = boards
    accept_locs, reject_locs = _load_location_filter(search_cfg)
    queries = _queries(search_cfg)

    if not queries:
        log.warning("No search queries configured in searches.yaml.")
        return {"found": 0, "new": 0, "existing": 0, "queries": 0}

    proxy = search_cfg.get("proxy")
    if proxy:
        setup_proxy(proxy)
    configure_pacing(settings.get("request_gap_seconds"), settings.get("retry_after_seconds"))

    location_filter = search_cfg.get("workday_location_filter", True)

    if only or int(settings["boards_per_run"]) > 0:
        if workers > 1:
            log.info("Workday rotation runs one site at a time (workers=%d ignored) to stay under rate limits", workers)
        return run_rotation(employers, queries, settings, location_filter=location_filter,
                            accept_locs=accept_locs, reject_locs=reject_locs, only=only)

    if settings.get("quote_queries", True):
        queries = [q for q in (quote_query(x) for x in queries) if q]

    log.info("Workday crawl: %d queries x %d employers (workers=%d)", len(queries), len(employers), workers)

    grand_new = 0
    grand_existing = 0
    grand_found = 0

    for i, query in enumerate(queries, 1):
        log.info("Query %d/%d: \"%s\"", i, len(queries), query)
        result = scrape_employers(
            search_text=query,
            employers=employers,
            location_filter=location_filter,
            accept_locs=accept_locs,
            reject_locs=reject_locs,
            workers=workers,
        )
        grand_new += result["new"]
        grand_existing += result["existing"]
        grand_found += result["found"]

    log.info("Workday crawl done: %d found, %d new, %d existing across %d queries x %d employers",
             grand_found, grand_new, grand_existing, len(queries), len(employers))

    return {
        "found": grand_found,
        "new": grand_new,
        "existing": grand_existing,
        "queries": len(queries),
    }
