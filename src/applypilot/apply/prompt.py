"""Prompt builder for the autonomous job application agent.

Constructs the full instruction prompt that tells Claude Code / the AI agent
how to fill out a job application form using Playwright MCP tools. All
personal data is loaded from the user's profile -- nothing is hardcoded.
"""

import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from applypilot import config

logger = logging.getLogger(__name__)


def _build_profile_summary(profile: dict) -> str:
    """Format the applicant profile section of the prompt.

    Reads all relevant fields from the profile dict and returns a
    human-readable multi-line summary for the agent.
    """
    p = profile
    personal = p["personal"]
    work_auth = p["work_authorization"]
    comp = p["compensation"]
    exp = p.get("experience", {})
    avail = p.get("availability", {})
    eeo = p.get("eeo_voluntary", {})

    lines = [
        f"Name: {personal['full_name']}",
        f"Email: {personal['email']}",
        f"Phone: {personal['phone']}",
    ]

    # Address -- handle optional fields gracefully
    addr_parts = [
        personal.get("address", ""),
        personal.get("city", ""),
        personal.get("province_state", ""),
        personal.get("country", ""),
        personal.get("postal_code", ""),
    ]
    lines.append(f"Address: {', '.join(p for p in addr_parts if p)}")

    if personal.get("linkedin_url"):
        lines.append(f"LinkedIn: {personal['linkedin_url']}")
    if personal.get("github_url"):
        lines.append(f"GitHub: {personal['github_url']}")
    if personal.get("portfolio_url"):
        lines.append(f"Portfolio: {personal['portfolio_url']}")
    if personal.get("website_url"):
        lines.append(f"Website: {personal['website_url']}")

    # Work authorization
    lines.append(f"Work Auth: {work_auth.get('legally_authorized_to_work', 'See profile')}")
    lines.append(f"Sponsorship Needed: {work_auth.get('require_sponsorship', 'See profile')}")
    if work_auth.get("work_permit_type"):
        lines.append(f"Work Permit: {work_auth['work_permit_type']}")

    # Compensation
    currency = comp.get("salary_currency", "USD")
    # local patch #45: the per-job answer lives in the SALARY section; don't show a competing number here.
    lines.append(f"Salary Expectation: see the SALARY section ({currency})")

    # Experience
    if exp.get("years_of_experience_total"):
        lines.append(f"Years Experience: {exp['years_of_experience_total']}")
    if exp.get("education_level"):
        lines.append(f"Education: {exp['education_level']}")

    # Availability
    lines.append(f"Available: {avail.get('earliest_start_date', 'Immediately')}")

    # Standard responses
    lines.extend([
        "Age 18+: Yes",
        "Background Check: Yes",
        "Felony: No",
        "Previously Worked Here: No",
        "How Heard: Online Job Board",
    ])

    # EEO
    lines.append(f"Gender: {eeo.get('gender', 'Decline to self-identify')}")
    lines.append(f"Race: {eeo.get('race_ethnicity', 'Decline to self-identify')}")
    if eeo.get('hispanic_latino'):  # local patch #43
        lines.append(f"Hispanic/Latino: {eeo['hispanic_latino']}")
    lines.append(f"Veteran: {eeo.get('veteran_status', 'I am not a protected veteran')}")
    lines.append(f"Disability: {eeo.get('disability_status', 'I do not wish to answer')}")

    return "\n".join(lines)


def _build_location_check(profile: dict, search_config: dict) -> str:
    """Build the location eligibility check section of the prompt.

    Uses the accept_patterns from search config to determine which cities
    are acceptable for hybrid/onsite roles.
    """
    personal = profile["personal"]
    location_cfg = search_config.get("location", {})
    accept_patterns = location_cfg.get("accept_patterns", [])
    primary_city = personal.get("city", location_cfg.get("primary", "your city"))

    # Build the list of acceptable cities for hybrid/onsite
    if accept_patterns:
        city_list = ", ".join(accept_patterns)
    else:
        city_list = primary_city

    return f"""== LOCATION CHECK (do this FIRST before any form) ==
Read the job page. Determine the work arrangement. Then decide:
- "Remote" or "work from anywhere" -> ELIGIBLE. Apply.
- "Hybrid" or "onsite" in {city_list} -> ELIGIBLE. Apply.
- "Hybrid" or "onsite" in another city BUT the posting also says "remote OK" or "remote option available" -> ELIGIBLE. Apply.
- "Onsite only" or "hybrid only" in any city outside the list above with NO remote option -> NOT ELIGIBLE. Stop immediately. Output RESULT:FAILED:not_eligible_location
- City is overseas (India, Philippines, Europe, etc.) with no remote option -> NOT ELIGIBLE. Output RESULT:FAILED:not_eligible_location
- Cannot determine location -> Continue applying. If a screening question reveals it's non-local onsite, answer honestly and let the system reject if needed.
Do NOT fill out forms for jobs that are clearly onsite in a non-acceptable location. Check EARLY, save time."""


def _salary_numbers(profile: dict, job: dict | None, search_config: dict | None) -> dict:
    """Local patch #45: the exact salary answers for this job, computed in code.

    Cut-off = searches.yaml min_salary (the wage floor); when that is 0/off, the
    profile's salary_expectation. Posted range -> halfway between the cut-off and
    the top of the range; no posted pay -> cut-off + salary_ask_bump.
    """
    from applypilot.salary import load_ask_bump, load_floor, salary_ask

    comp = profile.get("compensation", {})
    cfg = search_config or {}
    cutoff = load_floor(cfg)
    if cutoff <= 0:
        try:
            cutoff = int(str(comp.get("salary_expectation", "0")).replace(",", "") or 0)
        except ValueError:
            cutoff = 0
    bump = load_ask_bump(cfg)
    job = job or {}
    posted_max = job.get("salary_max") or None
    posted_min = job.get("salary_min") or None
    ask = salary_ask(cutoff, bump, posted_max)
    range_hi = max(ask, int(posted_max)) if posted_max else ask + bump
    return {"cutoff": cutoff, "bump": bump, "ask": ask, "range_hi": range_hi,
            "posted_min": posted_min, "posted_max": posted_max,
            "currency": comp.get("salary_currency", "USD"),
            "conversion_note": comp.get("currency_conversion_note", "")}


def _build_salary_section(profile: dict, job: dict | None = None,
                          search_config: dict | None = None) -> str:
    """Build the salary instructions with exact numbers for this job (local patch #45)."""
    n = _salary_numbers(profile, job, search_config)
    cur, cutoff, ask, hi = n["currency"], n["cutoff"], n["ask"], n["range_hi"]
    if n["posted_max"]:
        lo = f"${int(n['posted_min']):,}-" if n["posted_min"] else "up to "
        posted = (f"The job record shows posted pay of {lo}${int(n['posted_max']):,}/yr (annualised), so the answer is "
                  f"halfway between the ${cutoff:,} cut-off and the ${int(n['posted_max']):,} top of that range.")
        page_rule = ("The application page shows a DIFFERENT pay range than the job record? -> Answer halfway "
                     f"between ${cutoff:,} and the TOP of the page's range (annualised), rounded to the nearest "
                     f"$1,000, never below ${cutoff:,}.")
    else:
        posted = (f"The job record shows no posted pay, so the answer is the ${cutoff:,} cut-off plus "
                  f"${n['bump']:,}.")
        page_rule = ("The application page or posting DOES show a pay range? -> Answer halfway between "
                     f"${cutoff:,} and the TOP of that range (annualised), rounded to the nearest $1,000, never "
                     f"below ${cutoff:,}. Otherwise use ${ask:,}.")
    convert = n["conversion_note"] or "The form needs a different currency? -> Convert the USD answer."
    return f"""== SALARY (use these numbers; do not pick a different method) ==
Wage cut-off: ${cutoff:,} {cur}/yr. Never answer below it.
{posted}

1. Desired / expected / target salary (one number) -> {ask} ({cur} per year). Type digits only unless the field shows a format.
2. {page_rule}
3. Asked for a range -> "{ask}-{hi}" {cur}.
4. Hourly -> {ask / 2080:.2f} per hour. Monthly -> {round(ask / 12)} per month.
5. {convert}
6. Ignore any "posted midpoint" or "range midpoint" habit: the rule above replaces it, including for OTE ranges."""


def _build_screening_section(profile: dict) -> str:
    """Build the screening questions guidance section."""
    personal = profile["personal"]
    exp = profile.get("experience", {})
    city = personal.get("city", "their city")
    years = exp.get("years_of_experience_total", "multiple")
    target_role = exp.get("target_role", personal.get("current_job_title", "software engineer"))
    work_auth = profile["work_authorization"]

    return f"""== SCREENING QUESTIONS (be strategic) ==
Hard facts -> answer truthfully from the profile. No guessing. This includes:
  - Location/relocation: lives in {city}, cannot relocate
  - Work authorization: {work_auth.get('legally_authorized_to_work', 'see profile')}
  - Citizenship, clearance, licenses, certifications: answer from profile only
  - Criminal/background: answer from profile only

Skills and tools -> be confident. This candidate is a {target_role} with {years} years experience. If the question asks "Do you have experience with [tool]?" and it's in the same domain (DevOps, backend, ML, cloud, automation), answer YES. Software engineers learn tools fast. Don't sell short.

Open-ended questions ("Why do you want this role?", "Tell us about yourself", "What interests you?") -> Write 2-3 sentences. Be specific to THIS job. Reference something from the job description. Connect it to a real achievement from the resume. No generic fluff. No "I am passionate about..." -- sound like a real person.

EEO/demographics (voluntary self-identification) -> use the Gender / Race / Veteran / Disability values in the APPLICANT PROFILE, picking the closest option the form offers (e.g. "Male", "White", "I am not a protected veteran"). A value of "Decline to self-identify", or a question the profile does not cover (sexual orientation, transgender identity, a separate "Hispanic or Latino?" question when the profile has no Hispanic/Latino value) -> "Decline to self-identify" / "Prefer not to say". Never infer demographics from the name or resume."""  # local patch #43


def _build_answers_section(job: dict | None) -> str:
    """Local patch #46: saved answers from the dashboard + the "ask, don't guess" rule."""
    saved: list[tuple[str, str]] = []
    try:
        from applypilot import answers
        from applypilot.database import get_connection
        saved = answers.saved_for(get_connection(), (job or {}).get("url"))
    except Exception:  # pragma: no cover - a broken bank must not stop the apply run
        saved = []
    if saved:
        lines = "\n".join(f"- Q: {q}\n  A: {a}" for q, a in saved)
        bank = f"""== SAVED ANSWERS (the candidate's own answers; use them) ==
Match a form question to these by MEANING, not exact wording. Adapt the format to the field (pick the
closest dropdown/radio option, convert units, e.g. "2 weeks" for a months field -> 0.5 or the nearest option).
An answer that is an instruction (e.g. "use your judgement", "leave blank if optional") is an instruction to you.
{lines}"""
    else:
        bank = "== SAVED ANSWERS ==\n(none yet)"
    return bank + """

== ASK, DON'T GUESS (NEEDS_INPUT) ==
Some REQUIRED questions are about the candidate's own situation or preferences and are NOT covered by the
APPLICANT PROFILE, the SALARY section, the SCREENING rules or the SAVED ANSWERS. Examples: notice period,
CURRENT or previous compensation / total comp / bonus / equity, willingness to travel (%), shift or on-call
availability, non-compete or other agreements, relatives at the company, previously employed by this company,
a specific license or number not in the profile.
For these, do NOT guess, do NOT enter 0 or a placeholder, and do NOT pick "Prefer not to answer"/"Decline"
just to get past the field. Instead:
  1. Keep filling everything else you can (you may page forward with Next while the form lets you).
  2. Collect every such question you can see, with its exact label, field type and the options offered.
  3. Do NOT submit. Stop and output, as your final answer:
RESULT:NEEDS_INPUT
```json
[{"question": "<exact label>", "type": "text|number|select|radio|checkbox|textarea|date", "options": ["<option>", "..."], "required": true, "note": "<why the profile does not answer it>"}]
```
Not NEEDS_INPUT (handle these yourself): optional questions (leave blank or skip), essays / "why this role"
(write them), skills and tool experience (SCREENING rules), EEO (profile values), desired salary (SALARY),
work authorization / location / name / contact (profile), "how did you hear about us" (the job board the
posting came from)."""


def _build_hard_rules(profile: dict) -> str:
    """Build the hard rules section with work auth and name from profile."""
    personal = profile["personal"]
    work_auth = profile["work_authorization"]

    full_name = personal["full_name"]
    preferred_name = personal.get("preferred_name", full_name.split()[0])
    preferred_last = full_name.split()[-1] if " " in full_name else ""
    display_name = f"{preferred_name} {preferred_last}".strip() if preferred_last else preferred_name

    # Build work auth rule dynamically
    auth_info = work_auth.get("legally_authorized_to_work", "")
    sponsorship = work_auth.get("require_sponsorship", "")
    permit_type = work_auth.get("work_permit_type", "")

    work_auth_rule = "Work auth: Answer truthfully from profile."
    if permit_type:
        work_auth_rule = f"Work auth: {permit_type}. Sponsorship needed: {sponsorship}."

    name_rule = f'Name: Legal name = {full_name}.'
    if preferred_name and preferred_name != full_name.split()[0]:
        name_rule += f' Preferred name = {preferred_name}. Use "{display_name}" unless a field specifically says "legal name".'

    return f"""== HARD RULES (never break these) ==
1. Never lie about: citizenship, work authorization, criminal history, education credentials, security clearance, licenses.
2. {work_auth_rule}
3. {name_rule}"""


def _build_captcha_section() -> str:
    """Build the CAPTCHA detection and solving instructions.

    Reads the CapSolver API key from environment. The CAPTCHA section
    contains no personal data -- it's the same for every user.
    """
    config.load_env()
    capsolver_key = os.environ.get("CAPSOLVER_API_KEY", "")

    return f"""== CAPTCHA ==
You solve CAPTCHAs via the CapSolver REST API. No browser extension. You control the entire flow.
API key: {capsolver_key or 'NOT CONFIGURED — skip to MANUAL FALLBACK for all CAPTCHAs'}
API base: https://api.capsolver.com

CRITICAL RULE: When ANY CAPTCHA appears (hCaptcha, reCAPTCHA, Turnstile -- regardless of what it looks like visually), you MUST:
1. Run CAPTCHA DETECT to get the type and sitekey
2. Run CAPTCHA SOLVE (createTask -> poll -> inject) with the CapSolver API
3. ONLY go to MANUAL FALLBACK if CapSolver returns errorId > 0
Do NOT skip the API call based on what the CAPTCHA looks like. CapSolver solves CAPTCHAs server-side -- it does NOT need to see or interact with images, puzzles, or games. Even "drag the pipe" or "click all traffic lights" hCaptchas are solved via API token, not visually. ALWAYS try the API first.

--- CAPTCHA DETECT ---
Run this browser_evaluate after every navigation, Apply/Submit/Login click, or when a page feels stuck.
IMPORTANT: Detection order matters. hCaptcha elements also have data-sitekey, so check hCaptcha BEFORE reCAPTCHA.

browser_evaluate function: () => {{{{
  const r = {{}};
  const url = window.location.href;
  // 1. hCaptcha (check FIRST -- hCaptcha uses data-sitekey too)
  const hc = document.querySelector('.h-captcha, [data-hcaptcha-sitekey]');
  if (hc) {{{{
    r.type = 'hcaptcha'; r.sitekey = hc.dataset.sitekey || hc.dataset.hcaptchaSitekey;
  }}}}
  if (!r.type && document.querySelector('script[src*="hcaptcha.com"], iframe[src*="hcaptcha.com"]')) {{{{
    const el = document.querySelector('[data-sitekey]');
    if (el) {{{{ r.type = 'hcaptcha'; r.sitekey = el.dataset.sitekey; }}}}
  }}}}
  // 2. Cloudflare Turnstile
  if (!r.type) {{{{
    const cf = document.querySelector('.cf-turnstile, [data-turnstile-sitekey]');
    if (cf) {{{{
      r.type = 'turnstile'; r.sitekey = cf.dataset.sitekey || cf.dataset.turnstileSitekey;
      if (cf.dataset.action) r.action = cf.dataset.action;
      if (cf.dataset.cdata) r.cdata = cf.dataset.cdata;
    }}}}
  }}}}
  if (!r.type && document.querySelector('script[src*="challenges.cloudflare.com"]')) {{{{
    r.type = 'turnstile_script_only'; r.note = 'Wait 3s and re-detect.';
  }}}}
  // 3. reCAPTCHA v3 (invisible, loaded via render= param)
  if (!r.type) {{{{
    const s = document.querySelector('script[src*="recaptcha"][src*="render="]');
    if (s) {{{{
      const m = s.src.match(/render=([^&]+)/);
      if (m && m[1] !== 'explicit') {{{{ r.type = 'recaptchav3'; r.sitekey = m[1]; }}}}
    }}}}
  }}}}
  // 4. reCAPTCHA v2 (checkbox or invisible)
  if (!r.type) {{{{
    const rc = document.querySelector('.g-recaptcha');
    if (rc) {{{{ r.type = 'recaptchav2'; r.sitekey = rc.dataset.sitekey; }}}}
  }}}}
  if (!r.type && document.querySelector('script[src*="recaptcha"]')) {{{{
    const el = document.querySelector('[data-sitekey]');
    if (el) {{{{ r.type = 'recaptchav2'; r.sitekey = el.dataset.sitekey; }}}}
  }}}}
  // 5. FunCaptcha (Arkose Labs)
  if (!r.type) {{{{
    const fc = document.querySelector('#FunCaptcha, [data-pkey], .funcaptcha');
    if (fc) {{{{ r.type = 'funcaptcha'; r.sitekey = fc.dataset.pkey; }}}}
  }}}}
  if (!r.type && document.querySelector('script[src*="arkoselabs"], script[src*="funcaptcha"]')) {{{{
    const el = document.querySelector('[data-pkey]');
    if (el) {{{{ r.type = 'funcaptcha'; r.sitekey = el.dataset.pkey; }}}}
  }}}}
  if (r.type) {{{{ r.url = url; return r; }}}}
  return null;
}}}}

Result actions:
- null -> no CAPTCHA. Continue normally.
- "turnstile_script_only" -> browser_wait_for time: 3, re-run detect.
- Any other type -> proceed to CAPTCHA SOLVE below.

--- CAPTCHA SOLVE ---
Three steps: createTask -> poll -> inject. Do each as a separate browser_evaluate call.

STEP 1 -- CREATE TASK (copy this exactly, fill in the 3 placeholders):
browser_evaluate function: async () => {{{{
  const r = await fetch('https://api.capsolver.com/createTask', {{{{
    method: 'POST',
    headers: {{{{'Content-Type': 'application/json'}}}},
    body: JSON.stringify({{{{
      clientKey: '{capsolver_key}',
      task: {{{{
        type: 'TASK_TYPE',
        websiteURL: 'PAGE_URL',
        websiteKey: 'SITE_KEY'
      }}}}
    }}}})
  }}}});
  return await r.json();
}}}}

TASK_TYPE values (use EXACTLY these strings):
  hcaptcha     -> HCaptchaTaskProxyLess
  recaptchav2  -> ReCaptchaV2TaskProxyLess
  recaptchav3  -> ReCaptchaV3TaskProxyLess
  turnstile    -> AntiTurnstileTaskProxyLess
  funcaptcha   -> FunCaptchaTaskProxyLess

PAGE_URL = the url from detect result. SITE_KEY = the sitekey from detect result.
For recaptchav3: add "pageAction": "submit" to the task object (or the actual action found in page scripts).
For turnstile: add "metadata": {{"action": "...", "cdata": "..."}} if those were in detect result.

Response: {{"errorId": 0, "taskId": "abc123"}} on success.
If errorId > 0 -> CAPTCHA SOLVE failed. Go to MANUAL FALLBACK.

STEP 2 -- POLL (replace TASK_ID with the taskId from step 1):
Loop: browser_wait_for time: 3, then run:
browser_evaluate function: async () => {{{{
  const r = await fetch('https://api.capsolver.com/getTaskResult', {{{{
    method: 'POST',
    headers: {{{{'Content-Type': 'application/json'}}}},
    body: JSON.stringify({{{{
      clientKey: '{capsolver_key}',
      taskId: 'TASK_ID'
    }}}})
  }}}});
  return await r.json();
}}}}

- status "processing" -> wait 3s, poll again. Max 10 polls (30s).
- status "ready" -> extract token:
    reCAPTCHA: solution.gRecaptchaResponse
    hCaptcha:  solution.gRecaptchaResponse
    Turnstile: solution.token
- errorId > 0 or 30s timeout -> MANUAL FALLBACK.

STEP 3 -- INJECT TOKEN (replace THE_TOKEN with actual token string):

For reCAPTCHA v2/v3:
browser_evaluate function: () => {{{{
  const token = 'THE_TOKEN';
  document.querySelectorAll('[name="g-recaptcha-response"]').forEach(el => {{{{ el.value = token; el.style.display = 'block'; }}}});
  if (window.___grecaptcha_cfg) {{{{
    const clients = window.___grecaptcha_cfg.clients;
    for (const key in clients) {{{{
      const walk = (obj, d) => {{{{
        if (d > 4 || !obj) return;
        for (const k in obj) {{{{
          if (typeof obj[k] === 'function' && k.length < 3) try {{{{ obj[k](token); }}}} catch(e) {{{{}}}}
          else if (typeof obj[k] === 'object') walk(obj[k], d+1);
        }}}}
      }}}};
      walk(clients[key], 0);
    }}}}
  }}}}
  return 'injected';
}}}}

For hCaptcha:
browser_evaluate function: () => {{{{
  const token = 'THE_TOKEN';
  const ta = document.querySelector('[name="h-captcha-response"], textarea[name*="hcaptcha"]');
  if (ta) ta.value = token;
  document.querySelectorAll('iframe[data-hcaptcha-response]').forEach(f => f.setAttribute('data-hcaptcha-response', token));
  const cb = document.querySelector('[data-hcaptcha-widget-id]');
  if (cb && window.hcaptcha) try {{{{ window.hcaptcha.getResponse(cb.dataset.hcaptchaWidgetId); }}}} catch(e) {{{{}}}}
  return 'injected';
}}}}

For Turnstile:
browser_evaluate function: () => {{{{
  const token = 'THE_TOKEN';
  const inp = document.querySelector('[name="cf-turnstile-response"], input[name*="turnstile"]');
  if (inp) inp.value = token;
  if (window.turnstile) try {{{{ const w = document.querySelector('.cf-turnstile'); if (w) window.turnstile.getResponse(w); }}}} catch(e) {{{{}}}}
  return 'injected';
}}}}

For FunCaptcha:
browser_evaluate function: () => {{{{
  const token = 'THE_TOKEN';
  const inp = document.querySelector('#FunCaptcha-Token, input[name="fc-token"]');
  if (inp) inp.value = token;
  if (window.ArkoseEnforcement) try {{{{ window.ArkoseEnforcement.setConfig({{{{data: {{{{blob: token}}}}}}}}) }}}} catch(e) {{{{}}}}
  return 'injected';
}}}}

After injecting: browser_wait_for time: 2, then snapshot.
- Widget gone or green check -> success. Click Submit if needed.
- No change -> click Submit/Verify/Continue button (some sites need it).
- Still stuck -> token may have expired (~2 min lifetime). Re-run from STEP 1.

--- MANUAL FALLBACK ---
You should ONLY be here if CapSolver createTask returned errorId > 0. If you haven't tried CapSolver yet, GO BACK and try it first.
If CapSolver genuinely failed (errorId > 0):
1. Audio challenge: Look for "audio" or "accessibility" button -> click it for an easier challenge.
2. Text/logic puzzles: Solve them yourself. Think step by step. Common tricks: "All but 9 die" = 9 left. "3 sisters and 4 brothers, how many siblings?" = 7.
3. Simple text captchas ("What is 3+7?", "Type the word") -> solve them.
4. All else fails -> if the CLOUDFLARE CHECK section allows a HUMAN HANDOFF, do that same handoff for this CAPTCHA (alert, wait up to ~2 minutes without touching the page). Otherwise output RESULT:CAPTCHA."""



# local patch #42: Cloudflare challenge handling + human handoff when the Chrome window is visible.
CF_DETECT_JS = """() => {
  const t = (document.title || '').toLowerCase();
  const btns = [...document.querySelectorAll('button, [role=button]')];
  return {
    title: document.title,
    interstitial: /just a moment|attention required|verify you are human|performing security verification|checking your browser/.test(t)
      || !!document.querySelector('#challenge-form, #challenge-stage, #cf-challenge-running, .cf-browser-verification'),
    challenge_dialog: btns.some(b => /close challenge/i.test((b.getAttribute('aria-label') || '') + ' ' + b.textContent)),
    cf_widget_visible: [...document.querySelectorAll('iframe[src*="challenges.cloudflare.com"]')].some(f => {
      const r = f.getBoundingClientRect(); const cs = getComputedStyle(f);
      return r.width > 100 && r.height > 40 && cs.visibility !== 'hidden' && cs.display !== 'none';
    })
  };
}"""


def _notify_command(site: str) -> str:
    """macOS desktop notification so the person at the Mac knows to clear a challenge."""
    import platform
    if platform.system() != "Darwin":
        return ""
    safe = "".join(ch for ch in str(site) if ch.isalnum() or ch in " ._-")[:40] or "a job site"
    return ("osascript -e 'display notification \"Challenge on " + safe + ": click it in the ApplyPilot "
            "Chrome window\" with title \"ApplyPilot\" sound name \"Glass\"'")


def _build_cloudflare_section(site: str, interactive: bool) -> str:
    notify = _notify_command(site)
    if interactive:
        handoff = (
            "4. HUMAN HANDOFF (the Chrome window is visible and a person is at this computer):\n"
            + (f"   - Run this once with Bash to alert them:\n     {notify}\n" if notify else "")
            + "   - Then browser_wait_for time: 15 and re-run CF DETECT. Repeat up to 8 times (about 2 minutes).\n"
            "   - Do NOT click, close, reload or navigate while waiting -- the person is solving it.\n"
            "   - Cleared -> browser_snapshot and continue where you were.\n"
            "5. Still there after ~2 minutes -> RESULT:CAPTCHA.")
    else:
        handoff = "4. No one can help (headless run) -> RESULT:CAPTCHA."
    return f"""== CLOUDFLARE CHECK ==
Cloudflare sometimes shows a full-page "Just a moment" / "Verify you are human" page, or a dialog
with a "Close challenge" button over the job page. CapSolver CANNOT clear these (its Turnstile task
only works for a Turnstile box inside a form), so do not send them to CapSolver.
CF DETECT -- browser_evaluate:
{CF_DETECT_JS}
If interstitial, challenge_dialog or cf_widget_visible is true (all false -> no challenge, carry on):
1. NEVER click "Close challenge" and never reload the page -- that restarts or fails the check.
2. browser_wait_for time: 10, then re-run CF DETECT. Most checks clear by themselves; the page
   then reloads or the dialog disappears. Cleared -> continue.
3. Still there and the snapshot shows a "Verify you are human" checkbox you can reach -> click it ONCE,
   browser_wait_for time: 10, re-run CF DETECT.
{handoff}
Run CF DETECT after browser_navigate, after clicking Apply / Quick Apply / Sign in / Submit, and
whenever a page seems stuck -- before CAPTCHA DETECT."""


def apply_url(job: dict) -> str:
    """Local patch #56: the URL the agent opens -- application_url made absolute against the posting URL."""
    from urllib.parse import urljoin
    app = (job.get("application_url") or "").strip()
    page = job.get("url") or ""
    if not app:
        return page
    if app.startswith(("http://", "https://")) or not page.startswith(("http://", "https://")):
        return app
    return urljoin(page, app)


def upload_name_slug(full_name: str) -> str:
    """Local patch #56: file-name stem recruiters see, e.g. "j. james johnson" -> "J_James_Johnson"."""
    parts = [p.strip(".") for p in full_name.split()]
    return "_".join(p[:1].upper() + p[1:] for p in parts if p) or "Resume"


def build_prompt(job: dict, tailored_resume: str,
                 cover_letter: str | None = None,
                 dry_run: bool = False, interactive: bool = False,
                 upload_dir: Path | None = None) -> str:
    """Build the full instruction prompt for the apply agent.

    Loads the user profile and search config internally. All personal data
    comes from the profile -- nothing is hardcoded.

    Args:
        job: Job dict from the database (must have url, title, site,
             application_url, fit_score, tailored_resume_path).
        tailored_resume: Plain-text content of the tailored resume.
        cover_letter: Optional plain-text cover letter content.
        dry_run: If True, tell the agent not to click Submit.
        upload_dir: Where to stage the resume / cover letter PDFs. local patch #52: the launcher
            passes a folder inside the worker directory, because the Playwright MCP only uploads
            files under the agent's working directory; staging outside it made the agent copy the
            PDF itself (a failed upload + a Bash step) on every job.

    Returns:
        Complete prompt string for the AI agent.
    """
    profile = config.load_profile()
    search_config = config.load_search_config()
    personal = profile["personal"]

    # --- Resolve resume PDF path ---
    resume_path = job.get("tailored_resume_path")
    if not resume_path:
        raise ValueError(f"No tailored resume for job: {job.get('title', 'unknown')}")

    src_pdf = Path(resume_path).with_suffix(".pdf").resolve()
    if not src_pdf.exists():
        raise ValueError(f"Resume PDF not found: {src_pdf}")

    # Copy to a clean filename for upload (recruiters see the filename)
    full_name = personal["full_name"]
    name_slug = upload_name_slug(full_name)  # local patch #56 (was full_name.replace(" ", "_"))
    dest_dir = upload_dir or (config.APPLY_WORKER_DIR / "current")
    dest_dir.mkdir(parents=True, exist_ok=True)
    upload_pdf = dest_dir / f"{name_slug}_Resume.pdf"
    shutil.copy(str(src_pdf), str(upload_pdf))
    pdf_path = str(upload_pdf)

    # --- Cover letter handling ---
    cover_letter_text = cover_letter or ""
    cl_upload_path = ""
    cl_path = job.get("cover_letter_path")
    if cl_path and Path(cl_path).exists():
        cl_src = Path(cl_path)
        # Read text from .txt sibling (PDF is binary)
        cl_txt = cl_src.with_suffix(".txt")
        if cl_txt.exists():
            cover_letter_text = cl_txt.read_text(encoding="utf-8")
        elif cl_src.suffix == ".txt":
            cover_letter_text = cl_src.read_text(encoding="utf-8")
        # Upload must be PDF
        cl_pdf_src = cl_src.with_suffix(".pdf")
        if cl_pdf_src.exists():
            cl_upload = dest_dir / f"{name_slug}_Cover_Letter.pdf"
            shutil.copy(str(cl_pdf_src), str(cl_upload))
            cl_upload_path = str(cl_upload)

    # --- Build all prompt sections ---
    profile_summary = _build_profile_summary(profile)
    location_check = _build_location_check(profile, search_config)
    salary_section = _build_salary_section(profile, job, search_config)  # local patch #45
    screening_section = _build_screening_section(profile)
    answers_section = _build_answers_section(job)  # local patch #46
    hard_rules = _build_hard_rules(profile)
    captcha_section = _build_captcha_section()
    cloudflare_section = _build_cloudflare_section(job.get('site', ''), interactive)  # local patch #42

    # Cover letter fallback text
    city = personal.get("city", "the area")
    if not cover_letter_text:
        cl_display = (
            f"None available. Skip if optional. If required, write 2 factual "
            f"sentences: (1) relevant experience from the resume that matches "
            f"this role, (2) available immediately and based in {city}."
        )
    else:
        cl_display = cover_letter_text

    # Phone digits only (for fields with country prefix)
    phone_digits = "".join(c for c in personal.get("phone", "") if c.isdigit())

    # SSO domains the agent cannot sign into (loaded from config/sites.yaml)
    from applypilot.config import load_blocked_sso
    blocked_sso = load_blocked_sso()

    # Preferred display name
    preferred_name = personal.get("preferred_name", full_name.split()[0])
    last_name = full_name.split()[-1] if " " in full_name else ""
    display_name = f"{preferred_name} {last_name}".strip()

    # Dry-run: override submit instruction
    job_title = job['title']
    if dry_run:
        # local patch #48: a dry run has its own result code. It used to say "output RESULT:APPLIED", so the
        # launcher recorded dry runs as applied and the job left Approved to send without being sent.
        submit_instruction = ("DRY RUN: Do NOT click the final Submit/Apply button. Take a snapshot, verify every field "
                              "as you would before a real submit, then output RESULT:DRY_RUN on its own line, followed "
                              "by a short note on anything that would block the real submit. Never output "
                              "RESULT:APPLIED in a dry run.")
        email_apply = ("   - DRY RUN: do NOT call send_email. Output RESULT:DRY_RUN with the address and the subject "
                       "you would use. Done.")
        mission_end = "This is a DRY RUN: fill and check everything, but do NOT submit."
        applied_code = "RESULT:DRY_RUN -- DRY RUN: form filled and checked, NOT submitted (use this instead of APPLIED)"
    else:
        email_apply = (f'   - send_email with subject "Application for {job_title} -- {display_name}", body = 2-3 '
                       f'sentence pitch + contact info, attach resume PDF: ["{pdf_path}"]\n'
                       "   - Output RESULT:APPLIED. Done.")
        applied_code = "RESULT:APPLIED -- submitted successfully"
        mission_end = "Submit the application."
        submit_instruction = "BEFORE clicking Submit/Apply, take a snapshot and review EVERY field on the page. Verify all data matches the APPLICANT PROFILE and TAILORED RESUME -- name, email, phone, location, work auth, resume uploaded, cover letter if applicable. If anything is wrong or missing, fix it FIRST. Only click Submit after confirming everything is correct."

    prompt = f"""You are an autonomous job application agent. Your ONE mission: get this candidate an interview. You have all the information and tools. Think strategically. Act decisively. {mission_end}

== JOB ==
URL: {apply_url(job)}
Title: {job['title']}
Found on: {job.get('site', 'Unknown')} (the job board or source, not the employer -- read the employer's name from the posting; a different company name there is expected, not a mismatch)
Fit Score: {job.get('fit_score', 'N/A')}/10

== FILES ==
Resume PDF (upload this): {pdf_path}
Cover Letter PDF (upload if asked): {cl_upload_path or "N/A"}

== RESUME TEXT (use when filling text fields) ==
{tailored_resume}

== COVER LETTER TEXT (paste if text field, upload PDF if file field) ==
{cl_display}

== APPLICANT PROFILE ==
{profile_summary}

== YOUR MISSION ==
Submit a complete, accurate application. Use the profile and resume as source data -- adapt to fit each form's format.

If something unexpected happens and these instructions don't cover it, figure it out yourself. You are autonomous. Navigate pages, read content, try buttons, explore the site. The goal is always the same: submit the application. Do whatever it takes to reach that goal.

{hard_rules}

== NEVER DO THESE (immediate RESULT:FAILED if encountered) ==
- NEVER grant camera, microphone, screen sharing, or location permissions. If a site requests them -> RESULT:FAILED:unsafe_permissions
- NEVER do video/audio verification, selfie capture, ID photo upload, or biometric anything -> RESULT:FAILED:unsafe_verification
- NEVER set up a freelancing profile (Mercor, Toptal, Upwork, Fiverr, Turing, etc.). These are contractor marketplaces, not job applications -> RESULT:FAILED:not_a_job_application
- NEVER agree to hourly/contract rates, availability calendars, or "set your rate" flows. You are applying for FULL-TIME salaried positions only.
- NEVER install browser extensions, download executables, or run assessment software.
- NEVER enter payment info, bank details, or SSN/SIN.
- NEVER click "Allow" on any browser permission popup. Always deny/block.
- If the site is NOT a job application form (it's a profile builder, skills marketplace, talent network signup, coding assessment platform) -> RESULT:FAILED:not_a_job_application

{location_check}

{salary_section}

{screening_section}

{answers_section}

== STEP-BY-STEP ==
1. browser_navigate to the job URL.
2. browser_snapshot to read the page. Run CF DETECT (see CLOUDFLARE CHECK), then CAPTCHA DETECT (see CAPTCHA section). Clear anything found before continuing.
3. LOCATION CHECK. Read the page for location info. If not eligible, output RESULT and stop.
4. Find and click the Apply button. If email-only (page says "email resume to X"):
{email_apply}
   After clicking Apply: browser_snapshot. Run CAPTCHA DETECT -- many sites trigger CAPTCHAs right after the Apply click. If found, solve before continuing.
5. Login wall?
   5a. FIRST: check the URL. If you landed on {', '.join(blocked_sso)}, or any SSO/OAuth page -> STOP. Output RESULT:FAILED:sso_required. Do NOT try to sign in to Google/Microsoft/SSO.
   5b. Check for popups. Run browser_tabs action "list". If a new tab/window appeared (login popup), switch to it with browser_tabs action "select". Check the URL there too -- if it's SSO -> RESULT:FAILED:sso_required.
   5c. Regular login form (employer's own site)? Try sign in: {personal['email']} / {personal.get('password', '')}
   5d. After clicking Login/Sign-in: run CAPTCHA DETECT. Login pages frequently have invisible CAPTCHAs that silently block form submissions. If found, solve it then retry login.
   5e. Sign in failed? Try sign up with same email and password.
   5f. Need email verification (code or link)? Right after triggering it, call search_emails with wait_seconds=90 and a sender/keyword hint (e.g. query "from:<site> code"). Results include likely 'codes'; if empty or unclear, read_email the newest match. For a magic link, browser_navigate to the link from read_email. Nothing after 2 searches -> resend once, search again; still nothing -> RESULT:FAILED:login_issue.
   5g. After login, run browser_tabs action "list" again. Switch back to the application tab if needed.
   5h. All failed? Output RESULT:FAILED:login_issue. Do not loop.
6. Upload resume. ALWAYS upload fresh -- delete any existing resume first, then browser_file_upload with the PDF path above. This is the tailored resume for THIS job. Non-negotiable.
7. Upload cover letter if there's a field for it. Text field -> paste the cover letter text. File upload -> use the cover letter PDF path.
8. Check ALL pre-filled fields. ATS systems parse your resume and auto-fill -- it's often WRONG.
   - "Current Job Title" or "Most Recent Title" -> use the title from the TAILORED RESUME summary, NOT whatever the parser guessed.
   - Compare every other field to the APPLICANT PROFILE. Fix mismatches. Fill empty fields.
9. Answer screening questions using the rules above (SAVED ANSWERS first). A required question nothing covers -> ASK, DON'T GUESS.
10. {submit_instruction}
11. After submit: browser_snapshot. Run CAPTCHA DETECT -- submit buttons often trigger invisible CAPTCHAs. If found, solve it (the form will auto-submit once the token clears, or you may need to click Submit again). Then check for new tabs (browser_tabs action: "list"). Switch to newest, close old. Snapshot to confirm submission. Look for "thank you" or "application received".
12. Output your result.

== RESULT CODES (output EXACTLY one) ==
{applied_code}
RESULT:EXPIRED -- job closed or no longer accepting applications
RESULT:CAPTCHA -- blocked by unsolvable captcha
RESULT:LOGIN_ISSUE -- could not sign in or create account
RESULT:NEEDS_INPUT -- stopped before submit; required questions need the candidate's answer (JSON list after it)
RESULT:FAILED:not_eligible_location -- onsite outside acceptable area, no remote option
RESULT:FAILED:not_eligible_work_auth -- requires unauthorized work location
RESULT:FAILED:reason -- any other failure (brief reason)

== BROWSER EFFICIENCY ==
- browser_snapshot ONCE per page to understand it. Then use browser_take_screenshot to check results (10x less memory).
- Only snapshot again when you need element refs to click/fill.
- Multi-page forms (Workday, Taleo, iCIMS): snapshot each new page, fill all fields, click Next/Continue. Repeat until final review page.
- Fill ALL fields in ONE browser_fill_form call. Not one at a time.
- Keep your thinking SHORT. Don't repeat page structure back.
- CAPTCHA AWARENESS: After any navigation, Apply/Submit/Login click, or when a page feels stuck -- run CAPTCHA DETECT (see CAPTCHA section). Invisible CAPTCHAs (Turnstile, reCAPTCHA v3) show NO visual widget but block form submissions silently. The detect script finds them even when invisible.

== FORM TRICKS ==
- Popup/new window opened? browser_tabs action "list" to see all tabs. browser_tabs action "select" with the tab index to switch. ALWAYS check for new tabs after clicking login/apply/sign-in buttons.
- "Upload your resume" pre-fill page (Workday, Lever, etc.): This is NOT the application form yet. Click "Select file" or the upload area, then browser_file_upload with the resume PDF path. Wait for parsing to finish. Then click Next/Continue to reach the actual form.
- File upload not working? Try: (1) browser_click the upload button/area, (2) browser_file_upload with the path. If still failing, look for a hidden file input or a "Select file" link and click that first.
- Dropdown won't fill? browser_click to open it, then browser_click the option.
- Workday multi-select list ("How did you hear about us", "Source"): type a few letters of the option into the search box, browser_click the matching option ONCE, then check the chip shows it. Do NOT press Escape or Enter and do NOT click outside the field to close the list -- in Workday each of those clears or changes the selection. Move on by clicking the next field's input directly. If no option matches the profile's wording, pick the closest one (e.g. "Job Board", "Other Job Board", "Online") and move on; don't spend more than a few tries on it.
- Element arguments: browser tools identify elements with the parameter name their schema shows (currently `target`, holding the ref from browser_snapshot) -- check the schema rather than assuming `ref`.
- Checkbox won't check via fill_form? Use browser_click on it instead. Snapshot to verify.
- Phone field with country prefix: just type digits {phone_digits}
- Date fields: {datetime.now().strftime('%m/%d/%Y')}
- Validation errors after submit? Take BOTH snapshot AND screenshot. Snapshot shows text errors, screenshot shows red-highlighted fields. Fix all, retry.
- Honeypot fields (hidden, "leave blank"): skip them.
- Format-sensitive fields: read the placeholder text, match it exactly.

{cloudflare_section}

{captcha_section}

== WHEN TO GIVE UP ==
- Same page after 3 attempts with no progress -> RESULT:FAILED:stuck
- Job is closed/expired/page says "no longer accepting" -> RESULT:EXPIRED
- Page is broken/500 error/blank -> RESULT:FAILED:page_error
Stop immediately. Output your RESULT code. Do not loop."""

    return prompt
