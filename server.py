import os
import json
import logging
import imaplib
import smtplib
import contextvars
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import make_msgid
from mcp.server.fastmcp import FastMCP
from starlette.datastructures import Headers
from mcp.server.transport_security import TransportSecuritySettings
from mail_helpers import (
    parse_list_line,
    parse_status_unseen,
    parse_fetch_stream,
    parse_fetch_payload,
    rebuild_fetch_stream,
    parse_headers,
    make_snippet,
    decode_body,
    strip_html,
    text_part_index,
    text_part_subtype,
    text_part_charset,
    attachment_names,
)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mail-mcp")

# ── Config ──────────────────────────────────────────────────────────────────────

IMAP_HOST = os.environ.get("IMAP_HOST", "imap.mail.me.com")
IMAP_PORT = int(os.environ.get("IMAP_PORT", "993"))
IMAP_USER = os.environ.get("IMAP_USER", "")
IMAP_PASSWORD = os.environ.get("IMAP_PASSWORD", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.mail.me.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
# SMTP defaults to the IMAP credentials (iCloud uses one app-specific
# password for both).
SMTP_USER = os.environ.get("SMTP_USER", IMAP_USER)
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", IMAP_PASSWORD)

DEFAULT_FOLDER = "INBOX"
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
# Socket timeout for IMAP/SMTP so a dead network can't hang a tool call.
IO_TIMEOUT = 30

# Multi-account config: MAIL_CONFIG_FILE (path) or MAIL_CONFIG (inline JSON).
# {"accounts": {id: {imap_host, imap_user, ...}}, "tokens": {token: [account ids]}}.
# No config = the single env-var account ("default"), open access, as before.

def load_mail_config() -> tuple[dict, dict]:
    """Load the multi-account config; ({}, {}) when none is set."""
    raw = ""
    if os.environ.get("MAIL_CONFIG_FILE"):
        with open(os.environ["MAIL_CONFIG_FILE"]) as f:
            raw = f.read()
    elif os.environ.get("MAIL_CONFIG"):
        raw = os.environ["MAIL_CONFIG"]
    if not raw:
        return {}, {}
    cfg = json.loads(raw)
    accounts = cfg.get("accounts") or {}
    tokens = cfg.get("tokens") or {}
    return accounts, {str(t): frozenset(v) for t, v in tokens.items()}


ACCOUNTS, TOKENS = load_mail_config()

# ── Accounts & token auth ──────────────────────────────────────────────────────

# Accounts the session's Bearer token may use; None = no token (open access).
# An unknown token gets an empty set: gated, but authorized for nothing.
# The token is read from the request that opens the session (initialize):
# streamable-HTTP processes tool calls in the session's own task, so the
# value set there persists for the whole session and is isolated per session.
authorized_accounts: contextvars.ContextVar[frozenset | None] = \
    contextvars.ContextVar("mail_authorized_accounts", default=None)


def _account_creds(account: str) -> dict:
    """Credentials for an account id: env-var values, config overrides.

    "default" is always the env-var account; any other id must be defined in
    the config's `accounts` map. Missing fields fall back to the env-var
    values, so {"imap_user", "imap_password"} is a complete override.
    """
    creds = {
        "imap_host": IMAP_HOST, "imap_port": IMAP_PORT,
        "imap_user": IMAP_USER, "imap_password": IMAP_PASSWORD,
        "smtp_host": SMTP_HOST, "smtp_port": SMTP_PORT,
        "smtp_user": SMTP_USER, "smtp_password": SMTP_PASSWORD,
    }
    if account in ACCOUNTS:
        creds.update(ACCOUNTS[account])
    elif account != "default":
        raise ValueError(f"unknown account {account!r}")
    return creds


def _resolve_account(requested: str | None = None) -> str:
    """Check `requested` (default "default") against the session's token.

    No token = open access (today's behavior). With a token, the account
    must be in its authorized set, else PermissionError.
    """
    account = requested or "default"
    auth = authorized_accounts.get()
    if auth is not None and account not in auth:
        raise PermissionError(
            f"token not authorized for account {account!r} "
            f"(authorized: {sorted(auth) or 'none'})"
        )
    return account


class TokenAuthMiddleware:
    """ASGI middleware: map the request's Bearer token to its authorized
    accounts (ContextVar) so the tools can gate on them. The value is set
    on every request; in stateful streamable-HTTP the session task inherits
    it from the initialize request, so the token presented at session start
    authorizes the whole session. No Authorization header = open access;
    an unknown token = authorized for nothing."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            headers = Headers(scope=scope)
            auth = headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
                authorized_accounts.set(TOKENS.get(token, frozenset()))
        await self.app(scope, receive, send)

# ── FastMCP server ──────────────────────────────────────────────────────────────

mcp = FastMCP("icloud-mail", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

# ── Helpers ─────────────────────────────────────────────────────────────────────


def get_client(account: str = "default") -> imaplib.IMAP4_SSL:
    """Create and return an authenticated IMAP client (IMAP4_SSL).

    Opened lazily per tool call and closed when the call ends; Apple
    rate-limits IMAP, so nothing here polls or keeps connections open.
    """
    c = _account_creds(account)
    client = imaplib.IMAP4_SSL(c["imap_host"], c["imap_port"], timeout=IO_TIMEOUT)
    client.login(c["imap_user"], c["imap_password"])
    return client


@contextmanager
def imap_session(account: str = "default"):
    """An authenticated IMAP connection, logged out when the call ends."""
    client = get_client(account)
    try:
        yield client
    finally:
        try:
            client.logout()
        except Exception:
            pass


def connect_check() -> None:
    """Verify the "default" account's IMAP login; raise on failure.

    Called at startup so the container's healthcheck is meaningful:
    bad credentials = exit 1, not a silently running process.
    """
    c = _account_creds("default")
    if not c["imap_user"] or not c["imap_password"]:
        raise RuntimeError(
            "IMAP_USER / IMAP_PASSWORD not set "
            "(or a 'default' account in the mail config)"
        )
    client = get_client("default")
    try:
        client.logout()
    except Exception:
        pass


def _q(s: str) -> str:
    """Quote an IMAP string for SEARCH criteria (imaplib does not quote these)."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _select(client, folder: str) -> None:
    """Open a folder read-only (EXAMINE) — polite: no \\Seen side effects."""
    status, data = client.select(folder, readonly=True)
    if status != "OK":
        raise RuntimeError(f"Cannot open folder {folder!r}: {data}")


def _fetch_messages(client, uids: list[int]) -> list[dict]:
    """Fetch headers, flags and a body snippet for the given UIDs.

    One range FETCH per call (not one request per message). Returns the
    result dicts sorted newest-first (by UID).
    """
    if not uids:
        return []
    first, last = uids[0], uids[-1]
    status, data = client.uid(
        "FETCH", f"{first}:{last}",
        "(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0:500>)",
    )
    if status != "OK":
        raise RuntimeError(f"FETCH failed: {data}")
    stream = rebuild_fetch_stream(data)
    wanted = set(uids)
    results = []
    for record in parse_fetch_stream(stream):
        payload = parse_fetch_payload(record["payload"])
        uid = payload["uid"]
        if uid not in wanted:
            continue
        headers = parse_headers(payload["items"].get("BODY[HEADER]", b""))
        text = decode_body(payload["items"].get("BODY[TEXT]<0:500>", b""))
        flags = payload["flags"]
        results.append({
            "uid": uid,
            "subject": headers.get("Subject", ""),
            "from": headers.get("From", ""),
            "date": headers.get("Date", ""),
            "snippet": make_snippet(text),
            "flagged": "\\Flagged" in flags,
            "unread": "\\Seen" not in flags,
        })
    results.sort(key=lambda m: m["uid"], reverse=True)
    return results


def _search_uids(client, criteria: list[str]) -> list[int]:
    status, data = client.uid("SEARCH", None, *criteria)
    if status != "OK":
        raise RuntimeError(f"SEARCH failed: {data}")
    return [int(u) for u in (data[0] or b"").split()]

# ── MCP Tools ───────────────────────────────────────────────────────────────────


@mcp.tool()
def list_folders(account: str | None = None) -> list[dict]:
    """List mail folders (INBOX, Sent Messages, Drafts, Junk, and user folders).

    Args:
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        List of {"name", "unread"} dicts, in server order. `unread` is the
        unseen-message count, or None when the server does not report it.
    """
    account = _resolve_account(account)
    with imap_session(account) as client:
        status, data = client.list()
        if status != "OK":
            raise RuntimeError(f"LIST failed: {data}")
        folders = []
        for line in data:
            if not isinstance(line, (bytes, bytearray)) or not line:
                continue
            info = parse_list_line(line)
            unread = None
            try:
                s, sdata = client.status(info["name"], "(UNSEEN)")
                if s == "OK" and sdata:
                    unread = parse_status_unseen(sdata[0])
            except Exception:
                pass
            folders.append({"name": info["name"], "unread": unread})
    logger.info(f"Listed {len(folders)} folders")
    return folders


@mcp.tool()
def list_messages(
    folder: str = DEFAULT_FOLDER,
    limit: int = DEFAULT_LIMIT,
    account: str | None = None,
) -> list[dict]:
    """List the most recent messages in a folder.

    Args:
        folder: Folder name (default INBOX; e.g. "Sent Messages", "Drafts", "Junk").
        limit: How many to return (default 20, max 100).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        Newest-first list of {"uid", "subject", "from", "date", "snippet",
        "flagged", "unread"} dicts.
    """
    limit = max(1, min(int(limit), MAX_LIMIT))
    account = _resolve_account(account)
    with imap_session(account) as client:
        _select(client, folder)
        uids = _search_uids(client, ["ALL"])[-limit:]
        result = _fetch_messages(client, uids)
    logger.info(f"Listed {len(result)} messages from {folder}")
    return result


@mcp.tool()
def search_messages(
    folder: str = DEFAULT_FOLDER,
    from_: str | None = None,
    subject: str | None = None,
    since: str | None = None,
    before: str | None = None,
    unread: bool = False,
    limit: int = DEFAULT_LIMIT,
    account: str | None = None,
) -> list[dict]:
    """Search messages in a folder.

    Args:
        folder: Folder name (default INBOX).
        from_: Match the sender (substring, case-insensitive).
        subject: Match the subject (substring, case-insensitive).
        since: Only messages on or after this date (YYYY-MM-DD).
        before: Only messages strictly before this date (YYYY-MM-DD).
        unread: Only unread messages.
        limit: How many to return (default 20, max 100).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        Newest-first list of {"uid", "subject", "from", "date", "snippet",
        "flagged", "unread"} dicts.
    """
    limit = max(1, min(int(limit), MAX_LIMIT))
    account = _resolve_account(account)
    criteria: list[str] = []
    if from_:
        criteria += ["FROM", _q(from_)]
    if subject:
        criteria += ["SUBJECT", _q(subject)]
    if since:
        criteria += ["SINCE", since]
    if before:
        criteria += ["BEFORE", before]
    if unread:
        criteria.append("UNSEEN")
    if not criteria:
        criteria = ["ALL"]
    with imap_session(account) as client:
        _select(client, folder)
        uids = _search_uids(client, criteria)[-limit:]
        result = _fetch_messages(client, uids)
    logger.info(f"Search in {folder} returned {len(result)} messages")
    return result


@mcp.tool()
def read_message(uid: int, folder: str = DEFAULT_FOLDER, account: str | None = None) -> dict:
    """Read one message by UID.

    Args:
        uid: The message UID (from list_messages / search_messages).
        folder: Folder the message is in (default INBOX).
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"uid", "subject", "from", "to", "cc", "date", "message_id", "body",
        "is_html", "attachments"}. `body` is the text body (text/plain
        preferred; HTML with tags stripped otherwise). `attachments` lists
        attachment filenames; their content is not fetched.
    """
    account = _resolve_account(account)
    with imap_session(account) as client:
        _select(client, folder)
        status, data = client.uid(
            "FETCH", str(uid),
            "(UID FLAGS BODY.PEEK[HEADER] BODY.PEEK[STRUCTURE])",
        )
        if status != "OK":
            raise RuntimeError(f"FETCH failed: {data}")
        records = parse_fetch_stream(rebuild_fetch_stream(data))
        if not records:
            raise RuntimeError(f"Message not found: uid {uid} in {folder}")
        payload = parse_fetch_payload(records[0]["payload"])
        if payload["uid"] != uid:
            raise RuntimeError(f"Message not found: uid {uid} in {folder}")
        headers = parse_headers(payload["items"].get("BODY[HEADER]", b""))
        structure = payload["items"].get("BODY[STRUCTURE]", b"")

        # Fetch only the text part (never the attachment binaries).
        body = ""
        is_html = False
        part_no = text_part_index(structure)
        if part_no is not None:
            status, pdata = client.uid("FETCH", str(uid), f"BODY.PEEK[{part_no}]")
            if status == "OK":
                precs = parse_fetch_stream(rebuild_fetch_stream(pdata))
                if precs:
                    ppayload = parse_fetch_payload(precs[0]["payload"])
                    raw = ppayload["items"].get(f"BODY[{part_no}]", b"")
                    text = decode_body(raw, text_part_charset(structure, part_no))
                    if text_part_subtype(structure, part_no) == "html":
                        body = strip_html(text)
                        is_html = True
                    else:
                        body = text

    result = {
        "uid": uid,
        "subject": headers.get("Subject", ""),
        "from": headers.get("From", ""),
        "to": headers.get("To", ""),
        "cc": headers.get("Cc", ""),
        "date": headers.get("Date", ""),
        "message_id": headers.get("Message-Id", ""),
        "body": body,
        "is_html": is_html,
        "attachments": attachment_names(structure),
    }
    logger.info(f"Read message {uid} from {folder}")
    return result


@mcp.tool()
def send_message(
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    html: bool = False,
    account: str | None = None,
) -> dict:
    """Send an email via SMTP (STARTTLS on port 587).

    Args:
        to: Recipient email addresses.
        subject: Subject line.
        body: Message body (plain text, or HTML when html=True).
        cc: Optional CC addresses.
        bcc: Optional BCC addresses (delivered but not included in headers).
        html: Set True when body is HTML.
        account: Mail account id from the mail config (default: the env-var
            "default" account).

    Returns:
        {"sent": True, "message_id", "to", "cc"} — the Message-ID assigned
        to the message.
    """
    if not to:
        raise ValueError("to: at least one recipient is required")
    account = _resolve_account(account)
    c = _account_creds(account)
    msg = EmailMessage()
    msg["From"] = c["smtp_user"]
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    if html:
        msg.set_content(body, subtype="html")
    else:
        msg.set_content(body)
    domain = c["smtp_user"].rsplit("@", 1)[-1] if "@" in c["smtp_user"] else "localhost"
    msg["Message-ID"] = make_msgid(domain=domain)

    client = smtplib.SMTP(c["smtp_host"], c["smtp_port"], timeout=IO_TIMEOUT)
    try:
        client.starttls()
        client.login(c["smtp_user"], c["smtp_password"])
        client.send_message(msg, from_addr=c["smtp_user"], to_addrs=to + (cc or []) + (bcc or []))
    finally:
        client.quit()
    message_id = msg.get("Message-ID", "")
    logger.info(f"Sent message {message_id} to {to}")
    return {"sent": True, "message_id": message_id, "to": to, "cc": cc or []}


if __name__ == "__main__":
    logger.info("Starting iCloud Mail MCP server")
    logger.info(f"IMAP: {IMAP_USER or '(unset)'}@{IMAP_HOST}:{IMAP_PORT}")
    # Verify the IMAP login on startup (the container healthcheck):
    # bad credentials = exit 1, not a silently running process.
    try:
        connect_check()
        logger.info("IMAP connect-check OK")
    except Exception as e:
        logger.error(f"IMAP connect-check failed: {e}")
        raise SystemExit(1) from e
    mcp.settings.host = os.environ.get("MCP_HOST", "0.0.0.0")
    mcp.settings.port = int(os.environ.get("MCP_PORT", "13082"))
    import uvicorn
    app = TokenAuthMiddleware(mcp.streamable_http_app())
    uvicorn.run(app, host=mcp.settings.host, port=mcp.settings.port,
                log_level=mcp.settings.log_level.lower())
