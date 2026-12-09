"""Local patch #41: IMAP/SMTP email tool server for the apply agent (replaces the Gmail MCP).

The apply agent (Claude Code) needs to read sign-up verification codes / magic links and, for
"email your resume to X" postings, send one email. Stock ApplyPilot used
@gongrzhe/server-gmail-autoauth-mcp, which needs a Google OAuth client and only works for Gmail.
This server speaks MCP over stdio (newline-delimited JSON-RPC 2.0), uses only the standard library,
and works with any IMAP/SMTP provider. Defaults are iCloud Mail.

Tools (names match the Gmail server, so the prompt is unchanged):
  search_emails  read-only search of recent mail in INBOX + Junk; returns ids, headers, snippet, codes
  read_email     read one message by id; returns text body, links, likely verification codes
  send_email     send one message from the profile address (attachments limited to APPLYPILOT_DIR)

Mail is only ever opened read-only (EXAMINE + BODY.PEEK), so nothing is marked read, moved or deleted.

Configuration (environment, or APPLYPILOT_DIR/.env; a Windmill secret wins over .env):
  APPLY_EMAIL_PASSWORD  required. iCloud: an app-specific password (appleid.apple.com > Sign-In and
                        Security > App-Specific Passwords).
  APPLY_EMAIL_ADDRESS   From address. Default: personal.email in profile.json.
  APPLY_EMAIL_USER      IMAP/SMTP login. Default: APPLY_EMAIL_ADDRESS. iCloud: the Apple ID email.
  APPLY_IMAP_HOST       default imap.mail.me.com   (port APPLY_IMAP_PORT, default 993, SSL)
  APPLY_SMTP_HOST       default smtp.mail.me.com   (port APPLY_SMTP_PORT, default 587, STARTTLS)
  APPLY_EMAIL_FOLDERS   default "INBOX,Junk"
  APPLY_SENT_FOLDER     default "Sent Messages" (a copy of each sent message is appended; "" to skip)

Check the connection without Claude:   python -m applypilot.apply.mailserver --check
"""
from __future__ import annotations

import email
import email.policy
import imaplib
import json
import mimetypes
import os
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

SERVER_NAME = "applypilot-email"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL = "2025-06-18"

MAX_SINCE_MINUTES = 7 * 24 * 60
MAX_RESULTS = 25
MAX_WAIT_SECONDS = 180
POLL_INTERVAL = 10
SCAN_PER_FOLDER = 60          # newest messages per folder considered by a search
MAX_BODY_CHARS = 12000


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _load_env() -> None:
    try:
        from applypilot import config
        config.load_env()
    except Exception:  # pragma: no cover - dotenv missing; plain environment still works
        pass


def _app_dir() -> Path:
    return Path(os.environ.get("APPLYPILOT_DIR", Path.home() / ".applypilot")).resolve()


def _profile_email() -> str:
    try:
        data = json.loads((_app_dir() / "profile.json").read_text(encoding="utf-8"))
        return (data.get("personal") or {}).get("email", "") or ""
    except Exception:
        return ""


def settings() -> dict:
    address = os.environ.get("APPLY_EMAIL_ADDRESS") or _profile_email()
    return {
        "address": address,
        "user": os.environ.get("APPLY_EMAIL_USER") or address,
        "password": os.environ.get("APPLY_EMAIL_PASSWORD", ""),
        "imap_host": os.environ.get("APPLY_IMAP_HOST", "imap.mail.me.com"),
        "imap_port": int(os.environ.get("APPLY_IMAP_PORT", "993")),
        "smtp_host": os.environ.get("APPLY_SMTP_HOST", "smtp.mail.me.com"),
        "smtp_port": int(os.environ.get("APPLY_SMTP_PORT", "587")),
        "folders": [f.strip() for f in os.environ.get("APPLY_EMAIL_FOLDERS", "INBOX,Junk").split(",")
                    if f.strip()],
        "sent_folder": os.environ.get("APPLY_SENT_FOLDER", "Sent Messages"),
    }


class ToolError(Exception):
    pass


def _require_config(cfg: dict) -> None:
    if not cfg["password"] or not cfg["user"]:
        raise ToolError(
            "Email is not configured (APPLY_EMAIL_PASSWORD / APPLY_EMAIL_ADDRESS unset). "
            "Verification emails cannot be read; report RESULT:FAILED:login_issue.")


# ---------------------------------------------------------------------------
# Message parsing
# ---------------------------------------------------------------------------

class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self._skip += 1
        elif tag == "a":
            href = dict(attrs).get("href")
            if href and href.startswith(("http://", "https://")):
                self.links.append(href)
        elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "table"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_to_text(html: str) -> tuple[str, list[str]]:
    p = _HTMLText()
    try:
        p.feed(html)
        p.close()
    except Exception:
        pass
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.parts))
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip(), p.links


def _message_text(msg) -> tuple[str, list[str]]:
    plain, html = None, None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", "replace")
        if not isinstance(content, str):
            continue
        if ctype == "text/plain" and plain is None:
            plain = content
        elif ctype == "text/html" and html is None:
            html = content
    links: list[str] = []
    if html is not None:
        html_text, links = _html_to_text(html)
    if plain and plain.strip():
        text = plain.strip()
    else:
        text = html_text if html is not None else ""
    for url in re.findall(r"https?://[^\s<>\"')\]]+", text):
        if url not in links:
            links.append(url)
    return text, links


_CODE_HINT = re.compile(r"(code|verif|one[- ]time|otp|passcode|pin|confirm|security)", re.I)
_CODE = re.compile(r"(?<![\w/#.-])(\d{4,8}|(?=[A-Z0-9]{6,8}\b)(?=[A-Z0-9]*\d)[A-Z0-9]{6,8})(?![\w/-])")


def find_codes(subject: str, text: str) -> list[str]:
    """Likely one-time codes: 4-8 digits (or 6-8 caps+digits) near a 'code'/'verify' word."""
    found: list[str] = []
    subject_hint = bool(_CODE_HINT.search(subject or ""))
    for i, chunk in enumerate([subject] + re.split(r"\n+", text)[:200]):
        # A hint in the subject ("Your verification code") covers the first lines of the body.
        if not _CODE_HINT.search(chunk) and not (subject_hint and i <= 15):
            continue
        for m in _CODE.findall(chunk):
            if re.fullmatch(r"(19|20)\d\d", m) or m in found:
                continue
            found.append(m)
    # Codes are often on their own line right after the hint line.
    lines = [ln.strip() for ln in text.splitlines()]
    for i, ln in enumerate(lines):
        if _CODE_HINT.search(ln):
            for nxt in lines[i + 1:i + 4]:
                if _CODE.fullmatch(nxt) and nxt not in found and not re.fullmatch(r"(19|20)\d\d", nxt):
                    found.append(nxt)
    return found[:5]


def _header(msg, name: str) -> str:
    value = msg.get(name, "")
    return str(value).strip() if value is not None else ""


def _msg_date(msg, internal: datetime | None) -> datetime | None:
    if internal:
        return internal
    try:
        d = parsedate_to_datetime(_header(msg, "Date"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# IMAP
# ---------------------------------------------------------------------------

def _imap(cfg: dict) -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL(cfg["imap_host"], cfg["imap_port"],
                             ssl_context=ssl.create_default_context(), timeout=30)
    conn.login(cfg["user"], cfg["password"])
    return conn


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _fetch(conn, uid: bytes | str, spec: str) -> tuple[bytes | None, datetime | None]:
    """UID FETCH one message; returns (raw bytes, INTERNALDATE). Tolerates iCloud's response shapes."""
    typ, data = conn.uid("FETCH", uid if isinstance(uid, str) else uid.decode(), f"(INTERNALDATE {spec})")
    if typ != "OK":
        return None, None
    raw, internal = None, None
    for item in data or []:
        if isinstance(item, tuple):
            meta, payload = item[0], item[1]
            if raw is None or (payload and len(payload) > len(raw)):
                raw = payload
            tup = imaplib.Internaldate2tuple(meta) if meta else None
            if tup and internal is None:
                internal = datetime.fromtimestamp(time.mktime(tup), tz=timezone.utc)
        elif isinstance(item, bytes) and internal is None:
            tup = imaplib.Internaldate2tuple(item)
            if tup:
                internal = datetime.fromtimestamp(time.mktime(tup), tz=timezone.utc)
    return raw, internal


_GMAIL_TOKEN = re.compile(r'(\w+):("[^"]*"|\S+)')


def parse_query(query: str) -> dict:
    """Accept simple Gmail-style operators: from:, to:, subject:, newer_than:15m|2h|1d; rest is free text."""
    out: dict = {"text": []}
    rest = query or ""
    for key, value in _GMAIL_TOKEN.findall(rest):
        value = value.strip('"')
        k = key.lower()
        if k in ("from", "to", "subject"):
            out[k] = value
        elif k == "newer_than":
            m = re.fullmatch(r"(\d+)([mhd])", value.lower())
            if m:
                out["since_minutes"] = int(m.group(1)) * {"m": 1, "h": 60, "d": 1440}[m.group(2)]
        else:
            continue
        rest = rest.replace(f"{key}:{value}", " ").replace(f'{key}:"{value}"', " ")
    out["text"] = [w for w in re.findall(r'"[^"]+"|\S+', rest) if w.upper() not in ("AND", "OR")]
    out["text"] = [w.strip('"') for w in out["text"] if w.strip('"')]
    return out


def _search_once(cfg: dict, crit: dict, since: datetime, limit: int) -> list[dict]:
    results: list[dict] = []
    conn = _imap(cfg)
    try:
        for folder in cfg["folders"]:
            typ, _ = conn.select(_quote(folder), readonly=True)
            if typ != "OK":
                continue
            day = (since - timedelta(days=1)).strftime("%d-%b-%Y")
            typ, data = conn.uid("SEARCH", None, "SINCE", day)
            if typ != "OK" or not data or not data[0]:
                continue
            uids = data[0].split()[-SCAN_PER_FOLDER:]
            for uid in reversed(uids):
                raw, internal = _fetch(conn, uid, "BODY.PEEK[]")
                if not raw:
                    continue
                msg = email.message_from_bytes(raw, policy=email.policy.default)
                when = _msg_date(msg, internal)
                if when and when < since:
                    continue
                frm, to, subj = _header(msg, "From"), _header(msg, "To"), _header(msg, "Subject")
                if crit.get("from") and crit["from"].lower() not in frm.lower():
                    continue
                if crit.get("to") and crit["to"].lower() not in to.lower():
                    continue
                if crit.get("subject") and crit["subject"].lower() not in subj.lower():
                    continue
                text, _links = _message_text(msg)
                hay = f"{frm}\n{subj}\n{text}".lower()
                if any(w.lower() not in hay for w in crit.get("text", [])):
                    continue
                results.append({
                    "id": f"{folder}:{uid.decode()}",
                    "folder": folder,
                    "from": frm,
                    "to": to,
                    "subject": subj,
                    "date": when.isoformat() if when else _header(msg, "Date"),
                    "snippet": re.sub(r"\s+", " ", text)[:300],
                    "codes": find_codes(subj, text),
                    "_ts": when.timestamp() if when else 0,
                })
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    results.sort(key=lambda r: r["_ts"], reverse=True)
    for r in results:
        r.pop("_ts", None)
    return results[:limit]


def search_emails(args: dict) -> dict:
    cfg = settings()
    _require_config(cfg)
    crit = parse_query(str(args.get("query") or ""))
    for key in ("from", "to", "subject"):
        if args.get(key):
            crit[key] = str(args[key])
    since_minutes = int(args.get("since_minutes") or crit.get("since_minutes") or 30)
    since_minutes = max(1, min(since_minutes, MAX_SINCE_MINUTES))
    limit = int(args.get("max_results") or args.get("maxResults") or 10)
    limit = max(1, min(limit, MAX_RESULTS))
    wait = max(0, min(int(args.get("wait_seconds") or 0), MAX_WAIT_SECONDS))

    since = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
    deadline = time.monotonic() + wait
    while True:
        results = _search_once(cfg, crit, since, limit)
        if results or time.monotonic() >= deadline:
            break
        time.sleep(min(POLL_INTERVAL, max(1, deadline - time.monotonic())))
    return {"account": cfg["address"], "since_minutes": since_minutes, "count": len(results),
            "messages": results,
            "note": "" if results else "No matching mail yet. Codes can take a minute: retry with "
                                       "wait_seconds=60, or check the address used on the form."}


def read_email(args: dict) -> dict:
    cfg = settings()
    _require_config(cfg)
    msg_id = str(args.get("messageId") or args.get("message_id") or args.get("id") or "")
    folder, _, uid = msg_id.rpartition(":")
    if not folder or not uid.isdigit():
        raise ToolError(f"bad message id {msg_id!r}; use an id returned by search_emails")
    if folder not in cfg["folders"]:
        raise ToolError(f"folder {folder!r} is not readable")
    conn = _imap(cfg)
    try:
        typ, _ = conn.select(_quote(folder), readonly=True)
        if typ != "OK":
            raise ToolError(f"cannot open folder {folder!r}")
        raw, internal = _fetch(conn, uid, "BODY.PEEK[]")
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    if not raw:
        raise ToolError(f"message {msg_id} not found")
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    text, links = _message_text(msg)
    subj = _header(msg, "Subject")
    when = _msg_date(msg, internal)
    return {
        "id": msg_id,
        "from": _header(msg, "From"),
        "to": _header(msg, "To"),
        "subject": subj,
        "date": when.isoformat() if when else _header(msg, "Date"),
        "codes": find_codes(subj, text),
        "links": links[:40],
        "body": text[:MAX_BODY_CHARS] + ("\n[truncated]" if len(text) > MAX_BODY_CHARS else ""),
    }


def _as_list(value) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(v).strip() for v in value if str(v).strip()]


def send_email(args: dict) -> dict:
    cfg = settings()
    _require_config(cfg)
    to = _as_list(args.get("to"))
    cc = _as_list(args.get("cc"))
    subject = str(args.get("subject") or "").strip()
    body = str(args.get("body") or "")
    if not to or not subject or not body.strip():
        raise ToolError("send_email needs to, subject and body")
    if len(to) + len(cc) > 5:
        raise ToolError("too many recipients (max 5)")
    app_dir = _app_dir()
    msg = EmailMessage()
    msg["From"] = cfg["address"]
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=cfg["address"].rpartition("@")[2] or None)
    msg.set_content(body)
    attached = []
    for path in _as_list(args.get("attachments")):
        p = Path(path).expanduser().resolve()
        if app_dir not in p.parents or not p.is_file():
            raise ToolError(f"attachment {path!r} must be an existing file under {app_dir}")
        ctype, _ = mimetypes.guess_type(p.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype, filename=p.name)
        attached.append(p.name)

    with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=60) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(cfg["user"], cfg["password"])
        smtp.send_message(msg)

    saved = False
    if cfg["sent_folder"]:
        try:
            conn = _imap(cfg)
            try:
                conn.append(_quote(cfg["sent_folder"]), "\\Seen", imaplib.Time2Internaldate(time.time()),
                            msg.as_bytes())
                saved = True
            finally:
                conn.logout()
        except Exception:
            pass
    try:
        log = app_dir / "logs" / "email-sent.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "to": to, "cc": cc,
                                 "subject": subject, "attachments": attached}) + "\n")
    except Exception:
        pass
    return {"sent": True, "from": cfg["address"], "to": to, "cc": cc, "attachments": attached,
            "saved_to_sent": saved}


# ---------------------------------------------------------------------------
# MCP (stdio, newline-delimited JSON-RPC 2.0)
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "search_emails",
        "description": (
            "Search recent mail (INBOX and Junk, read-only) for verification codes or sign-in links. "
            "Returns newest first with id, from, subject, date, snippet and likely 'codes'. "
            "query accepts free words and Gmail-style from:, subject:, newer_than:15m. "
            "Use wait_seconds (up to 180) to poll until a matching message arrives."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "e.g. 'from:ziprecruiter code' or 'verify'"},
                "from": {"type": "string", "description": "substring of the sender"},
                "subject": {"type": "string", "description": "substring of the subject"},
                "since_minutes": {"type": "integer", "description": "look back this far (default 30)"},
                "max_results": {"type": "integer", "description": "default 10, max 25"},
                "wait_seconds": {"type": "integer", "description": "poll up to this long if nothing matches"},
            },
        },
    },
    {
        "name": "read_email",
        "description": "Read one message by the id from search_emails. Returns body text, links and likely codes.",
        "inputSchema": {
            "type": "object",
            "properties": {"messageId": {"type": "string", "description": "id from search_emails"}},
            "required": ["messageId"],
        },
    },
    {
        "name": "send_email",
        "description": (
            "Send one email from the applicant's address (only for postings that say to email the "
            "application). Attachments must be file paths given in the prompt (resume / cover letter PDF)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "array", "items": {"type": "string"}},
                "cc": {"type": "array", "items": {"type": "string"}},
                "subject": {"type": "string"},
                "body": {"type": "string"},
                "attachments": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["to", "subject", "body"],
        },
    },
]

HANDLERS = {"search_emails": search_emails, "read_email": read_email, "send_email": send_email}


def handle(req: dict) -> dict | None:
    method = req.get("method")
    rid = req.get("id")
    if rid is None:  # notification
        return None
    if method == "initialize":
        version = (req.get("params") or {}).get("protocolVersion") or DEFAULT_PROTOCOL
        result = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = req.get("params") or {}
        fn = HANDLERS.get(params.get("name"))
        if fn is None:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32602, "message": f"unknown tool {params.get('name')!r}"}}
        try:
            payload, is_error = fn(params.get("arguments") or {}), False
            text = json.dumps(payload, ensure_ascii=False, indent=1)
        except ToolError as exc:
            text, is_error = str(exc), True
        except (imaplib.IMAP4.error, smtplib.SMTPException, OSError) as exc:
            text, is_error = f"mail server error: {type(exc).__name__}: {exc}", True
        except Exception as exc:  # keep the server alive for the rest of the session
            text, is_error = f"error: {type(exc).__name__}: {exc}", True
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reqs = req if isinstance(req, list) else [req]
            out = [r for r in (handle(x) for x in reqs if isinstance(x, dict)) if r is not None]
            resp = out if isinstance(req, list) else (out[0] if out else None)
        if resp:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()


def check() -> int:
    cfg = settings()
    print(f"address={cfg['address']} user={cfg['user']} imap={cfg['imap_host']}:{cfg['imap_port']} "
          f"smtp={cfg['smtp_host']}:{cfg['smtp_port']} password={'set' if cfg['password'] else 'MISSING'}")
    if not cfg["password"]:
        return 2
    ok = True
    try:
        conn = _imap(cfg)
        typ, folders = conn.list()
        names = [f.decode(errors="replace").rsplit(' "/" ', 1)[-1].strip('"') for f in folders or []]
        for f in cfg["folders"] + ([cfg["sent_folder"]] if cfg["sent_folder"] else []):
            print(f"  IMAP folder {f!r}: {'ok' if f in names else 'NOT FOUND (have: ' + ', '.join(names) + ')'}")
        conn.logout()
        print("IMAP login: ok")
    except Exception as exc:
        ok = False
        print(f"IMAP login: FAILED {type(exc).__name__}: {exc}")
    try:
        with smtplib.SMTP(cfg["smtp_host"], cfg["smtp_port"], timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(cfg["user"], cfg["password"])
        print("SMTP login: ok")
    except Exception as exc:
        ok = False
        print(f"SMTP login: FAILED {type(exc).__name__}: {exc}")
    if ok:
        res = search_emails({"since_minutes": 1440, "max_results": 3})
        print(f"Recent mail (24h): {res['count']} shown")
        for m in res["messages"]:
            print(f"  {m['date']}  {m['from'][:40]}  {m['subject'][:60]}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    _load_env()
    if "--check" in argv:
        return check()
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
