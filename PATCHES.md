# Local patches

Changes this fork (`local` branch) carries on top of upstream ApplyPilot 0.3.0.
Patches #1-#34 are one commit (`Local patches #1-#34 on ApplyPilot 0.3.0`); #35 onward are one commit each,
with the patch number in the commit subject. Code changes are marked `local patch #N` in comments.

Status: **FIXED** = bug fixed · **CHANGED** = behaviour changed on purpose · **WORKAROUND** = config only ·
**OPEN** = known, not addressed · *(env)* = environment fix, no code change.

## Discovery

| # | Issue | Status |
|---|---|---|
| 1 | JobSpy stage crashes on import — `curl_cffi` missing | FIXED (env) |
| 2 | Example config uses `boards:`, code reads `sites:` | WORKAROUND |
| 3 | Example config `country:` key is ignored | OPEN (harmless for US) |
| 4 | Default board list omits Glassdoor and Google | WORKAROUND |
| 5 | Remote jobs dropped by location filter (~68% of remote results) | FIXED |
| 6 | Google Jobs returns nothing | OPEN |
| 7 | Glassdoor salary *estimates* stored as posted pay | FIXED |

## Filtering / scoring

| # | Issue | Status |
|---|---|---|
| 8 | Wage floor & title exclusions only applied after storage | FIXED |
| 9 | `run tailor` skips title/wage rescreen | FIXED |
| 10 | Scoring prompt measures skill overlap only, biased toward dev roles | FIXED |
| 11 | Hardcoded `fit_score >= 7` ignores `--min-score` | OPEN (cosmetic) |

## Discovery — Workday & location filter

| # | Issue | Status |
|---|---|---|
| 12 | Workday jobs stored with blank location → location filter bypassed | FIXED |
| 13 | Multi-location postings rejected if *any* location is foreign | FIXED |
| 14 | Location matching is plain substring | WORKAROUND |
| 15 | `exclude_titles` documented but never implemented | FIXED |
| 16 | No salary extraction for Workday (or any description-only pay) | FIXED |

## Auto-apply (`applypilot apply`)

| # | Issue | Status |
|---|---|---|
| 17 | `--url` can never target a never-attempted job (NULL comparison) | FIXED |
| 18 | `--url` on an untailored job fails silently | OPEN |
| 19 | Missing tailored PDF crashes the worker with an opaque traceback | OPEN |
| 20 | Launcher errors don't count as attempts → same job retried forever | OPEN |
| 21 | Chrome profile copy crashes on macOS (TCC) | WORKAROUND |
| 22 | Jobs can be left `in_progress` forever | FIXED (see #53) |
| 23 | `--mark-failed ""` silently runs a real apply | OPEN |
| 24 | Gmail MCP always configured, fails when not set up | FIXED (see #41) |

## Tailoring / misc

| # | Issue | Status |
|---|---|---|
| 25 | Tailored file names collide for duplicate titles | OPEN |
| 26 | `doctor` labels Anthropic's endpoint as "Local" | OPEN (cosmetic) |

## Enrichment

| # | Issue | Status |
|---|---|---|
| 27 | ZipRecruiter jobs never get a description (Cloudflare) | FIXED |
| 28 | Bot-challenge pages are sent to the LLM | FIXED |

## Scoring cost

| # | Issue | Status |
|---|---|---|
| 29 | Every non-excluded title goes to the LLM (no positive title gate) | FIXED |
| 30 | Scorer wrote results only after the whole loop | FIXED |
| 31 | Clearance-required postings still cost an LLM call | FIXED |

## Dashboard

| # | Issue | Status |
|---|---|---|
| 32 | Rule-skipped jobs are invisible; "Scored by LLM" counts them | FIXED |

## Approval

| # | Issue | Status |
|---|---|---|
| 33 | No human approval between scoring and tailoring/applying | FIXED |
| 34 | `apply --url` with an Indeed (or any query-string) URL targets the wrong job | FIXED |
| 35 | Rejecting only worked at one point; no check of the tailored resume before apply | FIXED |
| 36 | ZipRecruiter discovery always failed: "response status code 307" then "403 (blocked: use a proxy)" | FIXED |
| 37 | Every discover ran every search against every board in one burst | CHANGED |
| 38 | Reject reasons were a fixed dropdown and could not be added or changed later | CHANGED |
| 39 | Tailored resumes put a skill list (and "Current"/"Previous") under every job, dropping the location | FIXED |
| 40 | Tailored resumes always had a PROJECTS section, made from repeated job bullets | FIXED |
| 41 | Agent could not read email verification codes (Gmail MCP never authorized) | FIXED |
| 42 | Cloudflare challenge on ZipRecruiter during apply had to be solved by hand | CHANGED |
| 43 | EEO questions always answered "Decline", ignoring profile.json | FIXED |
| 44 | Tailoring on Haiku needed retries and made up skills | CHANGED |
| 45 | Apply agent answered desired salary with the posted midpoint | CHANGED |
| 46 | Apply agent guessed answers to one-off required questions (notice period "0", total comp "Prefer not to answer") | CHANGED |
| 47 | Apply runs exited with SIGKILL (-9) mid-job when anything else imported the launcher; Cancel/skip stopped the whole run | FIXED |
| 48 | Dry runs were recorded as applied: the prompt told the agent to output `RESULT:APPLIED`, and the launcher matched `RESULT:APPLIED` anywhere in the output, even in "I'm not emitting RESULT:APPLIED". The job left *Approved to send* without being sent | FIXED |
| 51 | Apply failed at once with "Credit balance is too low" when `ANTHROPIC_API_KEY` was out of credit, recorded `no_result_line` and used an attempt. Now it reruns the job on the Claude Code login; if that also fails, the job goes back to the queue (no attempt used) and the run stops. `APPLYPILOT_CLAUDE_AUTH=auto\|login\|api_key` | FIXED |
| 52 | Apply runs had avoidable friction: apply refused to start without an HTTP LLM key (GEMINI/OPENAI/LLM_URL) though it only uses the Claude Code CLI + Chrome; the resume PDF was staged outside the agent's working directory, so every upload failed once and the agent copied the file with Bash; the prompt called the job board ("indeed") the company, so the agent reported a "company mismatch" | FIXED |
| 53 | A run stopped hard mid-job (SIGKILL, crash, sleep) left its job `in_progress`, and every later run, `--url` included, skipped it for good (5 jobs stuck since 2026-12-11). Each apply run now first releases claims older than 2 hours (`APPLYPILOT_STALE_LOCK_MINUTES`), without counting an attempt | FIXED |
| 54 | A multi-job dry run checked the same job every time: a dry run puts the job back in the queue, and the queue always hands out the top-scored job first. Each run now skips jobs it already picked up | FIXED |
| 55 | Scoring failed when the HTTP LLM (GEMINI/OPENAI/LLM_URL) was missing or rejected: no fallback to the Claude Code CLI, and every job got `score=0 "LLM error"`. Scoring, enrichment and smart extract now retry on the Claude Code CLI (`CLAUDE_MODEL_SCORE`, default sonnet); an account-level failure (no key, bad key, no credit, rate limit, unreachable) moves the rest of the run to the CLI. If the CLI is also unavailable, scoring stops and the jobs stay unscored. `LLM_CLI_FALLBACK=0` turns it off | FIXED |
| 56 | Dry run of all ready jobs (2026-12-14) showed: Talent.com apply links stored as relative paths ("/redirect?id=...") sent the agent to an aggregator sign-up page; on Workday's "How did you hear" multi-select the agent spent ~40 steps because Escape/Enter/clicking away clears the choice; the agent called browser tools with `ref` instead of `target`; the uploaded resume was named `j._james_johnson_Resume.pdf`. Apply links are now made absolute (at scrape and at apply time), the prompt covers the Workday list and the argument name, and the file is `J_James_Johnson_Resume.pdf` | FIXED |
| 57 | Hard-gap cap (score ≤5) fired on requirements the posting softens: "Boomi or a comparable platform such as MuleSoft", degrees with "or equivalent work experience", and items under "things we look for". A 50-job sample of jobs scored below 7 (2026-12-14) found the scorer claiming "no equivalent alternative" where the posting has one. The prompt now requires quoting the hard requirement line and skips the cap for alternatives and soft headings | FIXED |
| 58 | Sales, pre-sales, director, VP, manager and project-manager titles were scored by the LLM, then rejected by hand (74 of the 233 rejected jobs match). A mechanical role gate (`score_gate.py`, no LLM) now holds them back: `jobs.score_hold` names the group, `run score` skips held jobs, and an IC noun before "manager" ("Implementation Analyst / Manager") is not held. The web console's *Waiting for scoring* page has an **Unfiltered** tab that lists the held jobs; **Send to scoring** releases one and the gate never holds it again (**Back to gate** undoes that). Edit or turn off via `score_gate:` in searches.yaml | CHANGED |
