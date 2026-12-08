"""Required-clearance pre-filter (local patch -- not part of upstream applypilot 0.3.0, BUGS.md #31).

If searches.yaml has ``skip_required_clearance: true``, jobs whose description REQUIRES an
already-active Secret / Top Secret / TS/SCI clearance get fit_score=0 ("CLEARANCE_REQUIRED")
at scoring time without an LLM call.

NOT triggered by: "ability to obtain", "eligibility for", "or ability to obtain one",
Public Trust, "Not Required", or clearance listed under optional headers
("Even Better If", "Preferred Qualifications", "Nice to have", "Stand out", "Bonus", "plus").
Reversible: set the flag false (or tune the regex) and the next ``run score`` re-queues
CLEARANCE_REQUIRED jobs that no longer match.
"""
from __future__ import annotations

import re
LEVEL = r"(?:top[\s-]+secret|secret|ts\s*/\s*sci|ts\.sci|ts)"
G = r"(?:[^.;\n]|(?<=[A-Z])\.)"     # gap char: anything but a sentence end (allows the dots in "U.S.")
POS = [
  rf"\bactive\b{G}{{0,40}}?\b{LEVEL}\b{G}{{0,40}}?\bclearance\b",
  rf"\bactive\s+(?:security\s+)?clearance\s*\(?\s*{LEVEL}\b",
  rf"\bclearance\s*:\s*active\b{G}{{0,30}}\b{LEVEL}\b",
  rf"\b{LEVEL}\b{G}{{0,40}}?\bclearance\s+(?:is\s+|are\s+)?(?:required|mandatory|a must)\b",
  rf"\bclearance(?:\s+type)?\s+required\s*:\s*(?:minimum\s+)?(?:interim\s+|temporary\s+|final\s+)?{LEVEL}\b",
]
# optional-section headers anywhere in the preceding ~120 chars
NEG_SECTION = r"even better|nice to have|stand out|preferred qualifications|bonus|desired qualifications|\bplus\b"
# same-sentence qualifiers that make the clearance obtainable/optional
NEG_SENTENCE = r"(ability|able|eligib\w*)\s+(to\s+)?(obtain|for|be)|obtain and maintain|preferred|desired"
NEG_AFTER  = r"^{G}{{0,25}}?\b(or|and/or)\s+(the\s+)?(ability|able|eligib\w*)\b|^\W{{0,3}}(is\s+|are\s+)?(strongly\s+)?(preferred|desired|a plus|encouraged|nice)|^{G}{{0,40}}strongly encouraged".format(G=G)
POS_RE=[re.compile(p,re.I) for p in POS]
NS=re.compile(NEG_SECTION,re.I); NSEN=re.compile(NEG_SENTENCE,re.I); NA=re.compile(NEG_AFTER,re.I)
SENT_END = re.compile(r"(?<![A-Z])[.;!?](?=\s)|\n|\*\s|•")

def clearance_required(text):
    """Return a snippet if the posting REQUIRES an already-active Secret/TS/TS-SCI clearance, else None."""
    if not text: return None
    for rx in POS_RE:
        for m in rx.finditer(text):
            window = text[max(0, m.start()-120):m.start()]
            sentence = SENT_END.split(window)[-1]
            after = text[m.end():m.end()+80]
            if NS.search(window) or NSEN.search(sentence) or NA.search(after): continue
            return re.sub(r"\s+"," ",text[max(0,m.start()-40):m.end()+40]).strip()
    return None


CLEARANCE_TAG = "CLEARANCE_REQUIRED"


def enabled(search_cfg: dict | None = None) -> bool:
    if search_cfg is None:
        from applypilot import config
        search_cfg = config.load_search_config() or {}
    return bool(search_cfg.get("skip_required_clearance", False))


def requeue(conn, is_enabled: bool) -> int:
    """Re-queue CLEARANCE_REQUIRED jobs if the gate is off or the posting no longer matches."""
    rows = conn.execute(
        "SELECT url, full_description FROM jobs WHERE fit_score = 0 AND score_reasoning LIKE ?",
        (CLEARANCE_TAG + "%",),
    ).fetchall()
    n = 0
    for url, desc in rows:
        if not is_enabled or not clearance_required(desc):
            conn.execute(
                "UPDATE jobs SET fit_score = NULL, score_reasoning = NULL, scored_at = NULL WHERE url = ?",
                (url,),
            )
            n += 1
    conn.commit()
    return n
