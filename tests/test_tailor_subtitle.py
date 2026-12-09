"""Offline tests for experience subtitles in tailored resumes (BUGS.md #39).

The experience line under "Title at Company" must come from the base resume
(Location | Dates), never from the LLM's keyword list.

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_tailor_subtitle.py -q
"""
from __future__ import annotations

from applypilot.scoring import pdf, tailor

BASE = """RESUME: test

== CONTACT ==
Location: Minneapolis, MN

== WORK EXPERIENCE ==
--- Job 1 (current) ---
Company: Wellspring
Title: Solutions Architect
Location: Remote
- did things

--- Job 2 ---
Company: Apruve
Title: Sr. Implementation Engineer
Location: Minneapolis, MN
Dates: 2017-2019
- did things

== VOLUNTEER EXPERIENCE ==
Title: IT Admin (Volunteer)

== SKILLS ==
Company: Not A Job
"""

DATA = {
    "title": "Staff API Solutions Architect",
    "summary": "Builds integrations.",
    "skills": {"Languages": "Python"},
    "experience": [
        {"header": "Solutions Architect at Wellspring",
         "subtitle": "Python, MCP, REST APIs, JSON, D3 | Current", "bullets": ["Built an MCP server"]},
        {"header": "Sr. Implementation Engineer at Apruve",
         "subtitle": "SQL, Python | Previous", "bullets": ["Built ERP integrations"]},
        {"header": "Engineer at Unknown Co", "subtitle": "Go | 2 years", "bullets": ["Did work"]},
    ],
    "projects": [],
    "education": "School",
}


def test_parse_base_jobs_reads_experience_sections_only():
    jobs = tailor.parse_base_jobs(BASE)
    assert [j["company"] for j in jobs] == ["Wellspring", "Apruve"]
    assert jobs[0]["location"] == "Remote" and "dates" not in jobs[0]
    assert jobs[1]["dates"] == "2017-2019"


def test_subtitle_comes_from_base_resume_not_llm():
    text = tailor.assemble_resume_text(DATA, {"personal": {"full_name": "T"}}, BASE)
    assert "MCP, REST APIs" not in text and "Current" not in text and "Previous" not in text
    assert "Go | 2 years" not in text
    entries = pdf.parse_entries(text.split("EXPERIENCE\n", 1)[1].split("EDUCATION", 1)[0])
    assert [(e["title"], e["subtitle"]) for e in entries] == [
        ("Solutions Architect at Wellspring", "Remote"),
        ("Sr. Implementation Engineer at Apruve", "Minneapolis, MN | 2017-2019"),
        ("Engineer at Unknown Co", ""),
    ]
    assert entries[2]["bullets"] == ["Did work"]


def test_prompt_no_longer_asks_for_tech_subtitle():
    prompt = tailor._build_tailor_prompt({})
    exp_schema = prompt.split('"experience":', 1)[1].split('"projects":', 1)[0]
    assert "subtitle" not in exp_schema
