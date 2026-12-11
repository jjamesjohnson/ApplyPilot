"""Local patch #46: open questions from the apply agent and the saved-answer bank. Offline.

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/test_answers.py -q
"""
from __future__ import annotations

import pytest

from applypilot import answers
from applypilot.database import get_connection, init_db

A, B = "https://example.test/a", "https://example.test/b"

OUTPUT = """Filled every field I could.
RESULT:NEEDS_INPUT
```json
[{"question": "Notice period (months)*", "type": "number", "required": true, "note": "not in profile"},
 {"question": "Current total compensation", "type": "select", "options": ["<100k", "100-150k", "150k+"]}]
```
"""


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "t.db")
    for url in (A, B):
        c.execute("INSERT INTO jobs (url, title, site, apply_status, send_status) "
                  "VALUES (?, 'Analyst', 'zip', 'in_progress', 'approved')", (url,))
    c.commit()
    yield c
    c.close()


def test_parse_needs_input():
    qs = answers.parse_needs_input(OUTPUT)
    assert [q["question"] for q in qs] == ["Notice period (months)*", "Current total compensation"]
    assert qs[0]["field_type"] == "number" and qs[0]["note"] == "not in profile"
    assert qs[1]["options"] == ["<100k", "100-150k", "150k+"] and qs[1]["required"] is True
    assert answers.parse_needs_input("RESULT:APPLIED") is None
    assert answers.parse_needs_input("RESULT:NEEDS_INPUT but no list") == []
    assert answers.parse_needs_input('RESULT:NEEDS_INPUT\n["Willing to travel 50%?"]')[0]["question"] \
        == "Willing to travel 50%?"


def test_norm():
    assert answers.norm("Notice period (months)*") == answers.norm("notice period months (required)")


def test_record_park_answer_requeue(conn):
    qs = answers.parse_needs_input(OUTPUT)
    assert answers.record_questions(conn, A, qs) == 2
    assert answers.record_questions(conn, A, qs) == 0          # same open question is not duplicated
    answers.record_questions(conn, B, qs[:1])
    for url, n in ((A, 2), (B, 1)):
        answers.park_job(conn, url, n)
    st = conn.execute("SELECT apply_status, apply_error, apply_attempts FROM jobs WHERE url=?", (A,)).fetchone()
    assert tuple(st) == ("needs_input", "needs_input: 2 questions", 0)

    a_qs = answers.for_job(conn, A)
    notice = next(q for q in a_qs if q["question"].startswith("Notice"))
    comp = next(q for q in a_qs if q["question"].startswith("Current"))

    # global answer to the notice question also closes B's copy, and B has nothing else open -> requeued
    r = answers.answer(conn, notice["id"], "2 weeks", "global")
    assert len(r["answered"]) == 2 and r["requeued"] == [B]
    assert conn.execute("SELECT apply_status FROM jobs WHERE url=?", (B,)).fetchone()[0] is None
    assert conn.execute("SELECT apply_status FROM jobs WHERE url=?", (A,)).fetchone()[0] == "needs_input"

    r = answers.answer(conn, comp["id"], "150k+", "job")
    assert r["requeued"] == [A]
    assert conn.execute("SELECT apply_status, apply_error FROM jobs WHERE url=?", (A,)).fetchone()[:] == (None, None)

    # the prompt bank: global answers for every job, job answers only for their job
    assert ("Notice period (months)*", "2 weeks") in answers.saved_for(conn, B)
    assert all(q != "Current total compensation" for q, _ in answers.saved_for(conn, B))
    assert ("Current total compensation", "150k+") in answers.saved_for(conn, A)
    assert len(answers.bank(conn)) == 3

    with pytest.raises(ValueError):
        answers.answer(conn, comp["id"], "   ")
    with pytest.raises(KeyError):
        answers.answer(conn, 999, "x")


def test_suggestion_and_delete_requeues(conn):
    answers.record_questions(conn, A, [{"question": "Notice period?"}])
    q = answers.for_job(conn, A)[0]
    answers.answer(conn, q["id"], "2 weeks")
    answers.record_questions(conn, B, [{"question": "Notice period"}])   # asked again in other wording
    answers.park_job(conn, B, 1)
    q_b = answers.for_job(conn, B)[0]
    assert q_b["status"] == "open" and q_b["suggested"] == "2 weeks"
    answers.delete(conn, q_b["id"])                                     # nothing open left -> back in the queue
    assert conn.execute("SELECT apply_status FROM jobs WHERE url=?", (B,)).fetchone()[0] is None


def test_prompt_section(conn, monkeypatch):
    from applypilot.apply import prompt

    answers.record_questions(conn, A, [{"question": "Notice period"}])
    answers.answer(conn, answers.for_job(conn, A)[0]["id"], "2 weeks")
    monkeypatch.setattr("applypilot.database.get_connection", lambda *a, **k: conn)
    text = prompt._build_answers_section({"url": B})
    assert "Q: Notice period\n  A: 2 weeks" in text
    assert "RESULT:NEEDS_INPUT" in text and "Prefer not to answer" in text
