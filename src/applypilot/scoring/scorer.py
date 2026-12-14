"""Job fit scoring: LLM-powered evaluation of candidate-job match quality.

Scores jobs on a 1-10 scale by comparing the user's resume against each
job description. All personal data is loaded at runtime from the user's
profile and resume file.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone

from applypilot.config import RESUME_PATH, load_profile
from applypilot.database import get_connection, get_jobs_by_stage
from applypilot.llm import LLMUnavailable, get_client

log = logging.getLogger(__name__)


# ── Scoring Prompt ────────────────────────────────────────────────────────

SCORE_PROMPT = """You are a job fit evaluator. Given a candidate's resume and a job description, score how well the candidate fits the role.

SCORING CRITERIA:
- 9-10: Perfect match. Candidate has direct experience in nearly all required skills and qualifications.
- 7-8: Strong match. Candidate has most required skills, minor gaps easily bridged.
- 5-6: Moderate match. Candidate has some relevant skills but missing key requirements.
- 3-4: Weak match. Significant skill gaps, would need substantial ramp-up.
- 1-2: Poor match. Completely different field or experience level.

IMPORTANT FACTORS:
- Weight technical skills heavily (programming languages, frameworks, tools)
- Consider transferable experience (automation, scripting, API work)
- Factor in the candidate's project experience
- Be realistic about experience level vs. job requirements (years of experience, seniority)

RESPOND IN EXACTLY THIS FORMAT (no other text):
SCORE: [1-10]
KEYWORDS: [comma-separated ATS keywords from the job description that match or could match the candidate]
REASONING: [2-3 sentences explaining the score]"""


def _preferences_block() -> str:
    """Local patch: candidate preferences from searches.yaml `scoring:` section.

    Appended to SCORE_PROMPT so the score reflects fit AND interest, with hard
    caps for unwanted role families and missing must-have requirements.
    """
    from applypilot import config
    prefs = (config.load_search_config() or {}).get("scoring") or {}
    targets = prefs.get("target_roles") or []
    not_int = prefs.get("not_interested") or []
    gaps = prefs.get("hard_gaps") or []
    if not (targets or not_int or gaps):
        return ""
    cap_ni = int(prefs.get("not_interested_cap", 4))
    cap_hg = int(prefs.get("hard_gap_cap", 5))
    out = ["", "CANDIDATE PREFERENCES (these OVERRIDE the criteria above):"]
    if targets:
        out.append("The candidate is ONLY seeking roles whose primary function is one of:")
        out += [f"  - {t}" for t in targets]
    if not_int:
        out.append(f"NOT INTERESTED -- if the role's PRIMARY day-to-day function is any of these, "
                   f"SCORE must be {cap_ni} or lower no matter how much skill overlap exists:")
        out += [f"  - {t}" for t in not_int]
    if gaps:
        out.append(f"HARD GAPS -- if the posting lists any of these as REQUIRED/must-have (not 'preferred' "
                   f"or 'nice to have') and the resume does not show it, SCORE must be {cap_hg} or lower:")
        out += [f"  - {t}" for t in gaps]
        # local patch #57: the cap fired on requirements the posting softens elsewhere
        out.append("Before applying a HARD GAP cap, find the posting's exact requirement line and quote it "
                   "in REASONING. Do NOT apply the cap when that line or any other line for the same "
                   "requirement offers an alternative: 'or equivalent experience', 'or a related field' "
                   "covered by the resume's experience, 'or comparable platform' (e.g. 'Boomi or a comparable "
                   "iPaaS such as MuleSoft'), or similar. Do NOT apply it to items listed under 'preferred', "
                   "'nice to have', 'bonus', 'what we look for', 'ideal candidate' or similar soft headings. "
                   "If you cannot quote a hard requirement line, treat it as an ordinary gap, not a cap.")
    out.append("Judge by what the person would actually do all day, not by title keywords. "
               "In REASONING, name any preference rule you applied.")
    return "\n".join(out)


def _parse_score_response(response: str) -> dict:
    """Parse the LLM's score response into structured data.

    Args:
        response: Raw LLM response text.

    Returns:
        {"score": int, "keywords": str, "reasoning": str}
    """
    score = 0
    keywords = ""
    reasoning = response

    for line in response.split("\n"):
        # local patch #55: the Claude CLI tends to answer in markdown ("**SCORE:** 7")
        line = line.strip().lstrip("#*-> ").replace("**", "").strip()
        if line.startswith("SCORE:"):
            try:
                score = int(re.search(r"\d+", line).group())
                score = max(1, min(10, score))
            except (AttributeError, ValueError):
                score = 0
        elif line.startswith("KEYWORDS:"):
            keywords = line.replace("KEYWORDS:", "").strip()
        elif line.startswith("REASONING:"):
            reasoning = line.replace("REASONING:", "").strip()

    return {"score": score, "keywords": keywords, "reasoning": reasoning}


def score_job(resume_text: str, job: dict) -> dict:
    """Score a single job against the resume.

    Args:
        resume_text: The candidate's full resume text.
        job: Job dict with keys: title, site, location, full_description.

    Returns:
        {"score": int, "keywords": str, "reasoning": str}
    """
    job_text = (
        f"TITLE: {job['title']}\n"
        f"COMPANY: {job['site']}\n"
        f"LOCATION: {job.get('location', 'N/A')}\n\n"
        f"DESCRIPTION:\n{(job.get('full_description') or '')[:6000]}"
    )

    messages = [
        {"role": "system", "content": SCORE_PROMPT + _preferences_block()},
        {"role": "user", "content": f"RESUME:\n{resume_text}\n\n---\n\nJOB POSTING:\n{job_text}"},
    ]

    try:
        client = get_client("score")  # local patch #55: HTTP provider, Claude Code CLI fallback
        response = client.chat(messages, max_tokens=512, temperature=0.2)
        return _parse_score_response(response)
    except LLMUnavailable:
        raise  # no LLM can answer: stop the run, leave the job unscored for next time
    except Exception as e:
        log.error("LLM error scoring job '%s': %s", job.get("title", "?"), e)
        return {"score": 0, "keywords": "", "reasoning": f"LLM error: {e}"}


def run_scoring(limit: int = 0, rescore: bool = False) -> dict:
    """Score unscored jobs that have full descriptions.

    Args:
        limit: Maximum number of jobs to score in this run.
        rescore: If True, re-score all jobs (not just unscored ones).

    Returns:
        {"scored": int, "errors": int, "elapsed": float, "distribution": list}
    """
    resume_text = RESUME_PATH.read_text(encoding="utf-8")
    conn = get_connection()

    # Local patch: apply exclude_titles from searches.yaml (no LLM cost)
    from applypilot.title_filter import load_patterns, excluded_by, rescreen_db
    title_patterns = load_patterns()
    n_excl = rescreen_db(conn, title_patterns)
    # Local patch (BUGS.md #29): include_titles allowlist -- off-target titles skip the LLM
    from applypilot.title_filter import load_include_patterns, off_target, requeue_off_target, OFF_TARGET_TAG
    include_patterns = load_include_patterns()
    n_requeued = requeue_off_target(conn, include_patterns)
    if n_requeued:
        log.info("include_titles: %d previously off-target job(s) now match -- re-queued", n_requeued)
    # Local patch (BUGS.md #31): skip postings that require an active Secret/TS clearance
    from applypilot import clearance_filter
    clearance_on = clearance_filter.enabled()
    n_cl_requeued = clearance_filter.requeue(conn, clearance_on)
    if n_cl_requeued:
        log.info("skip_required_clearance: %d job(s) re-queued", n_cl_requeued)
    # Local patch #58: hold sales / director / VP / manager / PM titles back from scoring (no LLM call)
    from applypilot import score_gate
    gate = score_gate.sweep(conn)
    if gate["held"]:
        log.info("score gate: %d job(s) held back from scoring", gate["held"])
    # Local patch: fill salary fields for any jobs missing them (all discovery sources)
    from applypilot.salary import backfill as _salary_backfill
    n_sal = _salary_backfill(conn)
    if n_sal:
        log.info("salary: extracted pay range for %d job(s)", n_sal)
    from applypilot.salary import rescreen_wage
    n_low, n_back = rescreen_wage(conn)
    if n_low or n_back:
        log.info("min_salary: %d job(s) below floor, %d restored", n_low, n_back)
    if n_excl:
        log.info("exclude_titles: demoted %d stored job(s) to fit_score=0", n_excl)

    if rescore:
        query = "SELECT * FROM jobs WHERE full_description IS NOT NULL AND COALESCE(review_status, '') != 'rejected'"  # local patch #35
        if limit > 0:
            query += f" LIMIT {limit}"
        jobs = conn.execute(query).fetchall()
    else:
        jobs = get_jobs_by_stage(conn=conn, stage="pending_score", limit=limit)

    if not jobs:
        log.info("No unscored jobs with descriptions found.")
        return {"scored": 0, "errors": 0, "elapsed": 0.0, "distribution": []}

    # Convert sqlite3.Row to dicts if needed
    if jobs and not isinstance(jobs[0], dict):
        columns = jobs[0].keys()
        jobs = [dict(zip(columns, row)) for row in jobs]

    log.info("Scoring %d jobs sequentially...", len(jobs))
    t0 = time.time()
    completed = 0
    errors = 0
    results: list[dict] = []

    now = datetime.now(timezone.utc).isoformat()

    def _save(r: dict) -> None:
        # Local patch: persist each score immediately (was: one write after the whole loop,
        # so an interrupted run lost every LLM call it had paid for).
        conn.execute(
            "UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ? WHERE url = ?",
            (r["score"], f"{r['keywords']}\n{r['reasoning']}".lstrip("\n"), now, r["url"]),
        )
        conn.commit()

    n_off = 0
    n_clear = 0
    for job in jobs:
        if off_target(job.get("title"), include_patterns):
            result = {"score": 0, "keywords": "",
                      "reasoning": f"{OFF_TARGET_TAG}: no include_titles match", "url": job["url"]}
            results.append(result)
            _save(result)
            completed += 1
            n_off += 1
            log.debug("[%d/%d] off-target  %s", completed, len(jobs), job.get("title", "?")[:60])
            continue
        hit = excluded_by(job.get("title"), title_patterns)
        if hit:
            result = {"score": 0, "keywords": "", "reasoning": f"EXCLUDED_TITLE: {hit}"}
            result["url"] = job["url"]
            results.append(result)
            _save(result)
            completed += 1
            log.info("[%d/%d] excluded (%s)  %s", completed, len(jobs), hit, job.get("title", "?")[:60])
            continue
        cl = clearance_filter.clearance_required(job.get("full_description")) if clearance_on else None
        if cl:
            result = {"score": 0, "keywords": "",
                      "reasoning": f"{clearance_filter.CLEARANCE_TAG}: …{cl}…", "url": job["url"]}
            results.append(result)
            _save(result)
            completed += 1
            n_clear += 1
            log.info("[%d/%d] clearance required  %s", completed, len(jobs), job.get("title", "?")[:60])
            continue
        try:
            result = score_job(resume_text, job)
        except LLMUnavailable as e:
            # local patch #55: not logged in / usage limit -- stop without saving score=0 for
            # this and every remaining job; they stay pending_score for the next run.
            log.error("Stopping scoring at %d/%d: %s", completed, len(jobs), e)
            break
        result["url"] = job["url"]
        completed += 1

        if result["score"] == 0:
            errors += 1

        results.append(result)
        _save(result)

        log.info(
            "[%d/%d] score=%d  %s",
            completed, len(jobs), result["score"], job.get("title", "?")[:60],
        )

    if n_off:
        log.info("include_titles: %d off-target title(s) skipped without an LLM call", n_off)
    if n_clear:
        log.info("skip_required_clearance: %d job(s) skipped without an LLM call", n_clear)

    elapsed = time.time() - t0
    log.info("Done: %d scored in %.1fs (%.1f jobs/sec)", len(results), elapsed, len(results) / elapsed if elapsed > 0 else 0)

    # Score distribution
    dist = conn.execute("""
        SELECT fit_score, COUNT(*) FROM jobs
        WHERE fit_score IS NOT NULL
        GROUP BY fit_score ORDER BY fit_score DESC
    """).fetchall()
    distribution = [(row[0], row[1]) for row in dist]

    return {
        "scored": len(results),
        "errors": errors,
        "elapsed": elapsed,
        "distribution": distribution,
    }
