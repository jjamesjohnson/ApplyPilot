"""Offline tests: no PROJECTS section unless the profile lists real projects (BUGS.md #40).

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_tailor_projects.py -q
"""
from __future__ import annotations

from applypilot.scoring import tailor, validator

NO_PROJECTS = {"personal": {"full_name": "T"}, "resume_facts": {"preserved_projects": []}}
WITH_PROJECTS = {"personal": {"full_name": "T"}, "resume_facts": {"preserved_projects": ["Widget"]}}

DATA = {
    "title": "Solutions Architect",
    "summary": "Builds integrations.",
    "skills": {"Languages": "Python"},
    "experience": [{"header": "Solutions Architect at Wellspring", "bullets": ["Built an MCP server"]}],
    "projects": [{"header": "MCP Server for Enterprise Data Automation",
                  "subtitle": "Python | Wellspring", "bullets": ["Reduced overhead by 60%"]}],
    "education": "School",
}


def test_prompt_omits_projects_when_profile_has_none():
    prompt = tailor._build_tailor_prompt(NO_PROJECTS)
    assert '"projects":' not in prompt
    assert "Do NOT add a projects key" in prompt


def test_prompt_keeps_projects_when_profile_has_them():
    prompt = tailor._build_tailor_prompt(WITH_PROJECTS)
    assert '"projects":[{"header":"Project Name - Description"' in prompt


def test_assembly_drops_llm_projects_without_real_projects():
    text = tailor.assemble_resume_text(DATA, NO_PROJECTS)
    assert "PROJECTS" not in text and "MCP Server for Enterprise" not in text
    assert "EDUCATION" in text


def test_assembly_keeps_projects_when_profile_has_them():
    text = tailor.assemble_resume_text(DATA, WITH_PROJECTS)
    assert "PROJECTS\nMCP Server for Enterprise Data Automation" in text


def test_validator_accepts_missing_or_empty_projects():
    for data in ({k: v for k, v in DATA.items() if k != "projects"}, {**DATA, "projects": []}):
        result = validator.validate_json_fields(data, NO_PROJECTS, mode="normal")
        assert not any("projects" in e for e in result["errors"]), result
