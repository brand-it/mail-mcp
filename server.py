import os
import logging
import imaplib
import smtplib
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import make_msgid
from mcp.server.fastmcp import FastMCP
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

# ── FastMCP server ──────────────────────────────────────────────────────────────

mcp = FastMCP("icloud-mail", transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

# ── Helpers ─────────────────────────────────────────────────────────────────────


def get_client() -> imaplib.IMAP4_SSL:
    """Create and return an authenticated IMAP client (IMAP4_SSL).

    Opened lazily per tool call and closed when the call ends; Apple
    rate-limits IMAP, so nothing here polls or keeps connections open.
    """
    client = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=IO_TIMEOUT)
    client.login(IMAP_USER, IMAP_PASSWORD)
    return client


@contextmanager
def imap_session():
    """An authenticated IMAP connection, logged out when the call ends."""
    client = get_client()
    try:
        yield client
    finally:
        try:
            client.logout()
        except Exception:
            pass


def connect_check() -> None:
    """Verify the IMAP login; raise on failure.

    Called at startup so the container's healthcheck is meaningful:
    bad credentials = exit 1, not a silently running process.
    """
    if not IMAP_USER or not IMAP_PASSWORD:
        raise RuntimeError("IMAP_USER / IMAP_PASSWORD not set")
    client = get_client()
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
def list_folders() -> list[dict]:
    """List mail folders (INBOX, Sent Messages, Drafts, Junk, and user folders).

    Returns:
        List of {"name", "unread"} dicts, in server order. `unread` is the
        unseen-message count, or None when the server does not report it.
    """
    with imap_session() as client:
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
def list_messages(folder: str = DEFAULT_FOLDER, limit: int = DEFAULT_LIMIT) -> list[dict]:
    """List the most recent messages in a folder.

    Args:
        folder: Folder name (default INBOX; e.g. "Sent Messages", "Drafts", "Junk").
        limit: How many to return (default 20, max 100).

    Returns:
        Newest-first list of {"uid", "subject", "from", "date", "snippet",
        "flagged", "unread"} dicts.
    """
    limit = max(1, min(int(limit), MAX_LIMIT))
    with imap_session() as client:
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

    Returns:
        Newest-first list of {"uid", "subject", "from", "date", "snippet",
        "flagged", "unread"} dicts.
    """
    limit = max(1, min(int(limit), MAX_LIMIT))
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
    with imap_session() as client:
        _select(client, folder)
        uids = _search_uids(client, criteria)[-limit:]
        result = _fetch_messages(client, uids)
    logger.info(f"Search in {folder} returned {len(result)} messages")
    return result


@mcp.tool()
def read_message(uid: int, folder: str = DEFAULT_FOLDER) -> dict:
    """Read one message by UID.

    Args:
        uid: The message UID (from list_messages / search_messages).
        folder: Folder the message is in (default INBOX).

    Returns:
        {"uid", "subject", "from", "to", "cc", "date", "message_id", "body",
        "is_html", "attachments"}. `body` is the text body (text/plain
        preferred; HTML with tags stripped otherwise). `attachments` lists
        attachment filenames; their content is not fetched.
    """
    with imap_session() as client:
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
) -> dict:
    """Send an email via SMTP (STARTTLS on port 587).

    Args:
        to: Recipient email addresses.
        subject: Subject line.
        body: Message body (plain text, or HTML when html=True).
        cc: Optional CC addresses.
        bcc: Optional BCC addresses (delivered but not included in headers).
        html: Set True when body is HTML.

    Returns:
        {"sent": True, "message_id", "to", "cc"} — the Message-ID assigned
        to the message.
    """
    if not to:
        raise ValueError("to: at least one recipient is required")
    msg = EmailMessage()
    msg["From"] = SMTP_USER
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    if html:
        msg.set_content(body, subtype="html")
    else:
        msg.set_content(body)
    domain = SMTP_USER.rsplit("@", 1)[-1] if "@" in SMTP_USER else "localhost"
    msg["Message-ID"] = make_msgid(domain=domain)

    client = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=IO_TIMEOUT)
    try:
        client.starttls()
        client.login(SMTP_USER, SMTP_PASSWORD)
        client.send_message(msg, from_addr=SMTP_USER, to_addrs=to + (cc or []) + (bcc or []))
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
    mcp.run(transport="streamable-http")
