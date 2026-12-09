"""Local patch #41: IMAP/SMTP email tool server. Offline -- no mail server is contacted."""
import io
import json
from email.message import EmailMessage

import pytest

from applypilot.apply import mailserver as ms


def _rpc(*reqs):
    out = io.StringIO()
    ms.serve(io.StringIO("".join(json.dumps(r) + "\n" for r in reqs)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_initialize_and_list_tools():
    init, tools = _rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in init["result"]["capabilities"]
    assert {t["name"] for t in tools["result"]["tools"]} == {"search_emails", "read_email", "send_email"}


def test_unconfigured_is_a_tool_error_not_a_crash(monkeypatch, tmp_path):
    monkeypatch.setenv("APPLYPILOT_DIR", str(tmp_path))
    monkeypatch.delenv("APPLY_EMAIL_PASSWORD", raising=False)
    (resp,) = _rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "search_emails", "arguments": {}}})
    assert resp["result"]["isError"] is True
    assert "not configured" in resp["result"]["content"][0]["text"]


def test_unknown_method_and_tool():
    a, b = _rpc({"jsonrpc": "2.0", "id": 4, "method": "nope"},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "delete_email"}})
    assert a["error"]["code"] == -32601
    assert b["error"]["code"] == -32602


def test_profile_email_is_default_address(monkeypatch, tmp_path):
    (tmp_path / "profile.json").write_text(json.dumps({"personal": {"email": "a@icloud.com"}}))
    monkeypatch.setenv("APPLYPILOT_DIR", str(tmp_path))
    for k in ("APPLY_EMAIL_ADDRESS", "APPLY_EMAIL_USER"):
        monkeypatch.delenv(k, raising=False)
    cfg = ms.settings()
    assert cfg["address"] == cfg["user"] == "a@icloud.com"
    assert cfg["imap_host"] == "imap.mail.me.com" and cfg["folders"] == ["INBOX", "Junk"]


@pytest.mark.parametrize("subject,text,expect", [
    ("Your verification code", "Use 482913 to continue.", ["482913"]),
    ("Welcome", "Your one-time passcode is:\n\n  731204\n\nIt expires in 10 minutes.", ["731204"]),
    ("Confirm your email", "Your code: K7Q2ZP", ["K7Q2ZP"]),
    ("Newsletter", "Call (612) 483-4659 in 2026", []),
])
def test_find_codes(subject, text, expect):
    assert ms.find_codes(subject, text) == expect


def test_parse_query_gmail_operators():
    q = ms.parse_query('from:ziprecruiter subject:"verify your" newer_than:2h code')
    assert q["from"] == "ziprecruiter" and q["subject"] == "verify your"
    assert q["since_minutes"] == 120 and q["text"] == ["code"]


def test_html_body_text_and_links():
    m = EmailMessage()
    m["Subject"] = "Sign in"
    m.set_content("plain fallback")
    m.add_alternative('<html><head><style>x{}</style></head><body><p>Click '
                      '<a href="https://example.com/magic?t=1">here</a></p></body></html>', subtype="html")
    text, links = ms._message_text(m)
    assert text == "plain fallback"
    assert links == ["https://example.com/magic?t=1"]


def test_send_rejects_attachment_outside_app_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("APPLYPILOT_DIR", str(tmp_path / "app"))
    monkeypatch.setenv("APPLY_EMAIL_PASSWORD", "x")
    monkeypatch.setenv("APPLY_EMAIL_ADDRESS", "a@icloud.com")
    (tmp_path / "secret.txt").write_text("no")
    with pytest.raises(ms.ToolError, match="must be an existing file under"):
        ms.send_email({"to": ["hr@example.com"], "subject": "s", "body": "b",
                       "attachments": [str(tmp_path / "secret.txt")]})
