"""Local patch #36: ZipRecruiter redirect-follow, pacing, 429 handling, detail skip.

Offline -- no request reaches ziprecruiter.com.
"""
from types import SimpleNamespace

import pytest

from applypilot.discovery import jobspy as ap_js


class Resp(SimpleNamespace):
    pass


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    sleeps = []
    monkeypatch.setattr(ap_js.time, "sleep", lambda s: sleeps.append(s))
    ap_js._ZR_STATE.update(last=0.0, paused=False, known=set(),
                           cfg={"min_interval": 4, "jitter": 0,
                                "max_retry_after": 300, "fetch_known_details": False})
    yield sleeps
    ap_js._ZR_STATE.update(last=0.0, paused=False, known=None, cfg=None)


def fake(statuses, retry_after="180"):
    calls = []

    def request(method, url, *a, **k):
        calls.append(url)
        code = statuses.pop(0)
        return Resp(status_code=code, headers={"retry-after": retry_after} if code == 429 else {})
    return request, calls


def test_session_follows_redirects_and_is_paced():
    import jobspy.ziprecruiter as zr
    from jobspy.util import TLSRotating
    s = zr.create_session(TLSRotating(None), SimpleNamespace(ca_cert=None, user_agent=None))
    assert s.allow_redirects is True
    assert getattr(s.request, "__name__", "") == "paced"


def test_429_waits_retry_after_once_then_succeeds(fresh_state):
    request, calls = fake([429, 200])
    r = ap_js._zr_paced(request)("GET", "https://www.ziprecruiter.com/jobs-search")
    assert r.status_code == 200 and len(calls) == 2
    assert any(s >= 180 for s in fresh_state)
    assert ap_js._ZR_STATE["paused"] is False


def test_second_429_trips_breaker_and_skips_rest(fresh_state):
    request, calls = fake([429, 429])
    paced = ap_js._zr_paced(request)
    assert paced("GET", "u").status_code == 429
    assert ap_js._ZR_STATE["paused"] is True
    with pytest.raises(RuntimeError, match="skipped"):
        paced("GET", "u2")
    assert len(calls) == 2  # no request after the breaker trips


def test_retry_after_over_cap_pauses_without_waiting(fresh_state):
    request, calls = fake([429], retry_after="3600")
    assert ap_js._zr_paced(request)("GET", "u").status_code == 429
    assert ap_js._ZR_STATE["paused"] is True
    assert not any(s >= 300 for s in fresh_state) and len(calls) == 1


def test_403_challenge_trips_breaker_immediately(fresh_state):
    request, calls = fake([403])
    paced = ap_js._zr_paced(request)
    assert paced("GET", "u").status_code == 403
    assert ap_js._ZR_STATE["paused"] is True
    with pytest.raises(RuntimeError):
        paced("GET", "u2")
    assert len(calls) == 1


def test_known_urls_skip_detail_fetch():
    import jobspy.ziprecruiter as zr
    ap_js._ZR_STATE["known"] = {"https://www.ziprecruiter.com/c/x/Job/a"}
    fetched = []
    orig = zr.ZipRecruiter._fetch_details.__closure__  # patched wrapper exists
    assert orig is not None
    scraper = zr.ZipRecruiter.__new__(zr.ZipRecruiter)
    scraper.session = SimpleNamespace(get=lambda url, **k: fetched.append(url) or Resp(status_code=500, text=""))
    scraper.scraper_input = SimpleNamespace(description_format=None)
    scraper.warnings, scraper.log = [], SimpleNamespace(warning=lambda *a: None)
    scraper.warn = lambda m: None
    assert zr.ZipRecruiter._fetch_details(scraper, "a", "https://www.ziprecruiter.com/c/x/Job/a") == {}
    assert fetched == []
    zr.ZipRecruiter._fetch_details(scraper, "b", "https://www.ziprecruiter.com/c/x/Job/b")
    assert fetched == ["https://www.ziprecruiter.com/c/x/Job/b"]
    zr.ZipRecruiter._fetch_details(scraper, "b", "https://www.ziprecruiter.com/c/x/Job/b")
    assert len(fetched) == 1  # second sighting in the same run is skipped
