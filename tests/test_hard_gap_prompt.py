"""local patch #57: the hard-gap cap must not fire on softened requirements."""
from applypilot import config
from applypilot.scoring import scorer


def test_hard_gap_block_requires_quote_and_skips_soft_wording(monkeypatch):
    monkeypatch.setattr(config, "load_search_config", lambda: {"scoring": {"hard_gaps": ["CS degree"]}})
    block = scorer._preferences_block()
    assert "HARD GAPS" in block
    assert "quote it" in block
    assert "or equivalent experience" in block
    assert "comparable" in block
    assert "what we look for" in block


def test_no_hard_gap_guidance_without_gaps(monkeypatch):
    monkeypatch.setattr(config, "load_search_config", lambda: {"scoring": {"target_roles": ["SA"]}})
    assert "quote it" not in scorer._preferences_block()
