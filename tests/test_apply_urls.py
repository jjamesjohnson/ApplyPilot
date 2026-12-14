"""Local patch #56: apply links are absolute; the upload file name reads well. Offline.

Incident (2026-12-14 dry run): a Talent.com job stored application_url "/redirect?id=...&action=f-link";
the agent opened it with no host and ended on an aggregator sign-up page (not_a_job_application).

    python -m pytest tests/test_apply_urls.py -q
"""
from __future__ import annotations

import pytest

from applypilot.apply.prompt import apply_url, upload_name_slug


@pytest.mark.parametrize("job,want", [
    ({"url": "https://www.talent.com/view?id=1", "application_url": "/redirect?id=6&action=f-link"},
     "https://www.talent.com/redirect?id=6&action=f-link"),
    ({"url": "https://www.talent.com/view?id=1", "application_url": "https://boards.example/apply"},
     "https://boards.example/apply"),
    ({"url": "https://www.indeed.com/viewjob?jk=1", "application_url": None}, "https://www.indeed.com/viewjob?jk=1"),
    ({"url": "https://www.indeed.com/viewjob?jk=1", "application_url": ""}, "https://www.indeed.com/viewjob?jk=1"),
    ({"url": "relative/only", "application_url": "/x"}, "/x"),   # nothing to resolve against
])
def test_apply_url(job, want):
    assert apply_url(job) == want


@pytest.mark.parametrize("name,want", [
    ("j. james johnson", "J_James_Johnson"),
    ("Pat Example", "Pat_Example"),
    ("mary-jo o'neil", "Mary-jo_O'neil"),
    ("", "Resume"),
])
def test_upload_name_slug(name, want):
    assert upload_name_slug(name) == want
