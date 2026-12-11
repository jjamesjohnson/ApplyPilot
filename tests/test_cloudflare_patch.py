"""Local patch #42: Cloudflare challenge handling, human handoff, fewer automation signals. Offline."""
import inspect

from applypilot.apply import chrome, launcher
from applypilot.apply import prompt as pm


def test_interactive_section_has_handoff_and_never_close():
    s = pm._build_cloudflare_section("zip_recruiter", interactive=True)
    assert "HUMAN HANDOFF" in s and "NEVER click \"Close challenge\"" in s
    assert "RESULT:CAPTCHA" in s and "CapSolver CANNOT" in s


def test_headless_section_gives_up_without_waiting_for_a_person():
    s = pm._build_cloudflare_section("zip_recruiter", interactive=False)
    assert "HUMAN HANDOFF" not in s and "osascript" not in s
    assert "(headless run) -> RESULT:CAPTCHA" in s


def test_notify_command_strips_shell_characters(monkeypatch):
    import platform
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    cmd = pm._notify_command("evil'; rm -rf ~ #\"")
    assert "rm -rf ~" not in cmd.replace("evil rm -rf", "")  # quotes/; removed, so nothing can break out
    assert cmd.count("'") == 2 and ";" not in cmd


def test_detect_js_ignores_hidden_turnstile_iframes():
    assert "cf_widget_visible" in pm.CF_DETECT_JS and "getBoundingClientRect" in pm.CF_DETECT_JS
    assert "close challenge" in pm.CF_DETECT_JS


def test_mcp_has_no_viewport_emulation():
    args = launcher._make_mcp_config(9222)["mcpServers"]["playwright"]["args"]
    assert not any(a.startswith("--viewport-size") for a in args)


def test_chrome_flags_no_fake_media_and_window_matches_viewport(monkeypatch):
    src = inspect.getsource(chrome.launch_chrome)
    assert "--use-fake-device-for-media-stream" not in src
    assert "--use-fake-ui-for-media-stream" not in src
    monkeypatch.setitem(chrome.config.DEFAULTS, "viewport", "1280x900")
    assert chrome._window_size() == "1280,990"


def test_run_job_passes_interactive_from_headless():
    src = inspect.getsource(launcher.run_job)
    assert "interactive=not headless" in src
    assert "headless=headless" in inspect.getsource(launcher.worker_loop)
