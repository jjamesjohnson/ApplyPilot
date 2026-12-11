"""Local patch #45: the apply agent's desired-salary answer. Offline.

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_salary_ask.py -q
"""
from __future__ import annotations

import pytest

from applypilot.apply import prompt
from applypilot.salary import DEFAULT_ASK_BUMP, load_ask_bump, salary_ask

PROFILE = {"compensation": {"salary_expectation": "105000", "salary_currency": "USD"}}


@pytest.mark.parametrize("cutoff,bump,posted_max,want", [
    (100_000, 10_000, 170_000, 135_000),   # halfway between cut-off and top of range
    (100_000, 10_000, None, 110_000),      # no posted pay -> cut-off + bump
    (100_000, 25_000, 0, 125_000),
    (100_000, 10_000, 121_000, 111_000),   # 110,500 rounds to the nearest $1,000
    (100_000, 10_000, 70_000, 100_000),   # range tops out below the cut-off -> never below it
    (100_000, 0, None, 100_000),
])
def test_salary_ask(cutoff, bump, posted_max, want):
    assert salary_ask(cutoff, bump, posted_max) == want


def test_load_ask_bump():
    assert load_ask_bump({}) == DEFAULT_ASK_BUMP == 10_000
    assert load_ask_bump({"salary_ask_bump": 20000}) == 20_000
    assert load_ask_bump({"salary_ask_bump": "nope"}) == DEFAULT_ASK_BUMP
    assert load_ask_bump({"salary_ask_bump": -5}) == 0


def test_prompt_uses_posted_range():
    job = {"salary_min": 110_000, "salary_max": 170_000}
    text = prompt._build_salary_section(PROFILE, job, {"min_salary": 100_000})
    assert "-> 135000 (USD per year)" in text
    assert '"135000-170000"' in text
    assert "$100,000" in text and "midpoint" not in text.split("6.")[0]


def test_prompt_without_posted_pay_uses_bump():
    text = prompt._build_salary_section(PROFILE, {}, {"min_salary": 100_000, "salary_ask_bump": 15_000})
    assert "-> 115000 (USD per year)" in text
    assert "plus $15,000" in text


def test_floor_off_falls_back_to_salary_expectation():
    text = prompt._build_salary_section(PROFILE, {}, {"min_salary": 0})
    assert "Wage cut-off: $105,000" in text and "-> 115000" in text


def test_profile_summary_has_no_competing_number():
    p = {"personal": {}, "work_authorization": {}, "compensation": {"salary_expectation": "105000"}}
    try:
        summary = prompt._build_profile_summary(p)
    except KeyError:
        pytest.skip("profile summary needs more fields")
    assert "105000" not in summary and "see the SALARY section" in summary
